"""One run: preflight, search, dedupe, pre-score, enrich, qualify, score, deliver.

Modes: "preview" searches only (no credits, no email); "full" does everything;
"deliver" emails leads that are still waiting (no credits).
"""
from __future__ import annotations

import json
import math
import re
import threading
from collections import Counter

import httpx

from . import export, report, scoring
from .forecast import MAX_PER_LEAD
from .apollo import ENRICH_BATCH, ApolloError
from .db import Database, now

MAX_PAGES = 20
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MODES = ("preview", "full", "deliver")

_lock = threading.Lock()


class RunBusy(Exception):
    pass


def is_running() -> bool:
    return _lock.locked()


def recipients(settings: dict) -> list[str]:
    return [r for r in re.split(r"[,;\s]+", settings.get("recipients", "")) if "@" in r]


def copies(settings: dict) -> dict[str, list[str]]:
    """The CC and BCC lists, as keyword arguments for the mailer."""
    return {kind: recipients({"recipients": settings.get(kind, "")}) for kind in ("cc", "bcc")}


def filters_for(segment: dict, locations: list[str] | None = None, max_employees: int = 0) -> dict:
    filters = {
        "person_locations": locations or ["United States"],
        "person_titles": segment["titles"],
        "include_similar_titles": False,
        "contact_email_status": ["verified"],
    }
    if segment["keywords"]:
        filters["q_organization_keyword_tags"] = segment["keywords"]
    limits = [n for n in (segment.get("max_size"), max_employees) if n]
    if limits:  # filtering here is free; rejecting after enrichment costs a credit
        filters["organization_num_employees_ranges"] = [f"1,{min(limits)}"]
    return filters


def quotas(segments: list[dict], limit: int) -> dict[str, int]:
    """Share the run across segments in proportion to their rating."""
    total = sum(s["rating"] for s in segments) or 1
    return {s["name"]: max(1, math.ceil(limit * s["rating"] / total)) for s in segments}


def select(pool: list[tuple[float, str, str]], quota: dict[str, int], limit: int,
           priority: set[str] = frozenset(), share: float = 0) -> list[tuple[str, str]]:
    """Pick the run's people, giving `share` of the whole run to the priority-state candidates."""
    target = min(limit, math.floor(limit * share + 0.5))
    local = [c for c in pool if c[1] in priority]
    first = spread(local, quota, target)
    used = Counter(segment for _, segment in first)
    left = {name: max(0, count - used[name]) for name, count in quota.items()}
    chosen = first + spread([c for c in pool if c[1] not in priority], left, limit - len(first))
    if len(chosen) < limit:  # not enough elsewhere: take more from the priority state
        have = {i for i, _ in chosen}
        chosen += spread([c for c in local if c[1] not in have], quota, limit - len(chosen))
    return chosen


def spread(pool: list[tuple[float, str, str]], quota: dict[str, int], limit: int) -> list[tuple[str, str]]:
    """Pick (id, segment) pairs: each segment up to its quota first, then the best of the rest."""
    pool = sorted(pool, key=lambda c: -c[0])
    taken: Counter = Counter()
    chosen, rest = [], []
    # Interleave segments so a small limit still covers several of them.
    rank: Counter = Counter()
    ordered = []
    for points, apollo_id, segment in pool:
        ordered.append((rank[segment], -points, apollo_id, segment))
        rank[segment] += 1
    for _, _, apollo_id, segment in sorted(ordered):
        if taken[segment] < quota.get(segment, 0):
            taken[segment] += 1
            chosen.append((apollo_id, segment))
        else:
            rest.append((apollo_id, segment))
    return (chosen + rest)[:limit]


