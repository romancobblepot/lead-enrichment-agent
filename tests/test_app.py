"""Unit and end-to-end tests with fake Apollo and Gmail. No network, no credits."""
import io
import json
import re
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app import export, scoring
from app.apollo import ApolloClient, ApolloError
from app.config import Config
from app.db import Database
from app.mailer import MailError
from app.pipeline import Pipeline, RunBusy, _lock, quotas, select
from app.scheduler import tick
from app.segments import DEFAULT_WEIGHTS
from app.web import build_app


def person(i, **over):
    org = {"name": f"Clinic {i}", "phone": "+1 602-555-0100", "estimated_num_employees": 5,
           "naics_codes": ["621399"], "sic_codes": ["8011"], "industry": "medical practice", "keywords": [],
           "website_url": "http://example.com", "founded_year": 2000}
    org.update(over.pop("org", {}))
    base = {"id": f"p{i}", "name": f"Person {i}", "title": "Chiropractor", "email": f"p{i}@example.com",
            "email_status": "verified", "state": "Arizona", "city": "Mesa", "country": "United States",
            "seniority": "senior", "organization": org}
    base.update(over)
    return base


class FakeApollo:
    def __init__(self, people=None, balance=10_000):
        self.people = people if people is not None else [person(i) for i in range(30)]
        self.balance = balance
        self.enriched: list[str] = []
        self.fail_enrich: ApolloError | None = None
        self.cycle = "2026-02-05T00:00:00+00:00"

    def credit_cycle(self, attempts=4):
        if self.cycle is None:
            raise ApolloError("no cycle")
        return self.cycle, "2099-02-05T00:00:00+00:00"

    def credit_balance(self, attempts=4):
        return self.balance

    def search_people(self, filters, page, per_page=100):
        hits = [{"id": p["id"], "title": p["title"], "has_email": True} for p in self.people]
        return hits[(page - 1) * per_page: page * per_page], len(hits)

    def enrich(self, ids):
        if self.fail_enrich:
            raise self.fail_enrich
        self.enriched += ids
        found = [p for p in self.people if p["id"] in ids]
        return found, len(found)

    def close(self):
        pass


class FakeMailer:
    def __init__(self):
        self.sent = []
        self.copies = []  # (cc, bcc) for each message sent
        self.fail = False
        self.dead = False

    def check(self):
        if self.dead:
            raise MailError("token expired")

    def send(self, to, subject, body, attachments=None, html="", cc=(), bcc=()):
        if self.fail:
            raise MailError("boom")
        self.sent.append((to, subject, body, attachments or []))
        self.copies.append((list(cc), list(bcc)))
        return "id"


@pytest.fixture
def env(tmp_path):
    db = Database(tmp_path / "t.db", "me@example.com")
    apollo, mailer = FakeApollo(), FakeMailer()
    pipeline = Pipeline(db, lambda: apollo, lambda: mailer, 1000, "me@example.com")
    db.set_setting("leads_per_run", "10")
    return db, apollo, mailer, pipeline


def run(pipeline, db, mode="full"):
    return db.run(pipeline.run(mode))


# scoring
def test_score_is_bounded_and_explained():
    lead = scoring.to_lead(person(1))
    points, why = scoring.score(lead, 10, DEFAULT_WEIGHTS, "Arizona")
    assert 0 < points <= 100 and "Title rating" in why and "Priority state" in why
    assert scoring.score(lead, 5, DEFAULT_WEIGHTS, "Arizona")[0] < points
    assert scoring.score(lead, 10, {}, "Arizona")[0] == 0


@pytest.mark.parametrize("over,reason", [
    ({"email": ""}, "no email"), ({"email_status": "unverified"}, "email not verified"),
    ({"country": "Canada"}, "outside the United States"),
    ({"org": {"industry": "nonprofit organization management"}}, "non-profit"),
    ({"org": {"naics_codes": ["813219"]}}, "non-profit"), ({}, "")])
def test_disqualify(over, reason):
    lead = scoring.to_lead(person(1, **over))
    assert scoring.disqualify_reason(lead, exclude_nonprofits=True, allow_catchall=True) == reason


def test_select_covers_segments_and_respects_limit():
    pool = [(100, f"a{i}", "A") for i in range(20)] + [(70, f"b{i}", "B") for i in range(20)]
    chosen = select(pool, quotas([{"name": "A", "rating": 10}, {"name": "B", "rating": 7}], 4), 4)
    assert len(chosen) == 4 and {s for _, s in chosen} == {"A", "B"}


# export
def test_export_neutralises_formulas_but_keeps_phones():
    lead = {"name": "=HYPERLINK(\"x\")", "score": 5.0, "data": {"phone": "+1 602-555-0100", "naics": ["62"]}}
    sheet = load_workbook(io.BytesIO(export.to_xlsx([lead]))).active
    values = [c.value for c in sheet[2]]
    assert "'=HYPERLINK(\"x\")" in values and "+1 602-555-0100" in values
    assert b"'=HYPERLINK" in export.to_csv([lead])


# pipeline
def test_full_run_delivers_and_never_repeats(env):
    db, apollo, mailer, pipeline = env
    first = run(pipeline, db)
    assert first["status"] == "success" and first["stats"]["delivered"] == 10
    assert len(mailer.sent[0][3]) == 2 and mailer.sent[0][0] == ["me@example.com"]
    run(pipeline, db)
    assert len(apollo.enriched) == len(set(apollo.enriched)) == 20
    assert db.credits_spent() == 20


def test_preview_spends_and_sends_nothing(env):
    db, apollo, mailer, pipeline = env
    result = run(pipeline, db, "preview")
    assert result["stats"]["selected"] == 10 and not apollo.enriched and not mailer.sent


