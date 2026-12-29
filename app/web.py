"""Web app: sign in, watch runs, browse leads, edit segments and settings."""
from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import logging
import re
import secrets
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import export
from .forecast import credits_for, forecast
from .apollo import ApolloClient
from .config import Config, load_config
from .db import Database
from .mailer import GmailMailer
from .pipeline import XLSX, Pipeline, RunBusy, copies, is_running, recipients
from .scheduler import Scheduler
from .scoring import LABELS

HERE = Path(__file__).parent
COOKIE = "session"
SESSION_SECONDS = 12 * 3600
OUTCOMES = ["", "contacted", "interested", "customer", "not a fit"]
EMAIL = re.compile(r"[^@\s,;<>\"']+@[^@\s,;<>\"']+\.[A-Za-z]{2,}")
MAX_UPLOAD = 2_000_000
HELP_SECTIONS = ("start", "overview", "leads", "settings")
PAGE_SIZES = (50, 100, 200)
PERIODS = {"": "Any time", "last_run": "Last run", "7": "Last 7 days", "14": "Last 14 days", "30": "Last 30 days",
           "90": "Last 90 days", "custom": "Custom date range"}


class LoginRequired(Exception):
    pass


def build_app(config: Config | None = None, apollo_factory=None, mailer_factory=None,
              start_scheduler: bool = True) -> FastAPI:
    config = config or load_config()
    db = Database(config.db_path, config.operator_email)
    apollo_factory = apollo_factory or (lambda: ApolloClient(config.apollo_api_key))
    mailer_factory = mailer_factory or (lambda: GmailMailer(
        config.google_client_id, config.google_client_secret, config.google_refresh_token,
        app_url=config.app_url))
    pipeline = Pipeline(db, apollo_factory, mailer_factory, config.install_credit_cap, config.operator_email,
                        config.heartbeat_url, config.app_url,
                        config.sender_name, config.sender_email)
    secret = (config.session_secret or secrets.token_hex(32)).encode()
    failures: dict[str, deque] = defaultdict(deque)
    apollo_seen: dict = {"until": 0.0, "balance": None, "start": "", "end": None}

    def credit_forecast(settings: dict) -> dict:
        if time.time() >= apollo_seen["until"]:  # free calls, but do not make them on every page view
            seen = {"balance": None, "start": "", "end": None}
            try:
                apollo = apollo_factory()
                try:
                    seen["balance"] = apollo.credit_balance(attempts=1)
                    seen["start"], seen["end"] = apollo.credit_cycle(attempts=1)
                finally:
                    apollo.close()
            except Exception as exc:
                logging.getLogger(__name__).warning("could not read Apollo credits: %s", exc)
            apollo_seen.update(seen, until=time.time() + (300 if seen["end"] else 30))
        stored = settings.get("credit_cycle_start", "")
        renewed = bool(stored) and apollo_seen["start"] > stored  # the count resets at the next paid run
        return forecast(settings, 0 if renewed else db.credits_spent(), config.install_credit_cap,
                        apollo_seen["balance"], apollo_seen["end"], datetime.now(timezone.utc),
                        *db.qualification_counts())

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        pipeline.recover()
        scheduler = Scheduler(db, pipeline)
        if start_scheduler:
            scheduler.start()
        yield
        scheduler.stop()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.db, app.state.pipeline = db, pipeline
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")

    def clock(stamp: str) -> str:
        """"2027-01-12T14:00:00+00:00" as "12 Jan 2027, 2:00 PM"."""
        moment = datetime.fromisoformat(stamp)
        return (f"{moment.day} {moment:%b %Y}, {moment.hour % 12 or 12}:{moment:%M} "
                f"{'PM' if moment.hour >= 12 else 'AM'}")

    templates.env.filters["clock"] = clock

    def sign(value: str) -> str:
        return hmac.new(secret, value.encode(), hashlib.sha256).hexdigest()

    def session(request: Request) -> str:
        token = request.cookies.get(COOKIE, "")
        payload, _, signature = token.rpartition(".")
        expires = payload.split(":")[0]
        if not payload or not hmac.compare_digest(signature.encode(), sign(payload).encode()) or not expires.isdigit() \
                or int(expires) < time.time():
            raise LoginRequired()
        return token

    async def csrf(request: Request, token: str = Depends(session)) -> None:
        form = await request.form()
        if not hmac.compare_digest(str(form.get("csrf", "")).encode(), sign("csrf:" + token).encode()):
            raise HTTPException(403, "form expired, reload the page")

    def page(request: Request, name: str, **context):
        token = request.cookies.get(COOKIE, "")
        return templates.TemplateResponse(request, name, {
            "csrf": sign("csrf:" + token) if token else "", "running": is_running(),
            "msg": request.query_params.get("msg", ""), "signed_in": name != "login.html", **context})

    def back(path: str, message: str = "") -> RedirectResponse:
        return RedirectResponse(path + (f"?msg={quote(message)}" if message else ""), status_code=303)

    @app.exception_handler(LoginRequired)
    async def to_login(_request, _exc):
        return RedirectResponse("/login", status_code=303)

    @app.middleware("http")
    async def headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = \
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/health")
    def health():
        last = db.runs(1)
        return JSONResponse({"status": "ok", "last_run": last[0]["status"] if last else None})

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request):
        return page(request, "login.html", error="")

    @app.post("/login")
    def login(request: Request, password: str = Form("")):
        # Behind Railway's proxy the last forwarded address is the one the proxy saw.
        forwarded = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
        client = forwarded or (request.client.host if request.client else "?")
        recent = failures[client]
        while recent and recent[0] < time.time() - 900:
            recent.popleft()
        if len(recent) >= 10:
            raise HTTPException(429, "too many attempts, wait 15 minutes")
        if not config.app_password or not hmac.compare_digest(password.encode(), config.app_password.encode()):
            recent.append(time.time())
            return page(request, "login.html", error="Wrong password.")
        payload = f"{int(time.time()) + SESSION_SECONDS}:{secrets.token_hex(8)}"
        response = back("/")
        response.set_cookie(COOKIE, f"{payload}.{sign(payload)}", max_age=SESSION_SECONDS, httponly=True,
                            secure=config.cookie_secure, samesite="strict")
        return response

    @app.post("/logout", dependencies=[Depends(csrf)])
    def logout():
        response = back("/login")
        response.delete_cookie(COOKIE)
        return response

    @app.get("/", response_class=HTMLResponse, dependencies=[Depends(session)])
    def dashboard(request: Request):
        settings = db.settings()
        return page(request, "dashboard.html", counts=db.counts(), history=run_list(request.query_params),
                    periods=PERIODS, sizes=PAGE_SIZES, settings=settings,
                    about=credits_for(int(settings["leads_per_run"]), *db.qualification_counts()),
                    recipients=recipients(settings), copies=copies(settings), spent=db.credits_spent(), cap=config.install_credit_cap,
                    mail_ok=config.mail_configured, apollo_ok=bool(config.apollo_api_key),
                    outlook=credit_forecast(settings))

    @app.post("/run", dependencies=[Depends(csrf)])
    def run(mode: str = Form(...)):
        try:
            run_id = pipeline.start(mode)
        except RunBusy:
            return back("/", "A run is already in progress.")
        except ValueError:
            raise HTTPException(400, "unknown mode")
        return back(f"/runs/{run_id}")

    @app.get("/runs/{run_id}", response_class=HTMLResponse, dependencies=[Depends(session)])
    def run_detail(request: Request, run_id: int):
        found = db.run(run_id)
        if not found:
            raise HTTPException(404)
        return page(request, "run.html", run=found, events=db.events(run_id),
                    delivered=db.count_leads(run_id=run_id, status="delivered"))

    def date_window(shown: dict) -> tuple[dict, str]:
        """(since/until, problem) for the Found or Started box; tidies `shown` to match."""
        period, dates, problem = shown["period"], {}, ""
        if period not in PERIODS:
            period = shown["period"] = ""
        if period != "custom":
            shown["from"] = shown["to"] = ""
        if period.isdigit():
            dates["since"] = (datetime.now(timezone.utc) - timedelta(days=int(period))).isoformat(timespec="seconds")
        elif period == "custom":  # whole days in UTC, both ends included
            try:
                first, last = (date.fromisoformat(shown[k]) if shown[k] else None for k in ("from", "to"))
            except ValueError:
                return dates, "That is not a valid date, so dates are not filtered."
            if first and last and first > last:
                problem = "The From date is after the To date, so nothing matches."
            if first:
                dates["since"] = first.isoformat()
            if last and last < date.max:
                dates["until"] = (last + timedelta(days=1)).isoformat()
        return dates, problem

    def run_list(params) -> dict:
        """The filtered, paged run history for the Overview page."""
        keys = ("id", "mode", "trigger", "status", "period", "from", "to", "qualified", "sent", "credits")
        shown = {k: str(params.get(k, "")).strip() for k in keys}
        for k in ("id", "qualified", "sent", "credits"):
            if not (shown[k].isdecimal() and len(shown[k]) < 10):
                shown[k] = ""
        where = {k: shown[k] for k in ("mode", "trigger", "status")}
        where.update({k: int(shown[k]) for k in ("qualified", "sent", "credits") if shown[k]})
        if shown["id"]:
            where["run_id"] = int(shown["id"])
        dates, problem = date_window(shown)
        where.update(dates)
        if shown["period"] == "last_run":
            latest = db.runs(1)
            newest = latest[0]["id"] if latest else 0
            where["run_id"] = newest if where.get("run_id", newest) == newest else 0
        number = params.get("per", "")
        per = int(number) if number in map(str, PAGE_SIZES) else PAGE_SIZES[0]
        total = db.count_runs(**where)
        pages = max(1, -(-total // per))
        number = params.get("page", "")
        current = min(max(int(number), 1), pages) if number.isdecimal() and len(number) < 7 else 1
        chosen = {k: v for k, v in shown.items() if v}
        return {"rows": db.runs(per, (current - 1) * per, **where), "total": total, "page": current, "pages": pages,
                "per": per, "f": shown, "filtered": bool(chosen), "problem": problem,
                "first": (current - 1) * per + 1 if total else 0, "last": min(current * per, total),
                "paging": urlencode({**chosen, "per": per})}

    def lead_filters(params) -> tuple[dict, dict, str]:
        """(database filters, the form values to show and link with, problem with the dates)."""
        shown = {k: str(params.get(k, "")) for k in ("q", "period", "from", "to")}
        for k in ("state", "segment", "status"):  # several may be ticked
            shown[k] = [v for v in params.getlist(k) if v]
        where = {k: shown[k] for k in ("q", "state", "segment", "status")}
        if shown["period"] == "last_run":
            where["run_id"] = db.last_run_with_leads()
        dates, problem = date_window(shown)
        where.update(dates)
        return where, shown, problem

    @app.get("/help", response_class=HTMLResponse, dependencies=[Depends(session)])
    def help_page(request: Request, section: str = "start"):
        return page(request, "help.html", section=section if section in HELP_SECTIONS else "start")

    @app.get("/leads", response_class=HTMLResponse, dependencies=[Depends(session)])
    def leads(request: Request):
        where, shown, problem = lead_filters(request.query_params)
        number = request.query_params.get("per", "")
        per = int(number) if number in map(str, PAGE_SIZES) else PAGE_SIZES[0]
        total = db.count_leads(**where)
        pages = max(1, -(-total // per))
        number = request.query_params.get("page", "")
        current = min(max(int(number), 1), pages) if number.isdecimal() and len(number) < 7 else 1
        chosen = {k: v for k, v in shown.items() if v}
        return page(request, "leads.html", leads=db.leads(limit=per, offset=(current - 1) * per, **where),
                    total=total, page_number=current, pages=pages, per=per, sizes=PAGE_SIZES, periods=PERIODS,
                    first=(current - 1) * per + 1 if total else 0, last=min(current * per, total), problem=problem,
                    states=db.distinct("state"), segments=db.distinct("segment"), outcomes=OUTCOMES, f=shown,
                    download=urlencode(chosen, doseq=True),
                    paging=urlencode({**chosen, "per": per}, doseq=True),
                    here=urlencode({**chosen, "per": per, "page": current}, doseq=True))

    @app.get("/leads.{kind}", dependencies=[Depends(session)])
    def download(request: Request, kind: str):
        if kind not in ("csv", "xlsx"):
            raise HTTPException(404)
        where, _, _ = lead_filters(request.query_params)
        found = db.leads(limit=-1, **where)  # everything that matches, never just the page on screen
        content = export.to_csv(found) if kind == "csv" else export.to_xlsx(found)
        return Response(content, media_type="text/csv" if kind == "csv" else XLSX,
                        headers={"Content-Disposition": f'attachment; filename="leads.{kind}"'})

    @app.post("/requeue", dependencies=[Depends(csrf)])
    def requeue():
        return back("/", f"{db.requeue_unconfirmed()} leads will be included in the next email.")

    @app.post("/runs/{run_id}/requeue", dependencies=[Depends(csrf)])
    def requeue_run(run_id: int):
        return back(f"/runs/{run_id}", f"{db.requeue_run(run_id)} leads will be included in the next email.")

    @app.post("/leads/outcome", dependencies=[Depends(csrf)])
    def outcome(apollo_id: str = Form(...), value: str = Form(""), came_from: str = Form("", alias="back")):
        if value not in OUTCOMES:
            raise HTTPException(400)
        db.set_outcome(apollo_id, value)
        keep = urlencode([(k, v) for k, v in parse_qsl(came_from)
                          if k in ("q", "state", "segment", "status", "period", "from", "to", "per", "page")])
        return RedirectResponse(f"/leads?{keep}{'&' if keep else ''}msg={quote('Outcome saved.')}", status_code=303)

    @app.get("/settings", response_class=HTMLResponse, dependencies=[Depends(session)])
    def settings_page(request: Request):
        settings = db.settings()
        return page(request, "settings.html", s=settings, weights=json.loads(settings["weights"]),
                    labels=LABELS, segments=db.segments(),
                    people=[(address, kind) for kind, listed in (("to", recipients(settings)), *copies(settings).items())
                            for address in listed],
                    outlook=credit_forecast(settings))

    @app.post("/settings/forecast", dependencies=[Depends(csrf)])
    async def preview_forecast(request: Request):
        """The same forecast for the values on screen. Saves nothing and starts nothing."""
        form = await request.form()
        settings, problem = db.settings(), ""
        try:
            numbers = {k: int(str(form[k])) for k in
                       ("interval_days", "leads_per_run", "min_balance")}
            next_run = "" if form.get("next_run_mode") == "now" else str(form.get("next_run_at", "")).strip()
            if next_run:
                parsed = datetime.fromisoformat(next_run)
                next_run = (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).isoformat()
            if not (1 <= numbers["interval_days"] <= 365 and 1 <= numbers["leads_per_run"] <= 500
                    and numbers["min_balance"] >= 0):
                problem = "A value is out of range."
        except (KeyError, ValueError):
            problem = "A number or date is not valid."
        if problem:
            outlook = {"ok": False, "lines": [problem]}
        else:
            settings.update({k: str(v) for k, v in numbers.items()}, next_run_at=next_run,
                            schedule_enabled="1" if form.get("schedule_enabled") == "on" else "0")
            outlook = credit_forecast(settings)
        return page(request, "outlook.html", outlook={**outlook, "preview": True})

    @app.post("/settings", dependencies=[Depends(csrf)])
    async def save_settings(request: Request):
        form = await request.form()
        chosen: dict[str, list[str]] = {"to": [], "cc": [], "bcc": []}
        listed = set()
        for address, kind in zip(form.getlist("recipient_email"), form.getlist("recipient_kind")):
            address = str(address).strip()
            if not address:
                continue
            if not EMAIL.fullmatch(address) or kind not in chosen:
                return back("/settings", "One of the recipient addresses is not valid. Nothing was saved.")
            if address.lower() in listed:
                return back("/settings", f"{address} is listed twice. Nothing was saved.")
            listed.add(address.lower())
            chosen[kind].append(address)
        if (chosen["cc"] or chosen["bcc"]) and not chosen["to"]:
            return back("/settings", "Add at least one Primary recipient as well as CC or BCC. Nothing was saved.")
        has_rows = "recipient_rows" in form  # without the rows, leave the saved recipients alone
        addresses = chosen["to"] if has_rows else recipients(db.settings())
        try:
            numbers = {k: int(str(form[k])) for k in
                       ("interval_days", "leads_per_run", "min_balance", "priority_share")}
            weights = {k: float(str(form.get(f"weight_{k}", 0))) for k in LABELS}
            mode = form.get("next_run_mode")
            next_run = "" if mode == "now" else str(form.get("next_run_at", "")).strip()
            if mode == "at" and not next_run:
                return back("/settings", "Choose a date and time for the scheduled run. Nothing was saved.")
            changed = next_run != str(form.get("next_run_at_was", "")).strip()
            if next_run and changed:
                parsed = datetime.fromisoformat(next_run)
                next_run = parsed.isoformat(timespec="seconds") if parsed.tzinfo else \
                    parsed.isoformat(timespec="seconds") + "+00:00"
                if datetime.fromisoformat(next_run) < datetime.now(timezone.utc):
                    return back("/settings", "The scheduled run date is in the past. Nothing was saved.")
        except (KeyError, ValueError):
            return back("/settings", "A number or date is not valid. Nothing was saved.")
        if not (1 <= numbers["interval_days"] <= 365 and 1 <= numbers["leads_per_run"] <= 500
                and numbers["min_balance"] >= 0
                and 0 <= numbers["priority_share"] <= 100
                and all(0 <= w <= 10 for w in weights.values())):
            return back("/settings", "A value is out of range. Nothing was saved.")
        enabled = form.get("schedule_enabled") == "on"
        if enabled and not addresses:
            return back("/settings", "Add a recipient before switching the schedule on.")
        for key, value in numbers.items():
            db.set_setting(key, str(value))
        if has_rows:
            for key, kind in (("recipients", "to"), ("cc", "cc"), ("bcc", "bcc")):
                db.set_setting(key, ", ".join(chosen[kind]))
        db.set_setting("weights", json.dumps(weights))
        if changed:  # an old form must not rewind a schedule that has since moved on
            db.set_setting("next_run_at", next_run)
        db.set_setting("priority_state", str(form.get("priority_state", "")).strip())
        for key in ("schedule_enabled", "exclude_nonprofits", "allow_catchall"):
            db.set_setting(key, "1" if form.get(key) == "on" else "0")
        return back("/settings", "Settings saved.")

    @app.post("/segments", dependencies=[Depends(csrf)])
    def save_segment(segment_id: str = Form(""), name: str = Form(""), rating: int = Form(...),
                     titles: str = Form(""), keywords: str = Form(""), enabled: str = Form(""),
                     action: str = Form("save")):
        if segment_id and not segment_id.isdigit():
            raise HTTPException(400)
        if action == "delete" and segment_id:
            db.delete_segment(int(segment_id))
            return back("/settings", "Segment deleted.")
        split = lambda text: [t.strip() for t in text.split(",") if t.strip()]
        if not name.strip() or not split(titles) or not 1 <= rating <= 10:
            return back("/settings", "A segment needs a name, at least one title and a rating from 1 to 10.")
        try:
            db.save_segment(int(segment_id) if segment_id else None, name.strip(), rating, split(titles),
                            split(keywords), enabled == "on")
        except Exception:
            return back("/settings", "Could not save: is that name already used?")
        return back("/settings", "Segment saved.")

    @app.post("/suppression", dependencies=[Depends(csrf)])
    async def suppression(files: list[UploadFile] = File(..., alias="file")):
        found = []
        for upload in files:  # read every file before adding any, so a rejected upload changes nothing
            raw = await upload.read(MAX_UPLOAD + 1)
            if len(raw) > MAX_UPLOAD:
                return back("/settings", f"{upload.filename} is larger than 2 MB. Nothing was added.")
            text = raw.decode("utf-8-sig", errors="replace")
            found += [m for row in csv.reader(io.StringIO(text)) for cell in row for m in EMAIL.findall(cell)]
        added = db.add_suppressed(found)
        return back("/settings", f"{added} addresses added to the do-not-send list.")

    @app.post("/test-email", dependencies=[Depends(csrf)])
    def test_email():
        try:
            mailer_factory().send([config.operator_email], "Lead Enrichment Agent test email",
                                  "Email delivery from the Lead Enrichment Agent is working.")
        except Exception as exc:
            logging.getLogger(__name__).warning("test email failed: %s", exc)
            return back("/", f"Test email failed: {exc}")
        return back("/", f"Test email sent to {config.operator_email}.")

    return app


def __getattr__(name: str):
    # `uvicorn app.web:app` builds the app on first access; importing the module has no side effects.
    if name == "app":
        globals()["app"] = build_app()
        return globals()["app"]
    raise AttributeError(name)
