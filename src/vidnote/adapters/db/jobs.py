"""PostgreSQL Core repository for persistent ``analysis_jobs`` and worker leases."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import and_, case, or_, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from vidnote.adapters.db.core import analysis_jobs
from vidnote.adapters.db.errors import (
    RepositoryConflictError,
    constraint_name,
    row_dict,
    utcnow,
)

_WORKER_OUTCOMES = frozenset({"succeeded", "failed", "retrying"})
_ACTIVE_STATUSES = ("queued", "running", "retrying")


class JobRepository:
    """PostgreSQL Core repository for ``analysis_jobs``."""

    def __init__(self, engine: Engine, *, max_attempts: int = 3) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        self._engine = engine
        self.max_attempts = max_attempts

    def create(
        self,
        *,
        workspace_id: str,
        created_by: str,
        source_type: str,
        idempotency_key: str,
        quota_reserved: int = 0,
        stage: str = "queued",
        progress: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Idempotently create a job or return existing one for ``idempotency_key``.

        Concurrency slots are enforced by the admission transaction in
        ``UploadTasks`` (owner row lock + policy check), not by this repository.
        """
        now = utcnow()
        job_id = str(uuid4())
        existing_stmt = select(analysis_jobs).where(
            analysis_jobs.c.workspace_id == workspace_id,
            analysis_jobs.c.idempotency_key == idempotency_key,
        )
        try:
            with self._engine.begin() as conn:
                existing = conn.execute(existing_stmt).mappings().one_or_none()
                if existing is not None:
                    return dict(existing), False
                row = conn.execute(
                    analysis_jobs.insert()
                    .values(
                        id=job_id,
                        workspace_id=workspace_id,
                        created_by=created_by,
                        source_type=source_type,
                        status="queued",
                        stage=stage,
                        progress=dict(progress or {}),
                        idempotency_key=idempotency_key,
                        quota_reserved=quota_reserved,
                        attempts=0,
                        lease_until=None,
                        heartbeat_at=None,
                        error_code=None,
                        created_at=now,
                        updated_at=now,
                    )
                    .returning(*analysis_jobs.c)
                ).mappings().one()
            return dict(row), True
        except IntegrityError as exc:
            cname = constraint_name(exc)
            # Identical concurrent submissions race on the idempotency key; the
            # winner's job is the canonical answer for both callers.
            if cname == "uq_jobs_workspace_idempotency":
                with self._engine.connect() as conn:
                    existing = conn.execute(existing_stmt).mappings().one_or_none()
                if existing is not None:
                    return dict(existing), False
            raise RepositoryConflictError(str(exc)) from exc

    def get_owned(self, *, workspace_id: str, job_id: str) -> dict[str, Any] | None:
        query = select(analysis_jobs).where(
            analysis_jobs.c.workspace_id == workspace_id,
            analysis_jobs.c.id == job_id,
        )
        with self._engine.connect() as conn:
            row = conn.execute(query).mappings().one_or_none()
        return row_dict(row)

    def list_for_workspace(
        self,
        *,
        workspace_id: str,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        query = (
            select(analysis_jobs)
            .where(analysis_jobs.c.workspace_id == workspace_id)
            .order_by(analysis_jobs.c.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        with self._engine.connect() as conn:
            rows = conn.execute(query).mappings().all()
        return [dict(r) for r in rows]

    def claim_next(
        self,
        *,
        lease_until: datetime,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Claim work or fail one exhausted job, without blocking other workers.

        ``lease_until`` is also the not-before timestamp while retrying. A claim's
        incrementing ``attempts`` is its fencing token; every worker write must
        match it and an unexpired running lease. No schema migration is needed.
        """
        ts = now or utcnow()
        if lease_until <= ts:
            raise ValueError("lease_until must be in the future")
        claimable = (
            select(analysis_jobs.c.id)
            .where(
                or_(
                    analysis_jobs.c.status == "queued",
                    and_(
                        analysis_jobs.c.status.in_(("running", "retrying")),
                        analysis_jobs.c.lease_until.is_not(None),
                        analysis_jobs.c.lease_until <= ts,
                    ),
                )
            )
            .order_by(analysis_jobs.c.created_at.asc())
            .limit(1)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        exhausted = analysis_jobs.c.attempts >= self.max_attempts
        stmt = (
            analysis_jobs.update()
            .where(analysis_jobs.c.id == claimable)
            .values(
                status=case((exhausted, "failed"), else_="running"),
                attempts=case((exhausted, analysis_jobs.c.attempts), else_=analysis_jobs.c.attempts + 1),
                lease_until=case((exhausted, None), else_=lease_until),
                error_code=case((exhausted, "ATTEMPTS_EXHAUSTED"), else_=None),
                heartbeat_at=ts,
                updated_at=ts,
            )
            .returning(*analysis_jobs.c)
        )
        with self._engine.begin() as conn:
            row = conn.execute(stmt).mappings().one_or_none()
        if row is not None and row["status"] == "failed":
            self._last_exhausted = row_dict(row)
            return None
        self._last_exhausted = None
        return row_dict(row) if row is not None and row["status"] == "running" else None

    def pop_last_exhausted(self) -> dict[str, Any] | None:
        item = getattr(self, "_last_exhausted", None)
        self._last_exhausted = None
        return item

    def heartbeat(
        self,
        *,
        job_id: str,
        attempt: int,
        lease_until: datetime,
        stage: str | None = None,
        progress: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        ts = now or utcnow()
        if lease_until <= ts:
            raise ValueError("lease_until must be in the future")
        values: dict[str, Any] = {
            "lease_until": lease_until,
            "heartbeat_at": ts,
            "updated_at": ts,
        }
        if stage is not None:
            values["stage"] = stage
        if progress is not None:
            values["progress"] = dict(progress)
        stmt = (
            analysis_jobs.update()
            .where(*self._lease_predicate(job_id, attempt, ts))
            .values(**values)
            .returning(*analysis_jobs.c)
        )
        with self._engine.begin() as conn:
            row = conn.execute(stmt).mappings().one_or_none()
        return row_dict(row)

    def finish(
        self,
        *,
        job_id: str,
        attempt: int,
        status: str,
        retry_at: datetime | None = None,
        error_code: str | None = None,
        progress: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        if status not in _WORKER_OUTCOMES:
            raise ValueError(f"非法结束状态: {status}")
        ts = now or utcnow()
        if status == "retrying":
            if retry_at is None or retry_at <= ts:
                raise ValueError("retry_at must be in the future")
            if attempt >= self.max_attempts:
                status, error_code = "failed", "ATTEMPTS_EXHAUSTED"
        values: dict[str, Any] = {
            "status": status,
            "lease_until": retry_at if status == "retrying" else None,
            "error_code": error_code,
            "updated_at": ts,
        }
        if progress is not None:
            values["progress"] = dict(progress)
        stmt = (
            analysis_jobs.update()
            .where(*self._lease_predicate(job_id, attempt, ts))
            .values(**values)
            .returning(*analysis_jobs.c)
        )
        with self._engine.begin() as conn:
            row = conn.execute(stmt).mappings().one_or_none()
        return row_dict(row)

    @staticmethod
    def _lease_predicate(job_id: str, attempt: int, now: datetime) -> tuple:
        return (
            analysis_jobs.c.id == job_id,
            analysis_jobs.c.status == "running",
            analysis_jobs.c.attempts == attempt,
            analysis_jobs.c.lease_until > now,
        )

    def cancel_owned(
        self,
        *,
        workspace_id: str,
        job_id: str,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        ts = now or utcnow()
        stmt = (
            analysis_jobs.update()
            .where(
                analysis_jobs.c.workspace_id == workspace_id,
                analysis_jobs.c.id == job_id,
                analysis_jobs.c.status.in_(_ACTIVE_STATUSES),
            )
            .values(status="cancelled", updated_at=ts,
                    lease_until=case((analysis_jobs.c.status == "running", analysis_jobs.c.lease_until), else_=None))
            .returning(*analysis_jobs.c)
        )
        with self._engine.begin() as conn:
            row = conn.execute(stmt).mappings().one_or_none()
        return row_dict(row)
