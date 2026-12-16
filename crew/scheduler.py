"""Tiny scheduler: '30m', '2h', 'daily 08:00', 'weekdays 08:30', 'mon 09:00', 'mon,thu 17:00'. Local time."""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from datetime import datetime, timedelta

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def next_run(spec: str, now: datetime) -> datetime:
    s = spec.strip().lower()
    m = re.fullmatch(r"(\d+)\s*(m|min|mins|h|hr|hours?)", s)
    if m:
        n = int(m.group(1))
        delta = timedelta(minutes=n) if m.group(2).startswith("m") else timedelta(hours=n)
        if delta < timedelta(minutes=1):
            raise ValueError("minimum interval is 1 minute")
        return now + delta
    m = re.fullmatch(r"(daily|weekdays|weekends|[a-z,]+)\s+(\d{1,2}):(\d{2})", s)
    if not m:
        raise ValueError(f"can't parse schedule {spec!r} (try '30m', 'daily 08:00', 'weekdays 08:30', 'mon,thu 17:00')")
    which, hh, mm = m.group(1), int(m.group(2)), int(m.group(3))
    if hh > 23 or mm > 59:
        raise ValueError(f"bad time in {spec!r}")
    days = {"daily": set(range(7)), "weekdays": set(range(5)), "weekends": {5, 6}}.get(which)
    if days is None:
        try:
            days = {DAYS.index(d.strip()[:3]) for d in which.split(",")}
        except ValueError as e:
            raise ValueError(f"unknown day in {spec!r}") from e
    for add in range(8):
        cand = (now + timedelta(days=add)).replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand > now and cand.weekday() in days:
            return cand
    raise ValueError(f"no next run for {spec!r}")


class Scheduler:
    def __init__(self, run_job: Callable[[dict], None], clock: Callable[[], datetime] = datetime.now):
        self.jobs: list[dict] = []
        self.run_job, self.clock = run_job, clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def add(self, name: str, every: str, task: str, bot: str | None = None, deliver: str | None = None) -> dict:
        if any(j["name"] == name for j in self.jobs):
            raise ValueError(f"job {name!r} already exists")
        job = {"name": name, "every": every, "task": task, "bot": bot, "deliver": deliver, "next_run": next_run(every, self.clock()), "runs": 0}
        self.jobs.append(job)
        return job

    def tick(self) -> list[str]:
        """Run due jobs. Returns names run (useful for tests)."""
        now, ran = self.clock(), []
        for j in self.jobs:
            if j["next_run"] <= now:
                j["next_run"] = next_run(j["every"], now)
                j["runs"] += 1
                ran.append(j["name"])
                try:
                    self.run_job(j)
                except Exception as e:  # noqa: BLE001 - a failing job must not kill the scheduler
                    j["last_error"] = str(e)
        return ran

    def start(self, interval: float = 20) -> None:
        def loop():
            while not self._stop.wait(interval):
                self.tick()
        self._thread = threading.Thread(target=loop, daemon=True, name="crew-scheduler")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()


