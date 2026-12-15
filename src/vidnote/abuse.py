"""Hosted abuse and cost controls.

Three levers are covered here, all enforced server-side and all safe to leave at
their defaults for self-hosted deployments:

* a runtime submissions switch (``service_flags.submissions_paused``) that stops
  new uploads/registrations and makes workers stop claiming queued jobs;
* a per-user active-job slot limit (default 1, configured with
  ``VIDNOTE_MAX_ACTIVE_JOBS``); admission runs inside the owner row lock so the
  count check cannot race;
* daily/monthly hard caps on job count and analysed media minutes.

Rejections carry stable codes and a ``details`` payload (limits, usage and reset
time) so the UI can explain the over-limit state without guessing.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection, Engine

from vidnote.adapters.db.core import analysis_jobs, job_admissions, service_flags, usage_ledger
from vidnote.adapters.db.errors import utcnow
from vidnote.quota import MEDIA_KIND, RESERVED, SETTLED, month_start, next_month_start

PAUSE_FLAG = "submissions_paused"
ACTIVE_STATUSES = ("queued", "running", "retrying")
DEFAULT_PAUSE_MESSAGE = "站点已暂停接收新任务，请稍后再试"


def day_start(now: datetime) -> datetime:
    return datetime(now.year, now.month, now.day, tzinfo=timezone.utc)


def next_day_start(now: datetime) -> datetime:
    return day_start(now) + timedelta(days=1)


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def paused_from_environment() -> bool:
    """Emergency override: an environment switch pauses every replica at once."""
    return _truthy(os.environ.get("VIDNOTE_SUBMISSIONS_PAUSED"))


def ensure_policy_coherence(
    *, monthly_minutes: int | None, reserve_minutes: int, max_active_jobs: int
) -> None:
    """Fail fast on a quota/slot combination that can never admit a second job.

    The monthly allowance is consumed by the *sum* of reservations, so N slots
    need N reservations to fit in the month. Defaults (120/120/1) are coherent.
    """
    if not monthly_minutes:
        return
    effective_reserve = min(reserve_minutes, monthly_minutes)
    if effective_reserve * max_active_jobs > monthly_minutes:
        raise ValueError(
            "VIDNOTE_MAX_ACTIVE_JOBS × VIDNOTE_QUOTA_RESERVE_MINUTES 超过 "
            "VIDNOTE_QUOTA_MONTHLY_MINUTES：第二个并发任务会永远被月配额拒绝，"
            "请调小单次预留或提高月额度"
        )


@dataclass(frozen=True)
class AbusePolicy:
    """Server-owned abuse policy. ``0`` means "no cap" for the optional limits."""

    max_active_jobs: int = 1
    daily_media_minutes: int = 0
    daily_job_limit: int = 0
    monthly_job_limit: int = 0
    submissions_paused: bool = False
    pause_message: str = DEFAULT_PAUSE_MESSAGE

    def __post_init__(self) -> None:
        if self.max_active_jobs < 1:
            raise ValueError("max_active_jobs must be positive")
        for name in ("daily_media_minutes", "daily_job_limit", "monthly_job_limit"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be non-negative")


class AdmissionRejected(Exception):
    """Base class for a refused admission with a stable code and details."""

    status = 429
    code = "ADMISSION_REJECTED"
    default_message = "请求暂不可用"

    def __init__(self, message: str | None = None, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message or self.default_message)
        self.details = dict(details or {})


class SubmissionsPaused(AdmissionRejected):
    status = 503
    code = "SERVICE_PAUSED"
    default_message = DEFAULT_PAUSE_MESSAGE


class ActiveJobLimitExceeded(AdmissionRejected):
    status = 429
    code = "ACTIVE_JOB_LIMIT_EXCEEDED"
    default_message = "已有进行中的任务，请等待或取消"


class DailyJobLimitExceeded(AdmissionRejected):
    status = 429
    code = "DAILY_JOB_LIMIT_EXCEEDED"
    default_message = "今日任务数已达上限"


class MonthlyJobLimitExceeded(AdmissionRejected):
    status = 429
    code = "MONTHLY_JOB_LIMIT_EXCEEDED"
    default_message = "本月任务数已达上限"


class DailyMediaLimitExceeded(AdmissionRejected):
    status = 429
    code = "DAILY_MEDIA_LIMIT_EXCEEDED"
    default_message = "今日媒体分析额度已用尽"


def abuse_from_environment(engine: Engine) -> "AbuseGuard":
    """Build the guard from ``VIDNOTE_*`` values; invalid numbers fail fast at startup."""
    return AbuseGuard(
        engine,
        AbusePolicy(
            max_active_jobs=_int_env("VIDNOTE_MAX_ACTIVE_JOBS", 1),
            daily_media_minutes=_int_env("VIDNOTE_DAILY_MEDIA_MINUTES", 0),
            daily_job_limit=_int_env("VIDNOTE_DAILY_JOB_LIMIT", 0),
            monthly_job_limit=_int_env("VIDNOTE_MONTHLY_JOB_LIMIT", 0),
            submissions_paused=paused_from_environment(),
            pause_message=(os.environ.get("VIDNOTE_PAUSE_MESSAGE") or DEFAULT_PAUSE_MESSAGE).strip(),
        ),
    )


def _int_env(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc


class AbuseGuard:
    """Reads the runtime switch and enforces the configured caps."""

    def __init__(self, engine: Engine, policy: AbusePolicy | None = None) -> None:
        self.engine, self.policy = engine, policy or AbusePolicy()

    # ------------------------------------------------------------ pause switch
    def paused(self, conn: Connection | None = None) -> bool:
        if self.policy.submissions_paused:
            return True
        statement = select(service_flags.c.value).where(service_flags.c.key == PAUSE_FLAG)
        if conn is not None:
            return bool(conn.execute(statement).scalar_one_or_none())
        with self.engine.connect() as connection:
            return bool(connection.execute(statement).scalar_one_or_none())

    def ensure_open(self, conn: Connection | None = None) -> None:
        if self.paused(conn):
            raise SubmissionsPaused(self.policy.pause_message, details={"paused": True})

    def set_paused(self, paused: bool, *, actor: str = "", now: datetime | None = None) -> bool:
        """Flip the runtime switch for every API/worker process sharing this database."""
        statement = (
            pg_insert(service_flags)
            .values(key=PAUSE_FLAG, value=bool(paused), updated_at=now or utcnow(), updated_by=actor[:200])
            .on_conflict_do_update(
                index_elements=[service_flags.c.key],
                set_={
                    "value": bool(paused),
                    "updated_at": now or utcnow(),
                    "updated_by": actor[:200],
                },
            )
        )
        with self.engine.begin() as conn:
            conn.execute(statement)
        return bool(paused)

    # --------------------------------------------------------------- admission
    def check_admission(
        self,
        conn: Connection,
        *,
        workspace_id: str,
        owner_id: str,
        now: datetime | None = None,
        reserve_seconds: int = 0,
        enforce_active_slot: bool = True,
    ) -> None:
        """Refuse a new upload; must run inside the admission transaction.

        The caller holds ``FOR UPDATE`` on the owner row, so the active-job count
        cannot be bypassed by concurrent admissions.
        """
        now = now or utcnow()
        self.ensure_open(conn)

        if enforce_active_slot:
            active = self.active_jobs(conn, owner_id=owner_id)
            if active >= self.policy.max_active_jobs:
                raise ActiveJobLimitExceeded(
                    "已有进行中的任务，请等待或取消",
                    details={"limit": self.policy.max_active_jobs, "active": active},
                )

        if self.policy.monthly_job_limit:
            used = self.jobs_since(conn, owner_id=owner_id, since=month_start(now))
            if used >= self.policy.monthly_job_limit:
                raise MonthlyJobLimitExceeded(
                    "本月任务数已达上限",
                    details={
                        "limit": self.policy.monthly_job_limit,
                        "used": used,
                        "resets_at": next_month_start(now).isoformat(),
                    },
                )

        if self.policy.daily_job_limit:
            used = self.jobs_since(conn, owner_id=owner_id, since=day_start(now))
            if used >= self.policy.daily_job_limit:
                raise DailyJobLimitExceeded(
                    "今日任务数已达上限",
                    details={
                        "limit": self.policy.daily_job_limit,
                        "used": used,
                        "resets_at": next_day_start(now).isoformat(),
                    },
                )

        if self.policy.daily_media_minutes:
            limit_seconds = self.policy.daily_media_minutes * 60
            used = self.media_seconds_since(conn, workspace_id=workspace_id, since=day_start(now))
            # A single reservation may be larger than the daily budget (the default
            # monthly reservation is 120 minutes). Clamp it for the daily check so
            # enabling a daily cap cannot reject every upload on an empty day.
            effective_reserve = min(max(0, reserve_seconds), limit_seconds)
            if used + effective_reserve > limit_seconds:
                raise DailyMediaLimitExceeded(
                    "今日媒体分析额度已用尽",
                    details={
                        "limit_minutes": self.policy.daily_media_minutes,
                        "used_minutes": round(used / 60, 2),
                        "remaining_minutes": max(0, round((limit_seconds - used) / 60, 2)),
                        "resets_at": next_day_start(now).isoformat(),
                    },
                )

    # ------------------------------------------------------------------- counts
    def active_jobs(self, conn: Connection, *, owner_id: str) -> int:
        return int(
            conn.execute(
                select(func.count())
                .select_from(analysis_jobs)
                .where(
                    analysis_jobs.c.created_by == owner_id,
                    analysis_jobs.c.status.in_(ACTIVE_STATUSES),
                )
            ).scalar_one()
        )

    def jobs_since(self, conn: Connection, *, owner_id: str, since: datetime) -> int:
        """Count admissions, not surviving jobs: deleting a task never refunds caps."""
        return int(
            conn.execute(
                select(func.count())
                .select_from(job_admissions)
                .where(
                    job_admissions.c.owner_id == owner_id,
                    job_admissions.c.created_at >= since,
                )
            ).scalar_one()
        )

    def media_seconds_since(self, conn: Connection, *, workspace_id: str, since: datetime) -> int:
        total = conn.execute(
            select(func.coalesce(func.sum(usage_ledger.c.billed_quantity), 0)).where(
                usage_ledger.c.workspace_id == workspace_id,
                usage_ledger.c.usage_kind == MEDIA_KIND,
                usage_ledger.c.state.in_((RESERVED, SETTLED)),
                usage_ledger.c.created_at >= since,
            )
        ).scalar_one()
        return int(total or 0)

    # ----------------------------------------------------------------- summary
    def snapshot(self, *, workspace_id: str, owner_id: str, now: datetime | None = None) -> dict[str, Any]:
        """Return limits and current usage for the usage page and health checks."""
        now = now or utcnow()
        with self.engine.connect() as conn:
            active = self.active_jobs(conn, owner_id=owner_id)
            daily_jobs = self.jobs_since(conn, owner_id=owner_id, since=day_start(now))
            monthly_jobs = self.jobs_since(conn, owner_id=owner_id, since=month_start(now))
            daily_seconds = self.media_seconds_since(conn, workspace_id=workspace_id, since=day_start(now))
            paused = self.paused(conn)
        daily_limit = self.policy.daily_media_minutes * 60
        return {
            "submissions_paused": paused,
            "active_jobs": {"limit": self.policy.max_active_jobs, "active": active},
            "daily": {
                "resets_at": next_day_start(now).isoformat(),
                "limit_jobs": self.policy.daily_job_limit,
                "used_jobs": daily_jobs,
                "limit_minutes": self.policy.daily_media_minutes,
                "used_minutes": round(daily_seconds / 60, 2),
                "remaining_minutes": (
                    max(0, round((daily_limit - daily_seconds) / 60, 2))
                    if self.policy.daily_media_minutes
                    else None
                ),
            },
            "monthly_jobs": {
                "limit": self.policy.monthly_job_limit,
                "used": monthly_jobs,
            },
        }