def test_failed_email_keeps_leads_and_does_not_pay_twice(env):
    db, apollo, mailer, pipeline = env
    mailer.fail = True
    assert run(pipeline, db)["status"] == "failed"
    assert db.counts()["new"] == 10
    mailer.fail = False
    assert run(pipeline, db, "deliver")["stats"]["delivered"] == 10
    assert len(apollo.enriched) == 10


@pytest.mark.parametrize("setting,value,expected", [
    ("leads_per_run", "3", 3), ("min_balance", "9996", 4), ("min_balance", "20000", 0)])
def test_credit_limits(env, setting, value, expected):
    db, apollo, _, pipeline = env
    db.set_setting(setting, value)
    run(pipeline, db)
    assert len(apollo.enriched) == expected


def test_install_cap(env):
    db, apollo, _, pipeline = env
    pipeline.install_credit_cap = 12
    run(pipeline, db)
    second = run(pipeline, db)
    assert len(apollo.enriched) == 12 and second["stats"]["credits_used"] == 2
    assert run(pipeline, db)["status"] == "warning"


def test_ambiguous_enrich_failure_is_counted_and_not_retried(env):
    db, apollo, _, pipeline = env
    apollo.fail_enrich = ApolloError("timeout", charged_unknown=True)
    assert run(pipeline, db)["status"] == "warning"
    assert db.credits_spent() == 10
    held = db.known_ids()
    apollo.fail_enrich = None
    run(pipeline, db)
    assert not held & set(apollo.enriched)


def test_definite_enrich_failure_releases_ids(env):
    db, apollo, mailer, pipeline = env
    apollo.fail_enrich = ApolloError("HTTP 422")
    run(pipeline, db)
    assert db.credits_spent() == 0 and not db.known_ids()
    assert any("needs attention" in m[1] for m in mailer.sent)


def test_suppression_and_duplicate_email(env):
    db, apollo, _, pipeline = env
    apollo.people = [person(1), person(2, email="p1@example.com"), person(3)]
    db.add_suppressed(["P3@example.com"])
    assert run(pipeline, db)["stats"]["qualified"] == 1


def test_only_one_run_at_a_time(env):
    pipeline = env[3]
    _lock.acquire()
    try:
        with pytest.raises(RunBusy):
            pipeline.run("preview")
    finally:
        _lock.release()


def test_schedule(env):
    db, _, _, pipeline = env
    started = []
    pipeline.start = lambda mode, trigger: started.append(mode)
    assert not tick(db, pipeline)
    db.set_setting("schedule_enabled", "1")
    start = datetime(2027, 1, 4, 14, tzinfo=timezone.utc)
    db.set_setting("next_run_at", start.isoformat())
    assert not tick(db, pipeline, start - timedelta(minutes=1))
    assert tick(db, pipeline, start + timedelta(days=30))
    assert datetime.fromisoformat(db.settings()["next_run_at"]) == start + timedelta(days=42)
    assert started == ["full"]


# apollo client
def client(handler):
    return ApolloClient("k", transport=httpx.MockTransport(handler), sleep=lambda s: None)


def test_free_calls_retry_but_paid_server_errors_do_not():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503) if len(calls) == 1 else httpx.Response(200, json={"num_credits_remaining": 7})

    assert client(handler).credit_balance() == 7 and len(calls) == 2
    calls.clear()
    with pytest.raises(ApolloError) as caught:
        client(handler).enrich(["a"])
    assert len(calls) == 1 and caught.value.charged_unknown


# web
@pytest.fixture
def web(tmp_path):
    config = Config("k", "i", "s", "r", "pw-for-tests", "secret", "me@example.com", tmp_path, False, 100)
    apollo, mailer = FakeApollo(), FakeMailer()
    app = build_app(config, lambda: apollo, lambda: mailer, start_scheduler=False)
    with TestClient(app) as test_client:
        yield test_client, app.state.db


def sign_in(c):
    c.post("/login", data={"password": "pw-for-tests"})
    return re.search(r'name="csrf" value="([0-9a-f]+)"', c.get("/").text).group(1)


def test_pages_need_a_session(web):
    c, _ = web
    for path in ("/", "/leads", "/settings", "/leads.csv", "/runs/1"):
        assert c.get(path, follow_redirects=False).status_code == 303
    assert c.post("/run", data={"mode": "full"}, follow_redirects=False).status_code == 303
    assert c.get("/health").json()["status"] == "ok"
    assert "Wrong password" in c.post("/login", data={"password": "no"}).text


def test_login_is_rate_limited(web):
    c, _ = web
    codes = [c.post("/login", data={"password": "no"}).status_code for _ in range(12)]
    assert codes[-1] == 429


def test_csrf_and_pages(web):
    c, db = web
    token = sign_in(c)
    assert c.post("/run", data={"mode": "full"}).status_code == 403
    for path in ("/", "/leads", "/settings", "/leads.csv", "/leads.xlsx"):
        assert c.get(path).status_code == 200
    db.save_lead("x", {})  # no-op for unknown id
    response = c.post("/segments", data={"csrf": token, "name": "New", "rating": 6, "titles": "a, b"})
    assert "Segment saved" in response.text


def test_settings_validation(web):
    c, db = web
    token = sign_in(c)
    good = {"csrf": token, "interval_days": 14, "leads_per_run": 50, 
            "min_balance": 100, "priority_share": 25, "recipient_rows": "1", "recipient_email": "a@example.com", "recipient_kind": "to", "priority_state": "Arizona",
            **{f"weight_{k}": v for k, v in DEFAULT_WEIGHTS.items()}}
    assert "Settings saved" in c.post("/settings", data=good).text
    assert db.settings()["recipients"] == "a@example.com"
    assert "not valid" in c.post("/settings", data={**good, "recipient_email": "nope"}).text
    assert "out of range" in c.post("/settings", data={**good, "leads_per_run": 9999}).text
    assert "Add a recipient" in c.post("/settings", data={**good, "recipient_email": "", "schedule_enabled": "on"}).text


