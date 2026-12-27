"""Job scheduler and market-hours logic.

India and the US have fixed sessions; CRYPTO trades 24/7, so its data job runs
around the clock. The scheduler is a simple tick loop: each job declares an
interval and the loop runs it when it is due, in its own thread, recording run
metadata under state key "agent:<name>".
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

from .holidays import is_trading_day
from .models import Market

_SESSIONS = {
    # (open, close, tz) in the market's own timezone
    Market.IN: ("09:15", "15:30", "Asia/Kolkata"),
    Market.US: ("09:30", "16:00", "America/New_York"),
    Market.UK: ("08:00", "16:30", "Europe/London"),
}


def _in_session(market: Market, now_utc: datetime) -> bool:
    if market == Market.CRYPTO:
        return True  # crypto markets never close
    open_t, close_t, tz_name = _SESSIONS[market]
    if ZoneInfo is None:  # pragma: no cover
        return False
    local = now_utc.astimezone(ZoneInfo(tz_name))
    if not is_trading_day(market, local.date()):  # weekend or market holiday
        return False
    hm = local.hour * 60 + local.minute
    oh, om = map(int, open_t.split(":"))
    ch, cm = map(int, close_t.split(":"))
    return oh * 60 + om <= hm <= ch * 60 + cm


def is_open(market: Market, now: datetime | None = None) -> bool:
    return _in_session(market, now or datetime.now(timezone.utc))


def next_open(market: Market, now: datetime | None = None) -> datetime | None:
    """The next UTC datetime the market opens. Crypto is always open (None).

    For stock markets this is the start of the next trading session, skipping
    weekends and holidays.
    """
    now = now or datetime.now(timezone.utc)
    if market == Market.CRYPTO:
        return None
    open_t, _close_t, tz_name = _SESSIONS[market]
    if ZoneInfo is None:  # pragma: no cover
        return None
    tz = ZoneInfo(tz_name)
    local = now.astimezone(tz)
    oh, om = map(int, open_t.split(":"))
    open_local = local.replace(hour=oh, minute=om, second=0, microsecond=0)

    # Today's session start, if it is still in the future and today is a trading day.
    if is_trading_day(market, local.date()) and open_local > local:
        return open_local.astimezone(timezone.utc)

    # Otherwise scan forward day by day for the next trading day.
    from datetime import timedelta
    d = local.date() + timedelta(days=1)
    for _ in range(8):  # within ~a week and a bit
        if is_trading_day(market, d):
            cand = datetime(d.year, d.month, d.day, oh, om, tzinfo=tz)
            return cand.astimezone(timezone.utc)
        d += timedelta(days=1)
    return None


@dataclass
class Job:
    name: str
    fn: callable
    interval_s: float
    run_at_open: bool = False       # run once as soon as the market opens
    run_every_seconds: float | None = None  # overrides interval_s when set
    record: callable = None         # called with run metadata after each run
    last_run: float = 0.0

    @property
    def period(self) -> float:
        return self.run_every_seconds if self.run_every_seconds is not None else self.interval_s


@dataclass
class Scheduler:
    jobs: list[Job] = field(default_factory=list)
    _stop: threading.Event = field(default_factory=threading.Event)
    _thread: threading.Thread | None = None

    def add(self, job: Job) -> None:
        self.jobs.append(job)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="friday-scheduler")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)

    def _due(self, job: Job, now: float) -> bool:
        if job.run_at_open and job.last_run == 0.0:
            return True
        return (now - job.last_run) >= job.period

    def tick(self) -> None:
        now = time.time()
        for job in self.jobs:
            if not self._due(job, now):
                continue
            job.last_run = now
            threading.Thread(target=self._run_job, args=(job,), daemon=True).start()

    def _run_job(self, job: Job) -> None:
        start = time.time()
        meta = {"running": True, "ok": True, "last_run": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "detail": "", "seconds": 0.0, "runs": 0, "errors": 0, "last_error": ""}
        try:
            detail = job.fn()
            if detail is not None:
                meta["detail"] = str(detail)
            meta["ok"] = True
        except Exception as e:  # a crashed agent raises a critical alert, not a crash
            meta["ok"] = False
            meta["errors"] += 1
            meta["last_error"] = f"{type(e).__name__}: {str(e)[:200]}"
        finally:
            meta["seconds"] = time.time() - start
            meta["running"] = False
            meta["runs"] += 1
            if job.record is not None:
                try:
                    job.record(meta)
                except Exception as e:
                    # Never swallow silently: a job that cannot record is a problem
                    # worth seeing in the console.
                    import sys as _sys

                    print(f"[scheduler] job {job.name} could not record run metadata: "
                          f"{type(e).__name__}: {e}", file=_sys.stderr)

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.tick()
            self._stop.wait(20)