class Pipeline:
    def __init__(self, db: Database, apollo_factory, mailer_factory, install_credit_cap: int,
                 operator_email: str = "", heartbeat_url: str = "", app_url: str = "") -> None:
        self.app_url = app_url
        self.heartbeat_url = heartbeat_url
        self.db = db
        self.apollo_factory = apollo_factory
        self.mailer_factory = mailer_factory
        self.install_credit_cap = install_credit_cap
        self.operator_email = operator_email

    # entry points
    def start(self, mode: str, trigger: str = "manual") -> int:
        """Run in a background thread; returns the run id immediately."""
        run_id = self._begin(mode, trigger)
        threading.Thread(target=self._guarded, args=(run_id, mode), daemon=True).start()
        return run_id

    def run(self, mode: str, trigger: str = "manual") -> int:
        run_id = self._begin(mode, trigger)
        self._guarded(run_id, mode)
        return run_id

    def _begin(self, mode: str, trigger: str) -> int:
        if mode not in MODES:
            raise ValueError(mode)
        if not _lock.acquire(blocking=False):
            raise RunBusy("a run is already in progress")
        try:
            return self.db.start_run(mode, trigger)
        except Exception:
            _lock.release()
            raise

    def _guarded(self, run_id: int, mode: str) -> None:
        stats: dict = {"credits_used": 0}
        try:
            self._execute(run_id, mode, stats)
            status = "warning" if stats.get("problems") else "success"
            self.db.finish_run(run_id, status, stats, "; ".join(stats.get("problems", [])))
            if status == "success" and mode == "full":
                self._heartbeat(run_id)
            self.db.log(run_id, "done", f"finished with status {status}")
            if status == "warning":
                self._alert(run_id, "; ".join(stats["problems"]))
        except Exception as exc:  # every failure must be recorded and reported
            error = f"{type(exc).__name__}: {exc}"
            self.db.log(run_id, "failed", error, "error")
            self.db.finish_run(run_id, "failed", stats, error)
            self._alert(run_id, error)
        finally:
            _lock.release()

    def _heartbeat(self, run_id: int) -> None:
        """Tell an outside monitor a run succeeded, so that silence gets noticed."""
        if not self.heartbeat_url:
            return
        try:
            httpx.get(self.heartbeat_url, timeout=15).raise_for_status()
        except Exception as exc:  # a bad URL must not turn a good run into a failed one
            self.db.log(run_id, "heartbeat", f"could not reach the monitor: {type(exc).__name__}", "warning")

    def recover(self) -> None:
        """Called at start-up: report runs that a restart cut short."""
        for run_id in self.db.interrupt_stale_runs():
            self.db.log(run_id, "failed", "the service restarted during this run", "error")
            self._alert(run_id, "The service restarted while this run was in progress.")

    def _alert(self, run_id: int, error: str) -> None:
        if not self.operator_email:
            return
        try:
            self.mailer_factory().send(
                [self.operator_email], f"Lead agent: run {run_id} needs attention",
                f"Run {run_id} reported a problem:\n\n{error}\n\nOpen the web app for the full log.")
            self.db.log(run_id, "alert", "operator alerted by email")
        except Exception as exc:
            self.db.log(run_id, "alert", f"could not send alert: {exc}", "error")

    # steps
    def _execute(self, run_id: int, mode: str, stats: dict) -> None:
        settings = self.db.settings()
        log = lambda step, message, level="info": self.db.log(run_id, step, message, level)
        if mode in ("full", "deliver"):
            if not recipients(settings):
                raise ValueError("no recipients configured")
            self.mailer_factory().check()  # fail before spending credits if mail cannot be sent
        if mode != "deliver":
            self._find(run_id, mode, settings, stats, log)
        if mode != "preview":
            self._deliver(settings, stats, log)
            if mode == "full" and not stats.get("delivered") and not stats.get("problems"):
                self.mailer_factory().send(
                    recipients(settings), "Lead agent: no new leads this run",
                    "The scheduled search ran and found no new qualified leads.", **copies(settings))
                log("deliver", "sent a 'nothing new' note")

    def _find(self, run_id, mode, settings, stats, log) -> None:
        segments = self.db.segments(enabled_only=True)
        if not segments:
            raise ValueError("no segments are enabled")
        apollo = self.apollo_factory()
        try:
            wanted = int(settings["leads_per_run"])
            budget = wanted  # people to look for: a preview looks for as many as the leads wanted
            if mode == "full":
                balance = apollo.credit_balance()
                stats["balance_before"] = balance
                try:
                    if self.db.note_credit_cycle(apollo.credit_cycle()[0]):
                        log("preflight", "new Apollo cycle: this app's credit count starts again from 0")
                except ApolloError as exc:  # keep the old count: never free up credits on a guess
                    log("preflight", f"could not read the Apollo cycle, keeping the credit count: {exc}", "warning")
                remaining = self.install_credit_cap - self.db.credits_spent()
                most = wanted * MAX_PER_LEAD
                if remaining < 2 * most:
                    log("preflight", f"only {remaining} credits left under this app's ceiling for this cycle", "warning")
                budget = max(0, min(most, balance - int(settings["min_balance"]), remaining))
                log("preflight", f"balance {balance}; looking for {wanted} leads, spending up to {budget} credits")
                if budget == 0:
                    stats["problems"] = ["credit limit reached: no new leads were enriched"]
                    log("preflight", stats["problems"][0], "warning")
                    return
            pool = self._search(apollo, segments, quotas(segments, budget), settings, stats, log)
            priority = stats.pop("_priority")
            share = max(0, min(100, int(settings["priority_share"]))) / 100
            first = min(wanted, budget)
            chosen = select(pool, quotas(segments, first), first, priority, share)
            stats["selected"] = len(chosen)
            log("select", f"{len(chosen)} of {len(pool)} new candidates selected")
            have = {i for i, _ in chosen}  # spares replace the ones who turn out not to qualify
            chosen += select([c for c in pool if c[1] not in have], quotas(segments, first), budget - len(chosen),
                             priority, share)
            if mode == "preview":
                stats["by_segment"] = dict(Counter(s for _, s in chosen))
                return
            self._enrich(run_id, apollo, chosen, wanted, segments, settings, stats, log)
        finally:
            apollo.close()

    def _search(self, apollo, segments, quota, settings, stats, log) -> list[tuple[float, str, str]]:
        known = self.db.known_ids()
        skip_institutions = settings["exclude_nonprofits"] == "1"
        pool: list[tuple[float, str, str]] = []
        seen: set[str] = set()
        failures = 0
        priority: set[str] = set()
        skipped: set[str] = set()
        state = settings["priority_state"].strip()
        share = max(0, min(100, int(settings["priority_share"]))) / 100 if state else 0
        for segment in segments:
            want, found, total = quota[segment["name"]], 0, 0
            passes = [([f"{state}, US"], math.ceil(want * share), True)] if share else []
            passes.append((["United States"], want, False))
            try:
                for locations, target, local in passes:
                    taken, page = 0, 1
                    while taken < target and page <= MAX_PAGES:
                        people, total = apollo.search_people(filters_for(segment, locations, int(settings["max_employees"])), page)
                        for person in people:
                            if local and taken >= target:  # the priority state gets its share, no more
                                break
                            pid = person.get("id")
                            company = (person.get("organization") or {}).get("name", "")
                            if skip_institutions and scoring.is_institution(company):
                                skipped.add(company)
                                continue
                            if pid and pid not in known and pid not in seen and person.get("has_email"):
                                seen.add(pid)
                                if local:
                                    priority.add(pid)
                                pool.append((scoring.prescore(person, segment["rating"]), pid, segment["name"]))
                                found += 1
                                taken += 1
                        if len(people) < 100:
                            break
                        page += 1
                log("search", f"{segment['name']}: {total} matches nationwide, {found} new")
            except ApolloError as exc:
                failures += 1
                log("search", f"{segment['name']}: {exc}", "warning")
        if failures == len(segments):
            raise ApolloError("every search failed")
        if failures:
            stats.setdefault("problems", []).append(f"{failures} segment searches failed")
        stats["candidates"] = len(pool)
        stats["_priority"] = priority
        if skipped:
            log("search", f"not paid for, schools/government/health systems: {', '.join(sorted(skipped)[:40])}"
                          f" ({len(skipped)} organisations)")
        return pool

    def _enrich(self, run_id, apollo, chosen, wanted, segments, settings, stats, log) -> None:
        ratings = {s["name"]: s["rating"] for s in segments}
        weights = json.loads(settings["weights"])
        outcomes: Counter = Counter()
        segment_of = dict(chosen)
        ids = [i for i, _ in chosen]
        errors_in_a_row = 0
        start = 0
        while start < len(ids) and outcomes["qualified"] < wanted:
            # never ask for more than are still needed, so no credit is spent past the target
            batch = ids[start:start + min(ENRICH_BATCH, wanted - outcomes["qualified"])]
            start += len(batch)
            self.db.reserve(batch, segment_of, run_id)
            self.db.add_credits_spent(len(batch))  # counted up front, so a crash cannot lose it
            try:
                matches, consumed = apollo.enrich(batch)
            except ApolloError as exc:
                errors_in_a_row += 1
                ids = ids[:max(start, wanted)]  # after a failure, do not spend on spares
                if exc.charged_unknown:  # assume the worst: keep the charge and never pay for these again
                    stats["credits_used"] += len(batch)
                else:
                    self.db.release(batch)
                    self.db.add_credits_spent(-len(batch))
                log("enrich", str(exc), "error")
                stats.setdefault("problems", []).append("an enrichment batch failed")
                if errors_in_a_row >= 2:
                    break
                continue
            errors_in_a_row = 0
            self.db.add_credits_spent(consumed - len(batch))
            stats["credits_used"] += consumed
            unanswered = set(batch)
            for person in matches:
                pid = person.get("id")
                if pid not in unanswered:
                    continue
                unanswered.discard(pid)
                try:
                    lead = self._qualify(person, pid, ratings[segment_of[pid]], weights, settings)
                except Exception as exc:  # keep what was paid for, and carry on
                    lead = {"status": "excluded", "exclude_reason": "record could not be read",
                            "data": {"raw": person}}
                    log("qualify", f"record {pid}: {type(exc).__name__}: {exc}", "warning")
                self.db.save_lead(pid, lead)
                outcomes["qualified" if lead["status"] == "new" else lead["exclude_reason"]] += 1
            if unanswered:
                self.db.set_status(sorted(unanswered), "excluded", "no match returned")
                outcomes["no match returned"] += len(unanswered)
            log("enrich", f"batch of {len(batch)}: {len(matches)} matched, {consumed} credits")
        stats["qualified"] = outcomes.pop("qualified", 0)
        if stats["qualified"] < wanted:
            log("qualify", f"found {stats['qualified']} of the {wanted} leads wanted", "warning")
        stats["excluded"] = dict(outcomes)
        log("qualify", f"{stats['qualified']} qualified; excluded: {dict(outcomes) or 'none'}")

    def _qualify(self, person, pid, rating, weights, settings) -> dict:
        lead = scoring.to_lead(person)
        reason = scoring.disqualify_reason(
            lead, exclude_nonprofits=settings["exclude_nonprofits"] == "1",
            allow_catchall=settings["allow_catchall"] == "1", max_employees=int(settings["max_employees"]))
        if not reason and (self.db.email_taken(lead["email"], pid)
                           or self.db.person_taken(lead["name"], lead["company"], pid)):
            reason = "duplicate or suppressed"
        lead["score"], lead["breakdown"] = scoring.score(lead, rating, weights, settings["priority_state"])
        lead["status"] = "excluded" if reason else "new"
        lead["exclude_reason"] = reason
        return lead

    def _deliver(self, settings, stats, log) -> None:
        leads = self.db.leads(status="new", limit=5000)
        suppressed = self.db.suppressed()
        blocked = [l["apollo_id"] for l in leads if l["email"].lower() in suppressed]
        if blocked:  # the list may have been uploaded after these were found
            self.db.set_status(blocked, "excluded", "on the do-not-send list")
            log("deliver", f"held back {len(blocked)} leads on the do-not-send list")
            leads = [l for l in leads if l["apollo_id"] not in set(blocked)]
        if not leads:
            stats["delivered"] = 0
            log("deliver", "no new leads to send")
            return
        stamp = now()[:10]
        body, rich = report.render(leads, settings["priority_state"], self.app_url)
        mailer = self.mailer_factory()
        attachments = [(f"leads-{stamp}.xlsx", export.to_xlsx(leads), XLSX),
                       (f"leads-{stamp}.csv", export.to_csv(leads), "text/csv")]
        ids = [l["apollo_id"] for l in leads]
        self.db.set_status(ids, "unconfirmed")  # if we die mid-send, do not send these again unasked
        try:
            message_id = mailer.send(recipients(settings), f"New leads {stamp}: {len(leads)} scored prospects",
                                     body, attachments, html=rich, **copies(settings))
        except Exception as exc:
            if not getattr(exc, "maybe_sent", False):
                self.db.set_status(ids, "new")
            else:
                log("deliver", "the email may or may not have gone out; check the inbox, then requeue if not",
                    "error")
            raise
        self.db.mark_delivered([l["apollo_id"] for l in leads])
        stats["delivered"] = len(leads)
        log("deliver", f"sent {len(leads)} leads to {len(recipients(settings) + sum(copies(settings).values(), []))} recipient(s); id {message_id}")