def test_lead_text_is_escaped(web):
    c, db = web
    sign_in(c)
    db.reserve(["x"], {"x": "A"}, 1)
    db.save_lead("x", {"status": "new", "name": "<script>alert(1)</script>", "score": 1,
                       "data": {"website": "javascript:alert(1)"}})
    html = c.get("/leads").text
    assert "<script>alert" not in html and 'href="javascript' not in html


def test_suppression_upload(web):
    c, db = web
    token = sign_in(c)
    response = c.post("/suppression", data={"csrf": token},
                      files={"file": ("a.csv", b"Name,Email\nA,a@b.com\n", "text/csv")})
    assert "1 addresses added" in response.text


def test_suppression_upload_several_files(web):
    c, db = web
    token = sign_in(c)
    files = [("file", ("a.csv", b"a@b.com,only-in-a@x.com\n", "text/csv")), ("file", ("b.csv", b"c@d.com,A@B.com\n", "text/csv"))]
    assert "3 addresses added" in c.post("/suppression", data={"csrf": token}, files=files).text
    assert db.suppressed() == {"a@b.com", "c@d.com", "only-in-a@x.com"}


def test_suppression_upload_adds_nothing_if_one_file_is_too_large(web):
    c, db = web
    token = sign_in(c)
    files = [("file", ("a.csv", b"a@b.com\n", "text/csv")), ("file", ("big.csv", b"x" * 2_000_001, "text/csv"))]
    assert "big.csv is larger than 2 MB" in c.post("/suppression", data={"csrf": token}, files=files).text
    assert db.suppressed() == set()


# regressions from the independent code review
def test_stale_settings_form_does_not_rewind_the_schedule(web):
    c, db = web
    token = sign_in(c)
    db.set_setting("next_run_at", "2099-01-15T00:00:00+00:00")
    form = {"csrf": token, "interval_days": 14, "leads_per_run": 5, "min_balance": 0, "priority_share": 0,
            "recipient_rows": "1", "recipient_email": "a@example.com", "recipient_kind": "to", "next_run_at": "2001-01-01T00:00:00+00:00",
            "next_run_at_was": "2001-01-01T00:00:00+00:00", **{f"weight_{k}": 1 for k in DEFAULT_WEIGHTS}}
    assert "Settings saved" in c.post("/settings", data=form).text
    assert db.settings()["next_run_at"].startswith("2099")
    assert "in the past" in c.post("/settings", data={**form, "next_run_at_was": ""}).text


def test_odd_and_missing_records_do_not_lose_the_batch(env):
    db, apollo, _, pipeline = env
    apollo.people = [person(1, org={"estimated_num_employees": "5"}), person(2, org={"keywords": 7}), person(3)]
    apollo.enrich = lambda ids: ([p for p in apollo.people if p["id"] != "p3"], 2)
    result = run(pipeline, db)
    assert result["stats"]["delivered"] == 1 and db.credits_spent() == 2
    assert db.counts() == {"delivered": 1, "excluded": 2}


def test_suppression_applies_to_waiting_leads(env):
    db, _, mailer, pipeline = env
    mailer.fail = True
    run(pipeline, db)
    db.add_suppressed([l["email"] for l in db.leads(status="new")][:4])
    mailer.fail = False
    assert run(pipeline, db, "deliver")["stats"]["delivered"] == 6


def test_uncertain_send_is_not_repeated_until_requeued(env):
    db, _, mailer, pipeline = env

    def lost(*args, **kwargs):
        raise MailError("timeout", maybe_sent=True)

    mailer.send, send = lost, mailer.send
    run(pipeline, db)
    mailer.send = send
    assert db.counts()["unconfirmed"] == 10
    assert run(pipeline, db, "deliver")["stats"]["delivered"] == 0
    assert db.requeue_unconfirmed() == 10


def test_restart_is_reported(env):
    db, _, mailer, pipeline = env
    db.start_run("full", "schedule")
    pipeline.recover()
    assert db.runs(1)[0]["status"] == "interrupted" and "needs attention" in mailer.sent[0][1]


def test_bad_cookie_and_missing_volume(web, monkeypatch):
    from app.config import load_config
    c, _ = web
    response = c.get("/", headers={"cookie": "session=1:a.\u00e9".encode("latin-1")}, follow_redirects=False)
    assert response.status_code == 303
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    monkeypatch.delenv("RAILWAY_VOLUME_MOUNT_PATH", raising=False)
    with pytest.raises(RuntimeError):
        load_config()


@pytest.mark.parametrize("status,maybe", [(200, None), (400, False), (503, True)])
def test_gmail_mailer(status, maybe):
    from app.mailer import GmailMailer

    def handler(request):
        if "oauth2" in str(request.url):
            return httpx.Response(200, json={"access_token": "t"})
        return httpx.Response(status, json={"id": "m1"})

    mailer = GmailMailer("a", "b", "c", transport=httpx.MockTransport(handler))
    if maybe is None:
        assert mailer.send(["x@example.com"], "s", "b", [("a.csv", b"1", "text/csv")]) == "m1"
    else:
        with pytest.raises(MailError) as caught:
            mailer.send(["x@example.com"], "s", "b")
        assert caught.value.maybe_sent is maybe


