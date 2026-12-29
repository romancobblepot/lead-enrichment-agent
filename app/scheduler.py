"""Start a full run when it is due. State lives in the database, so restarts do not lose the schedule."""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone

from .db import Database
from .pipeline import Pipeline, RunBusy

log = logging.getLogger(__name__)


def tick(db: Database, pipeline: Pipeline, current: datetime | None = None) -> bool:
    """Start the scheduled run if due. Returns True when one was started."""
    settings = db.settings()
    if settings["schedule_enabled"] != "1":
        return False
    current = current or datetime.now(timezone.utc)
    due = settings["next_run_at"]
    if due and current < datetime.fromisoformat(due):
        return False
    interval = timedelta(days=max(1, int(settings["interval_days"])))
    try:
        pipeline.start("full", trigger="schedule")
    except RunBusy:
        return False
    # Keep the weekday and time stable instead of drifting with each run.
    following = datetime.fromisoformat(due) if due else current
    while following <= current:
        following += interval
    db.set_setting("next_run_at", following.isoformat(timespec="seconds"))
    return True


class Scheduler(threading.Thread):
    def __init__(self, db: Database, pipeline: Pipeline, seconds: float = 60) -> None:
        super().__init__(daemon=True, name="scheduler")
        self.db, self.pipeline, self.seconds = db, pipeline, seconds
        self.stopping = threading.Event()

    def run(self) -> None:
        while not self.stopping.wait(self.seconds):
            try:
                tick(self.db, self.pipeline)
            except Exception:
                log.exception("scheduler tick failed")

    def stop(self) -> None:
        self.stopping.set()
