"""Synchronous, lease-aware stage execution; no database or HTTP imports."""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

log = logging.getLogger(__name__)


class JobStore(Protocol):
    def claim_next(self, *, lease_until: datetime) -> dict[str, Any] | None: ...
    def heartbeat(self, *, job_id: str, attempt: int, lease_until: datetime,
                  stage: str | None = None, progress: dict | None = None) -> dict | None: ...
    def finish(self, *, job_id: str, attempt: int, status: str,
               retry_at: datetime | None = None, error_code: str | None = None) -> dict | None: ...


class LeaseLost(RuntimeError):
    """Execution must stop after cancellation, lease expiry or owner revocation."""


_SAFE_FAILURE_CODES = frozenset({
    "INVALID_URL",
    "UNSAFE_URL",
    "URL_UNREACHABLE",
    "URL_TIMEOUT",
    "URL_TOO_LARGE",
    "URL_TOO_LONG",
    "URL_AUTH_REQUIRED",
    "URL_UNSUPPORTED",
    "URL_UNAVAILABLE",
    "URL_FETCH_FAILED",
    "INVALID_MEDIA",
})


class RetryableJobError(RuntimeError):
    """A handler explicitly declares a transient failure safe to retry."""


class JobContext:
    """Durable checkpoints and cooperative cancellation for one claimed attempt.

    Handlers must use idempotent artifact writes keyed by job ID + stage. A
    crash between artifact persistence and checkpoint is an at-least-once run.
    Checkpoints do not make external calls or artifact writes exactly-once.
    """

    def __init__(self, store: JobStore, job: dict, authorize: Callable[[dict], bool],
                 lease_seconds: float) -> None:
        self.store, self.job = store, job
        self._authorize, self._lease_seconds = authorize, lease_seconds
        self._lock = threading.RLock()
        self._lost = threading.Event()
        self.progress = dict(job.get("progress") or {})

    def check_cancelled(self) -> None:
        if self._lost.is_set():
            raise LeaseLost("job lease is no longer valid")

    def pulse(self, *, stage: str | None = None, completed: str | None = None) -> None:
        with self._lock:
            self.check_cancelled()
            try:
                if not self._authorize(self.job):
                    raise LeaseLost("job owner is no longer active")
                progress = dict(self.progress)
                if completed:
                    progress["completed_stages"] = list(dict.fromkeys(
                        [*progress.get("completed_stages", []), completed]))
                row = self.store.heartbeat(
                    job_id=self.job["id"], attempt=self.job["attempts"],
                    lease_until=datetime.now(timezone.utc) + timedelta(seconds=self._lease_seconds),
                    stage=stage, progress=progress,
                )
                if row is None:
                    raise LeaseLost("job was cancelled or reclaimed")
                self.progress = progress
            except Exception:
                self._lost.set()
                raise


Stage = tuple[str, Callable[[JobContext], None]]


class JobWorker:
    """One job at a time; independent processes may safely share the same store."""

    def __init__(self, store: JobStore, *, authorize: Callable[[dict], bool],
                 pipelines: Mapping[str, Sequence[Stage]], lease_seconds: float = 60,
                 heartbeat_seconds: float = 15, retry_seconds: float = 5) -> None:
        if not 0 < heartbeat_seconds < lease_seconds or retry_seconds <= 0:
            raise ValueError("require 0 < heartbeat < lease and retry > 0")
        for stages in pipelines.values():
            names = [name for name, _ in stages]
            if not names or len(names) != len(set(names)):
                raise ValueError("pipeline stages must be nonempty and uniquely named")
        self.store, self.authorize, self.pipelines = store, authorize, pipelines
        self.lease_seconds, self.heartbeat_seconds = lease_seconds, heartbeat_seconds
        self.retry_seconds = retry_seconds

    def run_once(self) -> bool:
        job = self.store.claim_next(
            lease_until=datetime.now(timezone.utc) + timedelta(seconds=self.lease_seconds))
        if job is None:
            return False
        ctx = JobContext(self.store, job, self.authorize, self.lease_seconds)
        stop = threading.Event()

        def renew() -> None:
            while not stop.wait(self.heartbeat_seconds):
                try:
                    ctx.pulse()
                except Exception:
                    # No provider errors, user filenames, secrets or payloads in logs.
                    log.warning("worker lease lost job=%s attempt=%s", job["id"], job["attempts"])
                    return

        thread = threading.Thread(target=renew, name="vidnote-job-heartbeat", daemon=True)
        status, code = "failed", "JOB_FAILED"
        try:
            if not self.authorize(job):
                code = "OWNER_UNAVAILABLE"
            elif job["source_type"] not in self.pipelines:
                code = "UNSUPPORTED_SOURCE"
            else:
                thread.start()
                for name, handler in self.pipelines[job["source_type"]]:
                    ctx.pulse(stage=name)
                    if name in ctx.progress.get("completed_stages", []):
                        continue
                    handler(ctx)
                    ctx.pulse(completed=name)
                status, code = "succeeded", None
        except LeaseLost:
            return True
        except RetryableJobError:
            status, code = "retrying", "TRANSIENT_FAILURE"
        except Exception as exc:
            candidate = getattr(exc, "code", None)
            if isinstance(candidate, str) and candidate in _SAFE_FAILURE_CODES:
                code = candidate
            log.warning("worker job failed job=%s attempt=%s code=%s", job["id"], job["attempts"], code)
        finally:
            stop.set()
            if thread.ident is not None:
                thread.join()
        try:
            ctx.check_cancelled()
        except LeaseLost:
            return True
        if status == "succeeded" and not self.authorize(job):
            status, code = "failed", "OWNER_UNAVAILABLE"
        self.store.finish(
            job_id=job["id"], attempt=job["attempts"], status=status,
            error_code=code,
            retry_at=(datetime.now(timezone.utc) + timedelta(
                seconds=self.retry_seconds * 2 ** min(job["attempts"] - 1, 8))
                if status == "retrying" else None),
        )
        return True

    def run(self, stop: threading.Event, *, poll_seconds: float = 1) -> None:
        if poll_seconds <= 0:
            raise ValueError("poll_seconds must be positive")
        while not stop.is_set():
            try:
                self.run_once()
            except Exception:
                # Reconnect on the next poll; leave claimed work to lease recovery.
                log.warning("worker database poll failed")
            stop.wait(poll_seconds)