def test_email_has_a_button_to_the_app_and_escapes_lead_text():
    import base64
    from email import message_from_bytes, policy

    from app.mailer import GmailMailer
    sent = []

    def handler(request):
        if "oauth2" in str(request.url):
            return httpx.Response(200, json={"access_token": "t"})
        sent.append(message_from_bytes(base64.urlsafe_b64decode(json.loads(request.content)["raw"]),
                                       policy=policy.default))
        return httpx.Response(200, json={"id": "m1"})

    mailer = GmailMailer("a", "b", "c", transport=httpx.MockTransport(handler), app_url="https://app.example")
    mailer.send(["x@example.com"], "s", "<script>x</script>", [("a.csv", b"1", "text/csv")])
    page = sent[0].get_body(preferencelist=("html",)).get_content()
    assert 'href="https://app.example"' in page and "Open the lead app" in page and "<script>" not in page
    assert "https://app.example" in sent[0].get_body(preferencelist=("plain",)).get_content()
    assert [a.get_filename() for a in sent[0].iter_attachments()] == ["a.csv"]


def test_lead_email_summary_counts_and_escapes():
    from app import report

    def lead(n, score, state, phone="+1 602 555 0100", name=None):
        return {"score": score, "name": name or f"N{n}", "title": "DC", "company": "C", "city": "Mesa",
                "state": state, "segment": f"S{n}", "email": f"n{n}@x.com",
                "data": {"phone": phone, "email_status": "verified"}}

    leads = [lead(1, 91, "Arizona", name="<img src=x>"), lead(2, 80, "Texas", phone="")]
    leads += [lead(n, 60, "Ohio") for n in range(3, 9)]
    s = report.summarise(leads, "Arizona")
    assert (s["total"], s["strong"], s["phones"], s["in_state"], s["average"]) == (8, 2, 7, 1, 66)
    assert s["segments"][-1] == ("Other", 3) and len(s["top"]) == 5
    text, rich = report.render(leads, "Arizona")
    linked_text, linked = report.render(leads, "Arizona", "https://app.example")
    assert linked.index("Note for you: the attached spreadsheets and webapp link are at the bottom.") < linked.index("Top new leads") < linked.index("By state") < linked.index(">Your next steps<") and linked.count(">Open the lead app<") == 1
    assert "attached spreadsheet" in linked and "https://app.example" in linked_text
    assert "max-width:620px;margin:0 auto" in rich
    assert "Open the lead app" not in rich and "password" not in rich
    signed_text, signed = report.render(leads, "Arizona", "https://app.example", "Sam <Sender>", "sam@example.com")
    assert "contact me at sam@example.com ASAP" in signed_text and signed_text.endswith("Have a great day.\nBest,\nSam <Sender>\n")
    assert "Have a great day.<br>Best,<br>Sam &lt;Sender&gt;</p></div>" in signed and "password that has been provided" in signed
    from app.mailer import html_body
    assert html_body(linked_text, "https://app.example", linked).count(">Open the lead app<") == 1
    assert "8 new leads" in text and "<img" not in rich and "&lt;img" in rich and "N6" not in rich


def test_credit_cap_resets_only_when_apollo_starts_a_new_cycle(env):
    db, apollo, _, pipeline = env
    pipeline.install_credit_cap = 4
    apollo.people = [person(i) for i in range(1, 30)]
    run(pipeline, db)
    assert len(apollo.enriched) == 4 and db.credits_spent() == 4
    for cycle in ("2026-02-05T00:00:00+00:00", None, "2025-02-05T00:00:00+00:00"):  # same, unreadable, older
        apollo.cycle = cycle
        run(pipeline, db)
        assert len(apollo.enriched) == 4 and db.credits_spent() == 4
    apollo.cycle = "2027-02-05T00:00:00+00:00"
    run(pipeline, db)
    assert len(apollo.enriched) == 8 and db.credits_spent() == 4


def test_apollo_cycle_start():
    reply = {"current_credit_cycle": {"start_date": "2026-02-05T00:28:31.000+00:00"}}
    assert client(lambda r: httpx.Response(200, json=reply)).credit_cycle() == (reply["current_credit_cycle"]["start_date"], "")
    with pytest.raises(ApolloError):
        client(lambda r: httpx.Response(200, json={})).credit_cycle()


def plan(**changes):
    return {"schedule_enabled": "1", "interval_days": "14", "leads_per_run": "500",
            "min_balance": "0", "next_run_at": "", **changes}


@pytest.mark.parametrize("settings,spent,balance,ok,expected", [
    (plan(), 0, 14118, True, "good enough to last until the credits renew on 5 Feb 2027: 3 runs before then, "
                             "using about 2,502"),
    (plan(interval_days="1"), 0, 14118, False, "run on 14 Jan 2027 is the last one with credits (17 runs in all, "
                                               "the last with only 774 credits)"),
    (plan(interval_days="1", leads_per_run="100"), 0, 14118, True, "39 runs before then, using about 6,513"),
    (plan(interval_days="1", leads_per_run="200"), 0, 14118, True, "could run out before then"),
    (plan(), 14000, 14118, False, "the last with only 118 credits"),
    (plan(min_balance="20000"), 0, 14118, False, "No credits are available"),
    (plan(next_run_at="2027-03-01T00:00:00+00:00"), 0, 14118, True, "No run is due before"),
    (plan(schedule_enabled="0"), 0, 14118, True, "The schedule is off"),
])
def test_forecast(settings, spent, balance, ok, expected):
    from app.forecast import forecast
    result = forecast(settings, spent, 14118, balance, "2027-02-05T00:28:31+00:00",
                      datetime(2026, 12, 29, tzinfo=timezone.utc))
    assert result["ok"] is ok and expected in " ".join(result["lines"])


