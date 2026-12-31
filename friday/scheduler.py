"""Job scheduler and market-hours logic.

India and the US have fixed sessions; CRYPTO trades 24/7, so its data job runs
around the clock. The scheduler is a simple tick loop: each job declares an
interval and the loop runs it when it is due, in its own thread, recording run
metadata under state key "agent:<name>". A job never overlaps itself: if the
previous run is still going when the next tick is due, that tick is skipped,
counted on the job (job.skipped) and logged to stderr.
"""

from __future__ import annotations

import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime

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
    return _in_session(market, now or datetime.now(UTC))


def next_open(market: Market, now: datetime | None = None) -> datetime | None:
    """The next UTC datetime the market opens. Crypto is always open (None).

    For stock markets this is the start of the next trading session, skipping
    weekends and holidays.
    """
    now = now or datetime.now(UTC)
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
        return open_local.astimezone(UTC)

    # Otherwise scan forward day by day for the next trading day.
    from datetime import timedelta
    d = local.date() + timedelta(days=1)
    for _ in range(8):  # within ~a week and a bit
        if is_trading_day(market, d):
            cand = datetime(d.year, d.month, d.day, oh, om, tzinfo=tz)
            return cand.astimezone(UTC)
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
    runs: int = 0                   # cumulative runs in this process
    errors: int = 0                 # cumulative failures in this process
    skipped: int = 0                # ticks skipped (previous run still going)
    running: bool = False           # a run is in flight (overlap guard)
    last_error: str = ""

    @property
    def period(self) -> float:
        return self.run_every_seconds if self.run_every_seconds is not None else self.interval_s


@dataclass
class Scheduler:
    jobs: list[Job] = field(default_factory=list)
    _stop: threading.Event = field(default_factory=threading.Event)
    _thread: threading.Thread | None = None
    # Guards job.runs/errors/skipped/running updates across the tick thread
    # and the per-run worker threads.
    _count_lock: threading.Lock = field(default_factory=threading.Lock)
    on_skip: callable = None        # optional (name, skipped) hook per overlap-skip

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
            # Overlap guard: never run a job concurrently with itself. If the
            # previous run is still in flight (it outlived its period), this
            # tick is skipped: counted on the job, logged to stderr, and
            # recorded as a skipped=1 delta for the persistent recorder.
            # last_run still advances, so the next attempt falls due one
            # period from now instead of re-skipping on every scheduler wake.
            with self._count_lock:
                job.last_run = now
                if job.running:
                    job.skipped += 1
                    skipped = job.skipped
                else:
                    skipped = 0
                    job.running = True
            if skipped:
                print(f"[scheduler] job {job.name} skipped (#{skipped}): "
                      "previous run still running", file=sys.stderr)
                self._record(job, {"running": True, "ok": True,
                                   "last_run": datetime.now(UTC).isoformat(timespec="seconds"),
                                   "detail": "skipped: previous run still running",
                                   "seconds": 0.0, "runs": 0, "errors": 0, "skipped": 1,
                                   "last_error": job.last_error})
                if self.on_skip is not None:
                    try:
                        self.on_skip(job.name, skipped)
                    except Exception as e:  # noqa: BLE001 -- alerting must never break the skip path
                        print(f"[scheduler] job {job.name} skip-alert hook failed: "
                              f"{type(e).__name__}: {e}", file=sys.stderr)
                continue
            try:
                threading.Thread(target=self._run_job, args=(job,), daemon=True).start()
            except RuntimeError as e:  # thread could not start: clear the guard flag
                with self._count_lock:
                    job.running = False
                    job.errors += 1
                    job.last_error = f"RuntimeError: {str(e)[:200]}"
                print(f"[scheduler] job {job.name} could not start: "
                      f"RuntimeError: {e}", file=sys.stderr)

    def _record(self, job: Job, meta: dict) -> None:
        if job.record is None:
            return
        try:
            job.record(meta)
        except Exception as e:  # noqa: BLE001
            # Never swallow silently: a job that cannot record is a problem
            # worth seeing in the console.
            print(f"[scheduler] job {job.name} could not record run metadata: "
                  f"{type(e).__name__}: {e}", file=sys.stderr)

    def _run_job(self, job: Job) -> None:
        # The meta handed to job.record() carries per-invocation DELTAS:
        # runs=0/errors=0/skipped=0 while running, runs=1 on completion,
        # errors=1 only when this run failed, skipped=1 only for a tick the
        # overlap guard skipped (see tick()). Persistent cumulative counters
        # are the recorder's job (see friday/core.py _recorder, which adds the
        # deltas onto the previously stored counts); job.runs/job.errors/
        # job.skipped keep the in-process totals for anything inspecting the
        # scheduler directly.
        start = time.time()
        with self._count_lock:
            job.running = True  # tick() already set this; covers direct calls too
        meta = {"running": True, "ok": True, "last_run": datetime.now(UTC).isoformat(timespec="seconds"),
                "detail": "", "seconds": 0.0, "runs": 0, "errors": 0, "skipped": 0,
                "last_error": job.last_error}
        self._record(job, meta)  # publish running=True before the work starts
        failed = False
        try:
            detail = job.fn()
            if detail is not None:
                meta["detail"] = str(detail)
            meta["ok"] = True
        except Exception as e:  # noqa: BLE001 # a crashed agent raises a critical alert, not a crash
            failed = True
            meta["ok"] = False
            meta["last_error"] = f"{type(e).__name__}: {str(e)[:200]}"
        finally:
            meta["seconds"] = time.time() - start
            meta["running"] = False
            meta["runs"] = 1
            meta["errors"] = 1 if failed else 0
            with self._count_lock:
                job.running = False
                job.runs += 1
                if failed:
                    job.errors += 1
                    job.last_error = meta["last_error"]
            self._record(job, meta)

    def _wait_seconds(self, now: float | None = None) -> float:
        """Seconds until the next job is due, clamped to [0.05, 20].

        Sleeping a fixed 20s would throttle any job configured faster than
        20s (a 10s job would really run every ~20s) and delay odd intervals.
        """
        now = time.time() if now is None else now
        waits = []
        for job in self.jobs:
            if job.run_at_open and job.last_run == 0.0:
                return 0.05
            waits.append(job.last_run + job.period - now)
        if not waits:
            return 20.0
        return min(20.0, max(0.05, min(waits)))

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.tick()
            self._stop.wait(self._wait_seconds())
