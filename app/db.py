"""SQLite storage. One short-lived connection per operation, safe across threads."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

from .segments import DEFAULT_SEGMENTS, DEFAULT_WEIGHTS

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS segments (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, rating INTEGER NOT NULL,
    titles TEXT NOT NULL, keywords TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
    max_size INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS leads (
    apollo_id TEXT PRIMARY KEY, status TEXT NOT NULL, exclude_reason TEXT NOT NULL DEFAULT '',
    segment TEXT NOT NULL, score REAL NOT NULL DEFAULT 0, breakdown TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '', company TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '', city TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT '',
    data TEXT NOT NULL DEFAULT '{}', outcome TEXT NOT NULL DEFAULT '', run_id INTEGER NOT NULL,
    found_at TEXT NOT NULL, delivered_at TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS leads_email ON leads (email);
CREATE INDEX IF NOT EXISTS leads_status ON leads (status);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, mode TEXT NOT NULL, trigger TEXT NOT NULL,
    status TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT NOT NULL DEFAULT '',
    stats TEXT NOT NULL DEFAULT '{}', error TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS run_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL, at TEXT NOT NULL,
    step TEXT NOT NULL, level TEXT NOT NULL, message TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS suppression (email TEXT PRIMARY KEY);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: Path, operator_email: str = "") -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript(SCHEMA)
        self._seed(operator_email)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        con = sqlite3.connect(self.path, timeout=30)
        con.row_factory = sqlite3.Row
        try:
            with con:
                yield con
        finally:
            con.close()

    def _seed(self, operator_email: str) -> None:
        defaults = {
            "schedule_enabled": "1",
            "interval_days": "14",
            # one interval out: a fresh install must not spend credits the moment it starts
            "next_run_at": (datetime.now(timezone.utc) + timedelta(days=14)).isoformat(timespec="seconds"),
            "recipients": operator_email,
            "cc": "",
            "bcc": "",
            "leads_per_run": "100",
            "min_balance": "500",
            "priority_state": "Arizona",
            "exclude_nonprofits": "1",
            "priority_share": "25",
            "allow_catchall": "1",
            "weights": json.dumps(DEFAULT_WEIGHTS),
        }
        with self.connect() as con:
            con.executemany("INSERT OR IGNORE INTO settings VALUES (?, ?)", defaults.items())
            if con.execute("SELECT COUNT(*) FROM segments").fetchone()[0] == 0:
                con.executemany(
                    "INSERT INTO segments (name, rating, titles, keywords) VALUES (?, ?, ?, ?)",
                    [(s["name"], s["rating"], json.dumps(s["titles"]), json.dumps(s["keywords"]))
                     for s in DEFAULT_SEGMENTS])

    # settings
    def settings(self) -> dict[str, str]:
        with self.connect() as con:
            return {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM settings")}

    def set_setting(self, key: str, value: str) -> None:
        with self.connect() as con:
            con.execute("INSERT INTO settings VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, value))

    # segments
    def segments(self, enabled_only: bool = False) -> list[dict]:
        sql = "SELECT * FROM segments" + (" WHERE enabled=1" if enabled_only else "") + " ORDER BY rating DESC, id"
        with self.connect() as con:
            return [{**dict(r), "titles": json.loads(r["titles"]), "keywords": json.loads(r["keywords"])}
                    for r in con.execute(sql)]

    def save_segment(self, segment_id: int | None, name: str, rating: int, titles: list[str],
                     keywords: list[str], enabled: bool) -> None:
        values = (name, rating, json.dumps(titles), json.dumps(keywords), int(enabled))
        with self.connect() as con:
            if segment_id is None:
                con.execute("INSERT INTO segments (name, rating, titles, keywords, enabled) VALUES (?,?,?,?,?)",
                            values)
            else:
                con.execute("UPDATE segments SET name=?, rating=?, titles=?, keywords=?, enabled=? WHERE id=?",
                            (*values, segment_id))

    def delete_segment(self, segment_id: int) -> None:
        with self.connect() as con:
            con.execute("DELETE FROM segments WHERE id=?", (segment_id,))

    # runs
    def start_run(self, mode: str, trigger: str) -> int:
        with self.connect() as con:
            cur = con.execute("INSERT INTO runs (mode, trigger, status, started_at) VALUES (?,?, 'running', ?)",
                              (mode, trigger, now()))
            return int(cur.lastrowid)

    def finish_run(self, run_id: int, status: str, stats: dict, error: str = "") -> None:
        with self.connect() as con:
            con.execute("UPDATE runs SET status=?, finished_at=?, stats=?, error=? WHERE id=?",
                        (status, now(), json.dumps(stats), error, run_id))

    def interrupt_stale_runs(self) -> list[int]:
        with self.connect() as con:
            ids = [r[0] for r in con.execute("SELECT id FROM runs WHERE status='running'")]
            con.execute("UPDATE runs SET status='interrupted', finished_at=? WHERE status='running'", (now(),))
        return ids

    def log(self, run_id: int, step: str, message: str, level: str = "info") -> None:
        with self.connect() as con:
            con.execute("INSERT INTO run_events (run_id, at, step, level, message) VALUES (?,?,?,?,?)",
                        (run_id, now(), step, level, message))

    def _run_where(self, run_id: int | None = None, mode: str = "", trigger: str = "", status: str = "",
                   since: str = "", until: str = "", qualified: int | None = None, sent: int | None = None,
                   credits: int | None = None) -> tuple[str, list]:
        where, args = ["1"], []
        for condition, value in (("mode=?", mode), ("trigger=?", trigger), ("status=?", status),
                                 ("started_at>=?", since), ("started_at<?", until)):
            if value:
                where.append(condition)
                args.append(value)
        if run_id is not None:
            where.append("id=?")
            args.append(run_id)
        for key, least in (("qualified", qualified), ("delivered", sent), ("credits_used", credits)):
            if least is not None:
                where.append(f"COALESCE(json_extract(stats, '$.{key}'), 0)>=?")
                args.append(least)
        return " AND ".join(where), args

    def runs(self, limit: int = 30, offset: int = 0, **filters) -> list[dict]:
        """Newest first."""
        where, args = self._run_where(**filters)
        with self.connect() as con:
            rows = con.execute(f"SELECT * FROM runs WHERE {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                               (*args, limit, offset)).fetchall()
        return [{**dict(r), "stats": json.loads(r["stats"])} for r in rows]

    def count_runs(self, **filters) -> int:
        where, args = self._run_where(**filters)
        with self.connect() as con:
            return con.execute(f"SELECT COUNT(*) FROM runs WHERE {where}", args).fetchone()[0]

    def run(self, run_id: int) -> dict | None:
        with self.connect() as con:
            r = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return {**dict(r), "stats": json.loads(r["stats"])} if r else None

    def events(self, run_id: int) -> list[dict]:
        with self.connect() as con:
            return [dict(r) for r in con.execute("SELECT * FROM run_events WHERE run_id=? ORDER BY id", (run_id,))]

    def credits_spent(self) -> int:
        with self.connect() as con:
            row = con.execute("SELECT value FROM settings WHERE key='credits_spent_total'").fetchone()
        return int(row["value"]) if row else 0

    def add_credits_spent(self, amount: int) -> None:
        with self.connect() as con:
            con.execute("INSERT INTO settings VALUES ('credits_spent_total', ?) ON CONFLICT(key) DO UPDATE "
                        "SET value=CAST(value AS INTEGER)+CAST(excluded.value AS INTEGER)", (str(amount),))

    def note_credit_cycle(self, start: str) -> bool:
        """Zero the spend count when Apollo has moved to a newer billing cycle. True if it was reset."""
        with self.connect() as con:
            row = con.execute("SELECT value FROM settings WHERE key='credit_cycle_start'").fetchone()
            if row and start <= row["value"]:
                return False
            con.execute("INSERT INTO settings VALUES ('credit_cycle_start', ?) ON CONFLICT(key) DO UPDATE "
                        "SET value=excluded.value", (start,))
            if row:  # the first sighting only records the cycle; what is already counted belongs to it
                con.execute("UPDATE settings SET value='0' WHERE key='credits_spent_total'")
        return bool(row)

    # leads
    def known_ids(self) -> set[str]:
        with self.connect() as con:
            return {r[0] for r in con.execute("SELECT apollo_id FROM leads")}

    def reserve(self, apollo_ids: list[str], segments: dict[str, str], run_id: int) -> None:
        """Record ids before paying for them, so a lost response is never paid for twice."""
        with self.connect() as con:
            con.executemany(
                "INSERT OR IGNORE INTO leads (apollo_id, status, segment, run_id, found_at) VALUES (?,?,?,?,?)",
                [(i, "enriching", segments[i], run_id, now()) for i in apollo_ids])

    def release(self, apollo_ids: list[str]) -> None:
        with self.connect() as con:
            con.executemany("DELETE FROM leads WHERE apollo_id=? AND status='enriching'",
                            [(i,) for i in apollo_ids])

    def save_lead(self, apollo_id: str, lead: dict) -> None:
        columns = ("status", "exclude_reason", "score", "breakdown", "name", "title", "company", "email",
                   "city", "state")
        with self.connect() as con:
            con.execute(f"UPDATE leads SET {', '.join(c + '=?' for c in columns)}, data=? WHERE apollo_id=?",
                        (*[lead.get(c, "") for c in columns], json.dumps(lead.get("data", {})), apollo_id))

    def email_taken(self, email: str, apollo_id: str) -> bool:
        with self.connect() as con:
            return bool(
                con.execute("SELECT 1 FROM leads WHERE lower(email)=? AND apollo_id<>?",
                            (email.lower(), apollo_id)).fetchone()
                or con.execute("SELECT 1 FROM suppression WHERE email=?", (email.lower(),)).fetchone())

    def person_taken(self, name: str, company: str, apollo_id: str) -> bool:
        """The same person can reappear under a new Apollo id and email."""
        if not name or not company:
            return False
        with self.connect() as con:
            return bool(con.execute(
                "SELECT 1 FROM leads WHERE lower(name)=? AND lower(company)=? AND apollo_id<>? "
                "AND status IN ('new', 'delivered', 'unconfirmed')",
                (name.lower(), company.lower(), apollo_id)).fetchone())

    def add_suppressed(self, emails: list[str]) -> int:
        with self.connect() as con:
            before = con.total_changes
            con.executemany("INSERT OR IGNORE INTO suppression VALUES (?)", [(e.lower(),) for e in emails])
            return con.total_changes - before

    def _where(self, status: str | list = "", state: str | list = "", segment: str | list = "", q: str = "",
               since: str = "", until: str = "", run_id: int | None = None) -> tuple[str, list]:
        where, args = ["status<>'enriching'"], []
        for column, value in (("status", status), ("state", state), ("segment", segment)):
            chosen = [value] if isinstance(value, str) else value
            chosen = [v for v in chosen if v]
            if chosen:  # any of the ticked values
                where.append(f"{column} IN ({','.join('?' * len(chosen))})")
                args += chosen
        if q:
            where.append("(name LIKE ? OR company LIKE ? OR email LIKE ?)")
            args += [f"%{q}%"] * 3
        for condition, value in (("found_at>=?", since), ("found_at<?", until)):
            if value:
                where.append(condition)
                args.append(value)
        if run_id is not None:
            where.append("run_id=?")
            args.append(run_id)
        return " AND ".join(where), args

    def leads(self, limit: int = 1000, offset: int = 0, **filters) -> list[dict]:
        """Best score first. A limit of -1 returns everything that matches."""
        where, args = self._where(**filters)
        sql = f"SELECT * FROM leads WHERE {where} ORDER BY score DESC, found_at DESC, apollo_id LIMIT ? OFFSET ?"
        with self.connect() as con:
            return [{**dict(r), "data": json.loads(r["data"])} for r in con.execute(sql, (*args, limit, offset))]

    def count_leads(self, **filters) -> int:
        where, args = self._where(**filters)
        with self.connect() as con:
            return con.execute(f"SELECT COUNT(*) FROM leads WHERE {where}", args).fetchone()[0]

    def qualification_counts(self) -> tuple[int, int]:
        """(people who qualified, people paid for), for estimating the credits a run needs."""
        with self.connect() as con:
            row = con.execute("SELECT COALESCE(SUM(status IN ('new', 'delivered', 'unconfirmed')), 0), COUNT(*) "
                              "FROM leads WHERE status<>'enriching'").fetchone()
        return row[0], row[1]

    def last_run_with_leads(self) -> int:
        with self.connect() as con:
            return con.execute("SELECT MAX(run_id) FROM leads WHERE status<>'enriching'").fetchone()[0] or 0

    def set_status(self, apollo_ids: list[str], status: str, reason: str = "") -> None:
        with self.connect() as con:
            con.executemany("UPDATE leads SET status=?, exclude_reason=? WHERE apollo_id=?",
                            [(status, reason, i) for i in apollo_ids])

    def suppressed(self) -> set[str]:
        with self.connect() as con:
            return {r[0] for r in con.execute("SELECT email FROM suppression")}

    def requeue_unconfirmed(self) -> int:
        with self.connect() as con:
            return con.execute("UPDATE leads SET status='new' WHERE status='unconfirmed'").rowcount

    def requeue_run(self, run_id: int) -> int:
        """Put the delivered leads a run found back in line for the next email. Costs no credits."""
        with self.connect() as con:
            return con.execute("UPDATE leads SET status='new', delivered_at='' WHERE run_id=? AND status='delivered'",
                               (run_id,)).rowcount

    def mark_delivered(self, apollo_ids: list[str]) -> None:
        with self.connect() as con:
            con.executemany("UPDATE leads SET status='delivered', delivered_at=? WHERE apollo_id=?",
                            [(now(), i) for i in apollo_ids])

    def set_outcome(self, apollo_id: str, outcome: str) -> None:
        with self.connect() as con:
            con.execute("UPDATE leads SET outcome=? WHERE apollo_id=?", (outcome, apollo_id))

    def counts(self) -> dict[str, int]:
        with self.connect() as con:
            return {r[0]: r[1] for r in con.execute("SELECT status, COUNT(*) FROM leads GROUP BY status")}

    def distinct(self, column: str) -> list[str]:
        if column not in ("state", "segment"):
            raise ValueError(column)
        with self.connect() as con:
            return [r[0] for r in con.execute(f"SELECT DISTINCT {column} FROM leads WHERE {column}<>'' ORDER BY 1")]
