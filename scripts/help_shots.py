"""Rebuilds the Help page screenshots in app/static/help/ from made-up data.

Run from the project folder: .venv/bin/python -m scripts.help_shots
Needs Google Chrome. Uses the test fakes, so it never touches Apollo, Gmail or a real database.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

from fastapi.testclient import TestClient  # noqa: E402
from test_app import FakeApollo, FakeMailer, sign_in  # noqa: E402

from app.config import Config  # noqa: E402
from app.web import build_app  # noqa: E402

STATIC = ROOT / "app" / "static"
OUT = STATIC / "help"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
WIDTH = 1100

PEOPLE = [("Dana Rivers", "Naturopathic Doctor", "Sample Wellness Clinic", "Tucson", 91.5, "delivered", ""),
          ("Sam Okafor", "Chiropractor, Owner", "Example Spine Center", "Phoenix", 88.0, "delivered", ""),
          ("Priya Nair", "Owner", "Demo Vitamin Store", "Mesa", 84.0, "new", ""),
          ("Lee Morgan", "Medical Director", "Placeholder Integrative Health", "Scottsdale", 79.5, "new", ""),
          ("Alex Kim", "Veterinarian", "Fictional Animal Hospital", "Tempe", 72.0, "excluded", "non-profit")]

SHOT_SCRIPT = """
addEventListener("load", () => setTimeout(() => {
  const spec = SPEC;
  const all = (s) => [...document.querySelectorAll(s)];
  if (spec.prep) eval(spec.prep);
  const keep = spec.keep.flatMap(all);
  const prune = (node) => { for (const child of node.children) {
    if (keep.includes(child)) continue;
    if (keep.some((k) => child.contains(k))) prune(child); else child.style.display = "none"; } };
  prune(document.body);
  spec.marks.forEach((selector, i) => {
    const boxes = all(selector).map((e) => e.getBoundingClientRect()).filter((r) => r.width);
    if (!boxes.length) { document.documentElement.dataset.missing = selector; return; }
    const pad = spec.pad;
    const left = Math.min(...boxes.map((r) => r.left)) - pad, top = Math.min(...boxes.map((r) => r.top)) - pad;
    const right = Math.max(...boxes.map((r) => r.right)) + pad, bottom = Math.max(...boxes.map((r) => r.bottom)) + pad;
    const box = document.createElement("div");
    box.style.cssText = `position:absolute;left:${left}px;top:${top}px;width:${right - left}px;height:${bottom - top}px;border:3px solid #ff2d2d;border-radius:10px;z-index:90;pointer-events:none`;
    const badge = document.createElement("div");
    badge.textContent = i + 1;
    badge.style.cssText = `position:absolute;left:${Math.max(2, left - 18)}px;top:${Math.max(2, top - 18)}px;width:26px;height:26px;border-radius:50%;background:#ff2d2d;color:#fff;font:700 15px/26px system-ui;text-align:center;z-index:91`;
    document.body.append(box, badge);
  });
  const bottom = Math.max(...keep.map((e) => e.getBoundingClientRect().bottom));
  document.documentElement.dataset.h = Math.ceil(bottom + 20);
}, 400));
"""

SCHEDULE = "form.settings > section:nth-of-type(1)"
LIMITS = "form.settings > section:nth-of-type(2)"

# name, page, what stays visible, what gets a numbered red box (in the order the text refers to them)
SHOTS = [
    ("menu", "/", ["header"], ["header nav a:nth-child(1)", "header nav a:nth-child(2)", "header nav a:nth-child(3)",
                               "header nav a:nth-child(4)", "header .signout"], ""),
    ("overview-summary", "/", [".stats", ".briefing .facts", ".briefing .outlook"],
     [".stats", ".briefing .facts", ".briefing .outlook"], ""),
    ("overview-actions", "/", [".briefing .actions"],
     ["button[value=preview]", "button[value=full]", "button[value=deliver]", "form[action='/test-email'] button"],
     "document.querySelector('.briefing .actions').style.cssText = 'border:0;margin:0;padding-top:4px'"),
    ("overview-runs", "/", ["#runs"],
     ["#run-filters", "#runs .results td:first-child a", "#runs .results td .tag", "#runs .pager"], ""),
    ("leads-filters", "/leads", ["#lead-filters"],
     ["label:has([name=q]), label:has([name=state]), label:has([name=segment]), label:has([name=status])",
      "label:has(#period)", "label:has(#per)", ".filter-actions button", ".filter-actions a"], ""),
    ("leads-table", "/leads", [".results", ".pager"],
     [".results tr:nth-child(2) details", ".results tr:nth-child(2) .tag", ".results tr:nth-child(2) form.inline", ".pager"],
     "document.querySelector('.results details').open = true"),
    ("settings-schedule", "/settings", [SCHEDULE],
     [".toggle", "label:has([name=interval_days])", "label:has(#next-run-mode)", ".recipients legend, .recipient", "#add-recipient"], ""),
    ("settings-date", "/settings", [SCHEDULE],
     ["label:has(#next-run-mode)", "#next-run-split"],
     "const m = document.getElementById('next-run-mode'); m.value = 'at'; m.dispatchEvent(new Event('change'));"
     "all('.recipients, .toggle').forEach((e) => e.style.display = 'none')"),
    ("settings-limits", "/settings", [LIMITS],
     ["label:has([name=leads_per_run])", "label:has([name=min_balance])", "#check-forecast", "#forecast"], ""),
    ("settings-qualify", "/settings", ["form.settings > section:nth-of-type(3)", "form.settings > section:nth-of-type(4)"],
     ["form.settings > section:nth-of-type(3) .fields", "form.settings > section:nth-of-type(4) .fields"], ""),
    ("settings-save", "/settings", [".savebar"], [".savebar button"], ""),
    ("settings-lists", "/settings", ["form[action='/suppression']", "section.segments"],
     ["input[type=file]", "form[action='/suppression'] button", "section.segments details:first-of-type"],
     "all('section.segments details').forEach((d, i) => { if (i > 2) d.remove(); else d.open = i === 0; })"),
]


def sample_app(folder: Path):
    apollo = FakeApollo()
    apollo.credit_cycle = lambda attempts=4: ("2026-02-05T00:00:00+00:00", "2027-02-05T00:00:00+00:00")
    config = Config("k", "i", "s", "r", "pw-for-tests", "secret", "you@example.com", folder, False, 14000)
    return build_app(config, lambda: apollo, lambda: FakeMailer(), start_scheduler=False)


def fill(db) -> None:
    ids = [f"s{i}" for i in range(len(PEOPLE))]
    db.reserve(ids, {i: "Chiropractors" for i in ids}, 1)
    for i, (name, title, company, city, score, status, reason) in zip(ids, PEOPLE):
        email = name.split()[0].lower() + "@example.com"
        db.save_lead(i, {"status": status, "exclude_reason": reason, "score": score, "name": name, "title": title,
                         "breakdown": "title 4/4, verified email 3/3, phone 2/2", "company": company, "email": email,
                         "city": city, "state": "Arizona",
                         "data": {"phone": "+1 602-555-0100", "website": "https://example.com"}})
    started = datetime.now(timezone.utc) - timedelta(days=1)
    with db.connect() as con:
        for mode, stats in (("preview", {}), ("full", {"qualified": 4, "delivered": 2, "credits_used": 5})):
            con.execute("INSERT INTO runs (mode, trigger, status, started_at, stats) VALUES (?, 'manual', 'success', ?, ?)",
                        (mode, started.isoformat(timespec="seconds"), json.dumps(stats)))


def page_file(client, path: str, spec: dict, folder: Path) -> Path:
    html = client.get(path).text
    # the screenshots are always dark, whatever this computer is set to
    css = (STATIC / "style.css").read_text().replace("@media (prefers-color-scheme: dark)", "@media all")
    css += "header, .savebar { position:static !important; } .savebar { margin:0; } * { transition:none !important; }"
    html = html.replace('<link rel="stylesheet" href="/static/style.css">', f"<style>{css}</style>")
    html = html.replace('media="(prefers-color-scheme: dark)"', "")
    html = html.replace('="/static/', f'="{STATIC.as_uri()}/')
    html = re.sub(r'<meta http-equiv="refresh"[^>]*>', "", html)
    script = SHOT_SCRIPT.replace("SPEC", json.dumps(spec))
    target = folder / "page.html"
    target.write_text(html.replace("</body>", f"<script>{script}</script></body>"))
    return target


def chrome(*args: str) -> str:
    base = [CHROME, "--headless", "--disable-gpu", "--hide-scrollbars", "--allow-file-access-from-files",
            "--virtual-time-budget=4000"]
    return subprocess.run(base + list(args), capture_output=True, text=True, timeout=90, check=True).stdout


def main() -> None:
    OUT.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        app = sample_app(folder)
        with TestClient(app) as client:
            sign_in(client)
            fill(app.state.db)
            for name, path, keep, marks, prep in SHOTS:
                page = page_file(client, path, {"keep": keep, "marks": marks, "prep": prep, "pad": 1 if name == "menu" else 5}, folder).as_uri()
                dom = chrome(f"--window-size={WIDTH},900", "--dump-dom", page)
                missing = re.search(r'data-missing="([^"]*)"', dom)
                height = re.search(r'data-h="(\d+)"', dom)
                if missing or not height:
                    raise SystemExit(f"{name}: could not mark {missing[1] if missing else 'the page'}")
                chrome(f"--window-size={WIDTH},{height[1]}", "--force-device-scale-factor=1.5",
                       f"--screenshot={OUT / (name + '.png')}", page)
                print(name, height[1])


if __name__ == "__main__":
    main()