def test_forecast_without_apollo_dates_does_not_claim_it_is_enough():
    from app.forecast import forecast
    result = forecast(plan(), 0, 14118, None, None, datetime(2026, 12, 29, tzinfo=timezone.utc))
    assert not result["ok"] and "could not be read" in result["lines"][-1]


def test_pages_show_the_forecast(web):
    c, _ = web
    sign_in(c)
    for path in ("/", "/settings"):
        text = c.get(path).text
        assert "How long the credits last" in text and "Not enough to last until renewal on 5 Feb 2099" in text


def test_forecast_button_uses_unsaved_values_and_saves_nothing(web):
    c, db = web
    token = sign_in(c)
    before = db.settings()
    form = {"csrf": token, "schedule_enabled": "on", "interval_days": "7", "leads_per_run": "30",
            "min_balance": "0", "next_run_at": ""}
    text = c.post("/settings/forecast", data=form).text
    assert "about 50 credits to find 30 leads (never more than 60), every 7 days" in text and "not saved yet" in text
    assert db.settings() == before
    assert "out of range" in c.post("/settings/forecast", data={**form, "interval_days": "0"}).text
    assert "not valid" in c.post("/settings/forecast", data={**form, "leads_per_run": ""}).text
    assert c.post("/settings/forecast", data={**form, "csrf": "bad"}).status_code == 403


def test_next_run_dropdown(web):
    c, db = web
    token = sign_in(c)
    base = {"csrf": token, "interval_days": 14, "leads_per_run": 5, "min_balance": 0,
            "priority_share": 0, "recipient_rows": "1", "recipient_email": "a@example.com", "recipient_kind": "to",
            **{f"weight_{k}": 1 for k in DEFAULT_WEIGHTS}}
    db.set_setting("next_run_at", "2099-01-15T14:00:30+00:00")
    page = c.get("/settings").text
    assert re.search(r'<option value="at" selected', page) and "Scheduled run" in page and 'value="2099-01-15T14:00"' in page
    keep = {**base, "next_run_mode": "at", "next_run_at": "2099-01-15T14:00", "next_run_at_was": "2099-01-15T14:00"}
    c.post("/settings", data=keep)
    assert db.settings()["next_run_at"] == "2099-01-15T14:00:30+00:00"  # untouched, seconds and all
    c.post("/settings", data={**keep, "next_run_at": "2099-03-01T09:30"})
    assert db.settings()["next_run_at"] == "2099-03-01T09:30:00+00:00"
    assert "Choose a date and time" in c.post("/settings", data={**keep, "next_run_at": ""}).text
    c.post("/settings", data={**keep, "next_run_mode": "now"})
    assert db.settings()["next_run_at"] == ""
    assert re.search(r'<option value="now" selected', c.get("/settings").text)  # nothing booked yet
    assert re.search(r'<option value="now" selected', c.get("/settings").text)
    # a page loaded while nothing was booked must not wipe a date booked since
    db.set_setting("next_run_at", "2099-05-01T00:00:00+00:00")
    c.post("/settings", data={**base, "next_run_mode": "now", "next_run_at": "", "next_run_at_was": ""})
    assert db.settings()["next_run_at"].startswith("2099-05-01")


@pytest.mark.parametrize("stored,shown", [("2099-01-12T14:00:00+00:00", "12 Jan 2099, 2:00 PM (UTC)"),
                                          ("2099-01-12T00:05:00+00:00", "12 Jan 2099, 12:05 AM (UTC)"),
                                          ("2099-01-12T12:00:00+00:00", "12 Jan 2099, 12:00 PM (UTC)")])
def test_overview_shows_the_next_run_on_a_12_hour_clock(web, stored, shown):
    c, db = web
    sign_in(c)
    db.set_setting("next_run_at", stored)
    assert shown in c.get("/").text


def test_recipients_with_cc_and_bcc(web):
    c, db = web
    token = sign_in(c)
    form = {"csrf": token, "interval_days": 14, "leads_per_run": 5, "min_balance": 0,
            "priority_share": 0, "recipient_rows": "1",
            **{f"weight_{k}": 1 for k in DEFAULT_WEIGHTS}}

    def save(*pairs):
        return c.post("/settings", data={**form, "recipient_email": [e for e, _ in pairs],
                                         "recipient_kind": [k for _, k in pairs]}).text

    assert "Settings saved" in save(("a@x.com", "to"), ("", "cc"), ("b@x.com", "cc"), ("c@x.com", "bcc"))
    saved = db.settings()
    assert (saved["recipients"], saved["cc"], saved["bcc"]) == ("a@x.com", "b@x.com", "c@x.com")
    page = c.get("/settings").text
    for address, kind in (("a@x.com", "to"), ("b@x.com", "cc"), ("c@x.com", "bcc")):
        assert re.search(rf'value="{address}".*?<option value="{kind}" selected', page, re.S)
    assert "listed twice" in save(("a@x.com", "to"), ("A@x.com", "bcc"))
    assert "Primary recipient" in save(("b@x.com", "cc"))
    assert "not valid" in save(("a@x.com", "everyone"))
    assert db.settings()["cc"] == "b@x.com"
    c.post("/settings", data={k: v for k, v in form.items() if k != "recipient_rows"})  # a page without the rows
    assert db.settings()["recipients"] == "a@x.com"
    assert "Settings saved" in save()
    assert db.settings()["recipients"] == ""


def test_lead_email_goes_to_cc_and_bcc(env):
    db, _, mailer, pipeline = env
    db.set_setting("cc", "b@x.com")
    db.set_setting("bcc", "c@x.com")
    run(pipeline, db)
    assert mailer.copies[-1] == (["b@x.com"], ["c@x.com"])


