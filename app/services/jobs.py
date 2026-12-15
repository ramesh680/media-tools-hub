from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import RLock, Semaphore
from typing import Callable
import ctypes
import gc
import traceback

from app.models import Job
from app.services.cache import TTLCache
from app.services.history import HistoryRepository


ProgressCallback = Callable[[int, str], None]
TrackerCallable = Callable[[ProgressCallback], dict]

# Heavy trackers (e.g. the Indian Release Tracker: thousands of titles, 8-14 threads) run one at a time,
# so two of them can't stack up on the 512 MB free Render instance. Others queue until it's done.
_HEAVY_SLOT = Semaphore(1)

try:
    _LIBC = ctypes.CDLL("libc.so.6")
except OSError:                       # not glibc (macOS / Windows dev machines)
    _LIBC = None


def release_memory() -> None:
    """Free what a finished run left behind and hand glibc's free pages back to the OS."""
    gc.collect()
    if _LIBC is not None:
        try:
            _LIBC.malloc_trim(0)
        except Exception:
            pass


class JobManager:
    def __init__(self, ttl_seconds: int, history: HistoryRepository, max_workers: int = 3) -> None:
        self.jobs: TTLCache[Job] = TTLCache(ttl_seconds)
        self.history = history
        self.executor = ThreadPoolExecutor(max_workers=max_workers)
        self._lock = RLock()

    def start(self, tracker_type: str, tracker: TrackerCallable, heavy: bool = False) -> Job:
        job = Job(tracker_type=tracker_type)
        self.jobs.set(job.job_id, job)
        self.executor.submit(self._run_job, job.job_id, tracker, heavy)
        return job

    def get(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)

    def _run_job(self, job_id: str, tracker: TrackerCallable, heavy: bool = False) -> None:
        if heavy and not _HEAVY_SLOT.acquire(blocking=False):
            self._update(job_id, status="pending", progress_percent=1,
                         message="Waiting for another tracker run to finish")
            _HEAVY_SLOT.acquire()
        try:
            self._execute(job_id, tracker)
        finally:
            if heavy:
                _HEAVY_SLOT.release()
            release_memory()

    def _execute(self, job_id: str, tracker: TrackerCallable) -> None:
        self._update(job_id, status="running", progress_percent=1, message="Starting tracker run")

        def progress(percent: int, message: str) -> None:
            self._update(job_id, progress_percent=percent, message=message)

        try:
            snapshot = tracker(progress)
            run_id = self.history.add_run(snapshot)
            del snapshot                  # the full result now lives in SQLite; don't keep a copy in RAM
            self._update(
                job_id,
                status="completed",
                progress_percent=100,
                message="Tracker run complete",
                run_id=run_id,
            )
        except Exception as exc:
            traceback.print_exc()
            self._update(
                job_id,
                status="failed",
                progress_percent=100,
                message="Tracker run failed",
                error_message=str(exc) or exc.__class__.__name__,
            )

    def _update(self, job_id: str, **changes) -> None:
        with self._lock:
            job = self.jobs.get(job_id)
            if job is None:
                return
            for key, value in changes.items():
                setattr(job, key, value)
            job.updated_at = datetime.now(timezone.utc)
            self.jobs.set(job_id, job)
