"""The body of the lead email: headline numbers, the best contacts, and the mix. Returns plain text and HTML.

Email clients ignore stylesheets and modern layout, so the HTML uses tables and inline styles. All lead text comes
from third parties and is escaped here.
"""
from __future__ import annotations

import html
from collections import Counter

GREEN, DARK, MUTED, LINE, PALE = "#14532d", "#1f2933", "#6b7280", "#e5e7eb", "#f3f7f4"
TOP = 5
TILES_PER_ROW = 3
ROWS = 5  # segments or states listed before the rest are folded into "Other"


def summarise(leads: list[dict], priority_state: str) -> dict:
    """`leads` must be non-empty and sorted best first."""
    priority = priority_state.lower()
    return {
        "total": len(leads),
        "average": round(sum(l["score"] for l in leads) / len(leads)),
        "strong": sum(l["score"] >= 80 for l in leads),
        "phones": sum(bool(l["data"].get("phone")) for l in leads),
        "verified": sum(l["data"].get("email_status") == "verified" for l in leads),
        "in_state": sum(bool(priority) and l["state"].lower() == priority for l in leads),
        "segments": _mix(l["segment"] for l in leads),
        "states": _mix(l["state"] for l in leads),
        "top": leads[:TOP],
    }


def _mix(values) -> list[tuple[str, int]]:
    counts = Counter(v or "Unknown" for v in values).most_common()
    rest = sum(n for _, n in counts[ROWS:])
    return counts[:ROWS] + ([("Other", rest)] if rest else [])


def _place(lead: dict) -> str:
    return ", ".join(p for p in (lead["city"], lead["state"]) if p) or "Location unknown"


def render(leads: list[dict], priority_state: str, app_url: str = "", sender_name: str = "",
           sender_email: str = "") -> tuple[str, str]:
    s = summarise(leads, priority_state)
    text = _text(s, priority_state, app_url, sender_email)
    rich = _html(s, priority_state, app_url, sender_email)
    signature = [line for line in (sender_name, sender_email) if line]
    if signature:
        text += "\n" + "\n".join(signature) + "\n"
        lines = "<br>".join(html.escape(line) for line in signature)
        rich = rich.removesuffix("</div>") + f'<p style="margin:24px 0 0;font-size:14px;line-height:1.6">{lines}</p></div>'
    return text, rich


def _password_note(sender_email: str) -> str:
    contact = f"contact me at {sender_email}" if sender_email else "reply to this email"
    return ("To sign in to the web app, enter the password that has been provided to you. "
            f"If you have not received it yet, {contact} ASAP.")


POINTER = "Note for you: the attached spreadsheets"


def _pointer(app_url: str) -> str:
    return POINTER + (" and webapp link are at the bottom." if app_url else " are at the bottom.")


APP_USE = "filter the leads, record how each contact went, and download the list again"


def _next_steps_text(total: int, app_url: str, sender_email: str) -> list[str]:
    lines = ["YOUR NEXT STEPS",
             f"  1. Open the attached spreadsheet: all {total} leads, with why each got its score.",
             "     Excel (.xlsx) to read, CSV to import into another tool."]
    if app_url:
        lines += [f"  2. Use the web app to {APP_USE}:", f"     {app_url}", f"     {_password_note(sender_email)}"]
    return lines


def _next_steps_html(total: int, app_url: str, sender_email: str) -> str:
    step = 'style="margin:0 0 10px;font-size:14px;line-height:1.5"'
    app = ""
    if app_url:
        url = html.escape(app_url)
        app = (f'<p {step}><b>2. Use the web app</b> to {APP_USE}.</p>'
               f'<p {step}>{html.escape(_password_note(sender_email))}</p>'
               f'<p style="margin:0 0 6px"><a href="{url}" style="display:inline-block;background:{GREEN};color:#ffffff;'
               f'padding:12px 22px;border-radius:6px;text-decoration:none;font-weight:bold">Open the lead app</a></p>'
               f'<p style="margin:0;font-size:12px;color:{MUTED};word-break:break-all">'
               f'Or open this link: <a href="{url}">{url}</a></p>')
    return (f'<div style="margin-top:24px;padding:16px 18px;border:2px solid {GREEN};border-radius:8px">'
            f'<div style="font-size:16px;font-weight:bold;margin-bottom:10px">Your next steps</div>'
            f'<p {step}><b>1. Open the attached spreadsheet</b> &#128206;<br>All {total} leads, with why each got its '
            f'score. Excel (.xlsx) to read, CSV to import into another tool.</p>{app}</div>')


def _facts(s: dict, priority_state: str) -> list[tuple[str, str]]:
    facts = [(str(s["total"]), "new leads"), (str(s["strong"]), "scored 80 or higher"),
             (f"{s['verified']} of {s['total']}", "verified emails"),
             (f"{s['phones']} of {s['total']}", "with a phone number")]
    if priority_state:
        facts.append((str(s["in_state"]), f"in {priority_state}"))
    return facts