def test_mailer_sets_cc_and_bcc_headers():
    import base64
    from email import message_from_bytes, policy

    from app.mailer import GmailMailer
    sent = []

    def handler(request):
        if "oauth2" in str(request.url):
            return httpx.Response(200, json={"access_token": "t"})
        sent.append(message_from_bytes(base64.urlsafe_b64decode(json.loads(request.content)["raw"]),
                                       policy=policy.default))
        return httpx.Response(200, json={"id": "m1"})

    mailer = GmailMailer("a", "b", "c", transport=httpx.MockTransport(handler))
    mailer.send(["a@x.com"], "s", "b", cc=["b@x.com"], bcc=["c@x.com"])
    mailer.send(["a@x.com"], "s", "b")
    assert (sent[0]["To"], sent[0]["Cc"], sent[0]["Bcc"]) == ("a@x.com", "b@x.com", "c@x.com")
    assert sent[1]["Cc"] is None and sent[1]["Bcc"] is None


def add_leads(db, run_id, days_ago, count, prefix):
    ids = [f"{prefix}{i}" for i in range(count)]
    db.reserve(ids, {i: "Chiropractors" for i in ids}, run_id)
    stamp = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(timespec="seconds")
    for i in ids:
        db.save_lead(i, {"status": "new", "exclude_reason": "", "score": 50, "breakdown": "", "name": f"Name {i}",
                         "title": "DC", "company": "C", "email": f"{i}@x.com", "city": "", "state": "Ohio", "data": {}})
    with db.connect() as con:
        con.execute("UPDATE leads SET found_at=? WHERE run_id=?", (stamp, run_id))


def shown(page):
    return len(re.findall(r'name="apollo_id"', page))


def test_leads_date_filters(web):
    c, db = web
    sign_in(c)
    for run_id, days_ago, count in ((1, 100, 1), (2, 40, 2), (3, 20, 3), (4, 10, 4), (5, 2, 5)):
        add_leads(db, run_id, days_ago, count, f"r{run_id}-")
    for period, expected in (("", 15), ("last_run", 5), ("7", 5), ("14", 9), ("30", 12), ("90", 14)):
        assert shown(c.get(f"/leads?period={period}").text) == expected, period

    def day(days_ago):
        return (datetime.now(timezone.utc) - timedelta(days=days_ago)).date().isoformat()

    custom = f"/leads?period=custom&from={day(40)}&to={day(20)}"  # both ends included
    assert shown(c.get(custom).text) == 5
    assert shown(c.get(f"/leads?period=custom&from={day(10)}").text) == 9
    assert "after the To date" in c.get(f"/leads?period=custom&from={day(1)}&to={day(5)}").text
    assert "not a valid date" in c.get("/leads?period=custom&from=garbage").text
    assert c.get("/leads.csv?period=7").text.count("@x.com") == 5


def test_leads_are_paginated_but_downloads_are_not(web):
    c, db = web
    token = sign_in(c)
    add_leads(db, 1, 1, 230, "a")
    for query, rows, label in (("", 50, "1–50 of 230"), ("per=100&page=3", 30, "201–230 of 230"),
                               ("per=200&page=2", 30, "201–230 of 230"), ("per=7&page=x", 50, "1–50 of 230"),
                               ("per=50&page=99", 30, "201–230 of 230")):
        page = c.get(f"/leads?{query}").text
        assert shown(page) == rows and label in page, query
    link = re.search(r'href="(/leads\.csv\?[^"]*)"', c.get("/leads?per=100&page=2&state=Ohio").text)[1]
    assert "page" not in link and "per=" not in link and "state=Ohio" in link
    assert c.get("/leads.csv?per=50&page=2").text.count("@x.com") == 230
    sheet = load_workbook(io.BytesIO(c.get("/leads.xlsx?per=50").content)).active
    assert sheet.max_row == 231
    # saving an outcome keeps the filters and page
    reply = c.post("/leads/outcome", data={"csrf": token, "apollo_id": "a1", "value": "contacted",
                                           "back": "state=Ohio&per=100&page=2&next=//evil.example"},
                   follow_redirects=False)
    assert reply.headers["location"].startswith("/leads?state=Ohio&per=100&page=2&msg=")


def people_where_every_other_one_fails(count):
    people = [person(i) for i in range(count)]
    for p in people[::2]:
        p["email_status"] = "unavailable"
    return people


def test_a_run_tops_up_until_it_has_the_leads_wanted(env):
    db, apollo, _, pipeline = env
    apollo.people = people_where_every_other_one_fails(60)
    result = run(pipeline, db)
    assert result["stats"]["qualified"] == 10
    assert 10 < len(apollo.enriched) <= 20 and result["stats"]["credits_used"] == len(apollo.enriched)


def test_a_run_never_spends_more_than_twice_the_leads_wanted(env):
    db, apollo, _, pipeline = env
    apollo.people = [{**person(i), "email_status": "unavailable"} for i in range(60)]
    result = run(pipeline, db)
    assert len(apollo.enriched) == 20 and result["stats"]["qualified"] == 0


def test_credit_estimate_follows_how_many_qualified_before():
    from app.forecast import credits_for
    assert credits_for(100) == 167                       # the testing run: 18 of 30
    assert credits_for(100, good=900, total=970) == 109  # nearly everyone qualifies
    assert credits_for(100, good=0, total=5000) == 200   # never estimates past the hard limit


def test_explanations_are_behind_info_icons(web):
    c, _ = web
    sign_in(c)
    for path, count in (("/", 2), ("/leads", 1), ("/settings", 8)):
        page = c.get(path).text
        assert page.count('class="info') >= count, path
    assert "<small>Saves nothing" not in c.get("/settings").text


