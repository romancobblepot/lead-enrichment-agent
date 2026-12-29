"""How long the credits last with the saved schedule and limits.

One credit pays for one person, and not everyone paid for qualifies, so the credits a run needs are
estimated from how many qualified before.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta


MAX_PER_LEAD = 2  # a run never spends more than this many credits per lead asked for
PRIOR_GOOD, PRIOR_TOTAL = 18, 30  # the testing run, so the first estimate is not a guess from nothing


def credits_for(leads: int, good: int = 0, total: int = 0) -> int:
    """Credits a run should need to find `leads`, given that `good` of `total` people paid for qualified."""
    rate = (good + PRIOR_GOOD) / (total + PRIOR_TOTAL)
    return math.ceil(leads / max(rate, 1 / MAX_PER_LEAD))


def _day(moment: datetime) -> str:
    return f"{moment.day} {moment:%b %Y}"


def _count(number: int, word: str) -> str:
    return f"{number:,} {word}{'' if number == 1 else 's'}"


def forecast(settings: dict[str, str], spent: int, cap: int, balance: int | None, cycle_end: str | None,
             current: datetime, good: int = 0, total: int = 0) -> dict:
    """Returns {"ok": whether the credits last until renewal, "lines": sentences to show}."""
    leads = int(settings["leads_per_run"])
    per_run, most = credits_for(leads, good, total), leads * MAX_PER_LEAD
    interval = timedelta(days=max(1, int(settings["interval_days"])))
    available = cap - spent
    if balance is not None:
        available = min(available, balance - int(settings["min_balance"]))
    available = max(0, available)
    due = datetime.fromisoformat(settings["next_run_at"]) if settings["next_run_at"] else current
    first = max(due, current)
    renewal = datetime.fromisoformat(cycle_end) if cycle_end else None
    lines = [] if settings["schedule_enabled"] == "1" else ["The schedule is off. If you switch it on:"]

    def result(ok: bool, *more: str) -> dict:
        return {"ok": ok, "lines": lines + list(more)}

    if not available:
        return result(False, "No credits are available, so runs will find no new leads. Check the app's ceiling, "
                             "your Apollo balance and the amount kept in reserve.")
    lines.append(f"Each run should use about {_count(per_run, 'credit')} to find {_count(leads, 'lead')} "
                 f"(never more than {most:,}), every {'day' if interval.days == 1 else _count(interval.days, 'day')}. "
                 f"{available:,} credits are available.")
    full, part = divmod(available, per_run)
    runs = full + bool(part)
    last = first + (runs - 1) * interval
    last_run = f"the run on {_day(last)} is the last one with credits ({_count(runs, 'run')} in all"
    last_run += f", the last with only {_count(part, 'credit')})." if part else ")."
    if renewal is None or renewal <= current:
        return result(False, f"At this rate {last_run}",
                      "Apollo's renewal date or balance could not be read, so this may not be enough for the cycle."
                      if balance is None else "Apollo's renewal date could not be read.")
    needed = max(0, math.ceil((renewal - first) / interval))
    if not needed:
        return result(True, f"No run is due before the credits renew on {_day(renewal)}.")
    if needed * per_run <= available:
        risk = [f"If fewer people qualify than expected, runs can use up to {most:,} each and the credits "
                "could run out before then."] if needed * most > available else []
        return result(True, f"This setting is good enough to last until the credits renew on {_day(renewal)}: "
                            f"{_count(needed, 'run')} before then, using about {needed * per_run:,} credits.",
                      f"About {available - needed * per_run:,} of the available credits would be left unused.", *risk)
    return result(False, f"Not enough to last until renewal on {_day(renewal)}: {last_run}",
                  f"{_count(needed, 'run')} are due before renewal.")