def _text(s: dict, priority_state: str, app_url: str, sender_email: str) -> str:
    lines = ["THIS RUN"]
    lines += [f"  {value} {label}" for value, label in _facts(s, priority_state)]
    lines += [f"  {s['average']} average score (out of 100)", "", _pointer(app_url),
              "", f"TOP NEW LEADS (best {len(s['top'])})"]
    for rank, lead in enumerate(s["top"], start=1):
        lines += [f"  {rank}. {lead['name']} (score {lead['score']:g})",
                  f"     {lead['title']}, {lead['company']}, {_place(lead)}",
                  "     " + " | ".join(p for p in (lead["email"], lead["data"].get("phone")) if p)]
    for heading, mix in (("BY TYPE", s["segments"]), ("BY STATE", s["states"])):
        lines += ["", heading] + [f"  {count:>3}  {name}" for name, count in mix]
    lines += ["", "Phone numbers are the company's main line.", "", *_next_steps_text(s["total"], app_url, sender_email)]
    return "\n".join(lines) + "\n"


def _heading(text: str) -> str:
    return (f'<h2 style="margin:28px 0 10px;font-size:13px;letter-spacing:.06em;text-transform:uppercase;'
            f'color:{MUTED}">{text}</h2>')


def _tiles(facts: list[tuple[str, str]]) -> str:
    # a fixed three-column table: the same even grid on a phone and on a desktop
    def cell(value: str, label: str) -> str:
        return (f'<td width="33%" valign="top" style="padding:12px 4px;background:{PALE};border-radius:6px;text-align:center">'
                f'<div style="font-size:19px;font-weight:bold;color:{GREEN};white-space:nowrap">{html.escape(value)}</div>'
                f'<div style="font-size:12px;line-height:1.3;color:{MUTED}">{html.escape(label)}</div></td>')

    cells = [cell(*fact) for fact in facts]
    cells += ['<td width="33%"></td>'] * (-len(cells) % TILES_PER_ROW)
    rows = "".join(f'<tr>{"".join(cells[i:i + TILES_PER_ROW])}</tr>' for i in range(0, len(cells), TILES_PER_ROW))
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="6" '
            f'style="table-layout:fixed;margin:0 -6px;width:calc(100% + 12px)">{rows}</table>')


def _card(rank: int, lead: dict) -> str:
    e = html.escape
    contact = []
    if lead["email"]:
        contact.append(f'<a href="mailto:{e(lead["email"])}" style="color:{GREEN}">{e(lead["email"])}</a>')
    if lead["data"].get("phone"):
        contact.append(f'<span style="white-space:nowrap">{e(str(lead["data"]["phone"]))}</span>')
    return (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="border:1px solid {LINE};border-radius:8px;margin-bottom:8px"><tr>'
        f'<td width="58" valign="top" style="padding:12px 0 12px 12px">'
        f'<div style="background:{GREEN};color:#ffffff;border-radius:6px;text-align:center;padding:8px 0;'
        f'font-weight:bold;font-size:15px">{lead["score"]:.0f}</div></td>'
        f'<td style="padding:12px;font-size:13px;line-height:1.5;word-break:break-word">'
        f'<div style="font-size:15px;font-weight:bold">{rank}. {e(lead["name"])}</div>'
        f'<div>{e(lead["title"])}</div>'
        f'<div style="color:{MUTED}">{e(lead["company"])} &middot; {e(_place(lead))}</div>'
        f'<div>{" &nbsp;|&nbsp; ".join(contact)}</div></td></tr></table>')


def _bars(mix: list[tuple[str, int]]) -> str:
    largest = max(count for name, count in mix if name != "Other")

    def bar(name: str, count: int) -> str:
        if name == "Other":  # a sum of many small groups; a bar would make it look like the biggest one
            return ""
        return (f'<div style="background:{GREEN};height:10px;border-radius:3px;'
                f'width:{max(4, round(100 * count / largest))}%"></div>')

    rows = "".join(
        f'<tr><td width="48%" style="padding:3px 8px 3px 0;font-size:13px">{html.escape(name)}</td>'
        f'<td style="padding:3px 0">{bar(name, count)}</td>'
        f'<td width="32" align="right" style="padding:3px 0;font-size:13px;font-weight:bold">{count}</td></tr>'
        for name, count in mix)
    return f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0">{rows}</table>'


def _html(s: dict, priority_state: str, app_url: str, sender_email: str) -> str:
    facts = _facts(s, priority_state)
    tiles = _tiles(facts + [(str(s["average"]), "average score")])
    cards = "".join(_card(rank, lead) for rank, lead in enumerate(s["top"], start=1))
    return (
        f'<div style="max-width:620px;margin:0 auto;color:{DARK}">'
        f'<h1 style="margin:0 0 4px;font-size:22px">{s["total"]} new leads are ready</h1>'
        f'<div style="font-size:14px;color:{MUTED};margin-bottom:8px">Best first. Scores are out of 100.</div>'
        f'{tiles}'
        f'<p style="margin:14px 0 0;padding:10px 14px;background:{PALE};border-left:4px solid {GREEN};font-size:14px">'
        f'&#128071; {_pointer(app_url)}</p>'
        f'{_heading("Top new leads")}{cards}'
        f'{_heading("By practitioner type")}{_bars(s["segments"])}'
        f'{_heading("By state")}{_bars(s["states"])}'
        f'<p style="margin:24px 0 0;font-size:13px;color:{MUTED}">Phone numbers are the company&#x27;s main line.</p>'
        f'{_next_steps_html(s["total"], app_url, sender_email)}</div>')