def test_email_stat_boxes_are_an_even_grid():
    from app import report
    lead = {"score": 90, "segment": "Chiropractors", "state": "Arizona", "city": "Mesa", "name": "A", "title": "DC",
            "company": "C", "email": "a@x.com", "data": {}}
    for state, filled in (("Arizona", 6), ("", 5)):
        grid = report.render([lead], state)[1].split("</table>")[0]
        rows = grid.split("<tr>")[1:]
        assert [row.count("<td") for row in rows] == [3, 3] and grid.count("<div style=\"font-size:19px") == filled


def test_help_page_shows_one_section_at_a_time_and_its_pictures_exist(web):
    c, _ = web
    assert c.get("/help", follow_redirects=False).status_code == 303
    sign_in(c)
    keys, pictures = ("start", "overview", "leads", "settings"), set()
    for key in keys:
        page = c.get(f"/help?section={key}").text
        assert [k for k in keys if f'<section class="card" id="{k}">' in page] == [key]
        assert f'href="/help?section={key}" aria-current="page"' in page
        pictures |= set(re.findall(r'src="(/static/help/[\w-]+\.png)"', page))
    assert 'id="start"' in c.get("/help?section=nonsense").text
    assert len(pictures) == 12 and all(c.get(p).status_code == 200 for p in pictures)
    assert "Lead Enrichment Agent" in page and c.get("/static/icon.svg").status_code == 200


def test_run_history_filters_and_pages(web):
    c, db = web
    sign_in(c)
    now_ = datetime.now(timezone.utc)
    with db.connect() as con:
        for i in range(1, 121):
            con.execute("INSERT INTO runs (mode, trigger, status, started_at, stats) VALUES (?, ?, ?, ?, ?)",
                        ("full" if i % 2 else "preview", "schedule" if i % 10 == 0 else "manual",
                         "failed" if i <= 3 else "success", (now_ - timedelta(days=120.5 - i)).isoformat(timespec="seconds"),
                         json.dumps({"qualified": i, "delivered": i // 2, "credits_used": i * 2})))

    def ids(query):
        return [int(n) for n in re.findall(r'href="/runs/(\d+)"', c.get("/?" + query).text)]

    assert ids("") == list(range(120, 70, -1)) and "1–50 of 120" in c.get("/").text
    assert ids("per=100&page=2") == list(range(20, 0, -1))
    assert ids("id=7") == [7] and ids("status=failed") == [3, 2, 1] and len(ids("mode=preview&per=200")) == 60
    assert len(ids("trigger=schedule")) == 12
    assert ids("qualified=119") == [120, 119] and ids("sent=60") == [120] and ids("credits=238") == [120, 119]
    assert ids("period=last_run") == [120] and ids("period=last_run&id=3") == [] and len(ids("period=7")) == 7
    assert "after the To date" in c.get("/?period=custom&from=2026-02-02&to=2026-01-01").text
    assert ids("id=abc&qualified=-1&page=zz") == list(range(120, 70, -1))
    link = re.search(r'href="(/\?[^"]*page=2)#runs"', c.get("/?status=success").text)[1]
    assert "status=success" in link and "per=50" in link


def test_a_runs_delivered_leads_can_be_sent_again(web):
    c, db = web
    token = sign_in(c)
    with db.connect() as con:
        con.execute("INSERT INTO runs (mode, trigger, status, started_at) VALUES ('full', 'manual', 'success', '2026-01-01')")
        for i, (status, run) in enumerate((("delivered", 1), ("delivered", 1), ("excluded", 1), ("delivered", 2))):
            con.execute("INSERT INTO leads (apollo_id, status, segment, run_id, found_at) VALUES (?, ?, 's', ?, '2026-01-01')",
                        (str(i), status, run))
    assert "Send these leads again" in c.get("/runs/1").text
    assert c.post("/runs/1/requeue", data={"csrf": "wrong"}).status_code == 403
    done = c.post("/runs/1/requeue", data={"csrf": token}).text
    assert "2 leads will be included in the next email" in done and "Send these leads again" not in done
    assert db.counts() == {"new": 2, "excluded": 1, "delivered": 1}


def test_run_log_rows_do_not_borrow_the_info_icon_style(web):
    c, db = web
    sign_in(c)
    with db.connect() as con:
        con.execute("INSERT INTO runs (mode, trigger, status, started_at, stats) VALUES ('preview', 'manual', 'success', "
                    "'2026-01-01', ?)", (json.dumps({"by_segment": {"Chiropractors": 3}}),))
        con.execute("INSERT INTO run_events (run_id, at, step, level, message) VALUES (1, '2026-01-01T09:00:00', 'search', 'info', 'hi')")
    text = c.get("/runs/1").text
    assert '<tr class="level-info">' in text and '<tr class="info">' not in text
    assert "Chiropractors <b>3</b>" in text and "{&#39;" not in text


def test_run_now_asks_before_spending(web):
    c, db = web
    sign_in(c)
    db.set_setting("leads_per_run", "50")
    db.set_setting("recipients", "a@example.com")
    db.set_setting("bcc", "b@example.com")
    text = c.get("/").text
    asked = re.search(r'value="full"[^>]*data-confirm="([^"]*)"', text)[1]
    assert "50 new qualified leads" in asked and "never more than 100" in asked and "Do you want to proceed?" in asked
    assert "a@example.com, b@example.com" in asked and "already waiting" not in asked
    assert text.count("data-confirm=") == 1 and "/static/confirm.js" in text


def test_leads_filters_take_several_values_each(web):
    c, db = web
    token = sign_in(c)
    with db.connect() as con:
        for i, (state, segment, status) in enumerate((("Arizona", "A", "new"), ("Texas", "B", "delivered"),
                                                      ("Ohio", "A", "excluded"), ("Utah", "C", "new"))):
            con.execute("INSERT INTO leads (apollo_id, status, segment, state, name, run_id, found_at) "
                        "VALUES (?, ?, ?, ?, ?, 1, '2026-01-01')", (str(i), status, segment, state, f"Person{i}"))

    def names(query):
        return sorted(set(re.findall(r"Person\d", c.get("/leads?" + query).text)))

    two = "state=Arizona&state=Texas"
    assert names(two) == ["Person0", "Person1"] and names(two + "&status=new") == ["Person0"]
    assert names("segment=A&segment=C&status=new&status=excluded") == ["Person0", "Person2", "Person3"]
    assert len(names("state=&status=")) == 4
    page = c.get("/leads?" + two).text
    assert page.count(">Deselect all</button>") == 3
    assert 'value="delivered"' in page and 'name="status" value="new"' not in page
    assert "2 selected" in page and "/leads.csv?state=Arizona&amp;state=Texas" in page
    csv = c.get("/leads.csv?" + two).text
    assert "Person1" in csv and "Person2" not in csv
    saved = c.post("/leads/outcome", data={"csrf": token, "apollo_id": "0", "value": "", "back": two},
                   follow_redirects=False)
    assert saved.headers["location"].startswith("/leads?state=Arizona&state=Texas&")


# regressions from the independent requirements review
def test_dead_gmail_token_stops_before_any_credit(env):
    db, apollo, mailer, pipeline = env
    mailer.dead = True
    assert run(pipeline, db)["status"] == "failed" and not apollo.enriched


def test_institutions_are_not_paid_for_and_size_never_rejects(env):
    db, apollo, _, pipeline = env
    apollo.people = [person(1, org={"name": "State University"}), person(2, org={"estimated_num_employees": 9000}),
                     person(3)]
    original = apollo.search_people
    apollo.search_people = lambda f, page, per_page=100: (
        [{**hit, "organization": {"name": p["organization"]["name"]}}
         for hit, p in zip(original(f, page)[0], apollo.people)], 3)
    result = run(pipeline, db)
    assert "p1" not in apollo.enriched and "p2" in apollo.enriched  # 9,000 staff is no reason to reject
    assert result["stats"]["excluded"] == {} and result["stats"]["qualified"] == 2


def test_priority_state_is_searched_first(env):
    db, apollo, _, pipeline = env
    seen = []
    original = apollo.search_people
    apollo.search_people = lambda f, page, per_page=100: (seen.append(f["person_locations"]), original(f, page))[1]
    run(pipeline, db, "preview")
    assert seen[0] == ["Arizona, US"] and ["United States"] in seen


def test_nothing_new_still_sends_a_note(env):
    db, apollo, mailer, pipeline = env
    apollo.people = []
    run(pipeline, db)
    assert "no new leads" in mailer.sent[-1][1]


def test_same_person_under_a_new_id_is_not_repeated(env):
    db, apollo, _, pipeline = env
    apollo.people = [person(1)]
    run(pipeline, db)
    apollo.people = [person(2, name="Person 1", org={"name": "Clinic 1"})]
    assert run(pipeline, db)["stats"]["qualified"] == 0


def test_priority_state_takes_only_its_share_and_search_has_no_size_limit(env):
    db, apollo, _, pipeline = env
    az = [{"id": f"az{i}", "title": "Chiropractor", "has_email": True} for i in range(50)]
    rest = [{"id": f"us{i}", "title": "Chiropractor", "has_email": True} for i in range(50)]
    filters = []

    def search(f, page, per_page=100):
        filters.append(f)
        hits = az if f["person_locations"] == ["Arizona, US"] else rest
        return (hits, 50) if page == 1 else ([], 50)

    apollo.search_people = search
    for segment in db.segments()[1:]:
        db.save_segment(segment["id"], segment["name"], segment["rating"], segment["titles"],
                        segment["keywords"], False)
    chosen = []
    apollo.enrich = lambda ids: (chosen.extend(ids), ([], 0))[1]
    run(pipeline, db)
    # 10 planned plus 10 spares (nobody qualifies here): the state keeps its quarter in both
    assert sum(i.startswith("az") for i in chosen[:10]) == 3
    assert sum(i.startswith("az") for i in chosen) == 5 and len(chosen) == 20
    assert not any("organization_num_employees_ranges" in f for f in filters)


@pytest.mark.parametrize("limit", [10, 30, 100, 500])
def test_priority_share_holds_at_every_run_size(limit):
    segments = [{"name": f"S{i}", "rating": 7 + i % 4} for i in range(26)]
    pool = [(s["rating"] * 10, f"az-{s['name']}-{n}", s["name"]) for s in segments for n in range(8)]
    pool += [(s["rating"] * 10, f"us-{s['name']}-{n}", s["name"]) for s in segments for n in range(40)]
    priority = {i for _, i, _ in pool if i.startswith("az")}
    chosen = select(pool, quotas(segments, limit), limit, priority, 0.25)
    assert len(chosen) == limit == len({i for i, _ in chosen})
    assert sum(i in priority for i, _ in chosen) == int(limit * 0.25 + 0.5)


@pytest.mark.parametrize("name,expected", [
    ("College Park Family Chiropractic", False), ("University Animal Hospital", False),
    ("Orange County Integrative Medicine", False), ("County Line Animal Hospital", False),
    ("University of Arizona", True), ("Arizona State University", True), ("Duke University", True),
    ("Mesa Public Schools", True), ("Banner Health System", True)])
def test_institution_names(name, expected):
    assert scoring.is_institution(name) is expected


def test_credit_limit_does_not_claim_there_were_no_leads(env):
    db, _, mailer, pipeline = env
    db.set_setting("min_balance", "20000")
    run(pipeline, db)
    assert not any("no new leads" in m[1] for m in mailer.sent)
