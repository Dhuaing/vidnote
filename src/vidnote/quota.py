"""Per-workspace media-minute quota: reservation, release and settlement."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection, Engine

from vidnote.adapters.db.core import usage_ledger
from vidnote.adapters.db.errors import utcnow

MEDIA_KIND = "media"
RESERVED = "reserved"
SETTLED = "settled"
RELEASED = "released"


class QuotaExceeded(Exception):
    """Raised when the workspace's monthly media allowance is exhausted."""

    def __init__(
        self, message: str = "本月媒体分析额度已用尽", *, details: dict | None = None
    ) -> None:
        super().__init__(message)
        self.details = dict(details or {})


@dataclass(frozen=True)
class QuotaPolicy:
    """Hosted beta allowance: 120 media minutes per workspace per month."""

    monthly_minutes: int = 120
    reserve_minutes: int = 120

    def __post_init__(self) -> None:
        if self.monthly_minutes <= 0 or self.reserve_minutes <= 0:
            raise ValueError("quota minutes must be positive")

    @property
    def monthly_seconds(self) -> int:
        return self.monthly_minutes * 60

    @property
    def reserve_seconds(self) -> int:
        return min(self.reserve_minutes * 60, self.monthly_seconds)


def month_start(now: datetime) -> datetime:
    return datetime(now.year, now.month, 1, tzinfo=timezone.utc)


def next_month_start(now: datetime) -> datetime:
    return datetime(
        now.year + (1 if now.month == 12 else 0),
        1 if now.month == 12 else now.month + 1,
        1,
        tzinfo=timezone.utc,
    )


def quota_from_environment(engine: Engine) -> "QuotaService | None":
    """Quota is opt-in so self-hosted deployments keep unlimited behaviour."""
    if os.environ.get("VIDNOTE_QUOTA_ENABLED", "").strip().lower() not in ("1", "true", "yes"):
        return None
    return QuotaService(
        engine,
        QuotaPolicy(
            monthly_minutes=int(os.environ.get("VIDNOTE_QUOTA_MONTHLY_MINUTES", "120")),
            reserve_minutes=int(os.environ.get("VIDNOTE_QUOTA_RESERVE_MINUTES", "120")),
        ),
    )


class QuotaService:
    def __init__(self, engine: Engine, policy: QuotaPolicy) -> None:
        self.engine, self.policy = engine, policy

    # ----------------------------------------------------------------- queries
    def used_seconds(self, conn: Connection, *, workspace_id: str, now: datetime) -> int:
        total = conn.execute(
            select(func.coalesce(func.sum(usage_ledger.c.billed_quantity), 0)).where(
                usage_ledger.c.workspace_id == workspace_id,
                usage_ledger.c.usage_kind == MEDIA_KIND,
                usage_ledger.c.state.in_((RESERVED, SETTLED)),
                usage_ledger.c.created_at >= month_start(now),
            )
        ).scalar_one()
        return int(total or 0)

    def summary(self, *, workspace_id: str, now: datetime | None = None) -> dict:
        now = now or utcnow()
        with self.engine.connect() as conn:
            used = self.used_seconds(conn, workspace_id=workspace_id, now=now)
        return {
            "period": month_start(now).date().isoformat(),
            "period_end": next_month_start(now).date().isoformat(),
            "resets_at": next_month_start(now).isoformat(),
            "limit_minutes": self.policy.monthly_minutes,
            "used_minutes": round(used / 60, 2),
            "remaining_minutes": max(0, round((self.policy.monthly_seconds - used) / 60, 2)),
        }

    # ------------------------------------------------------------- reservation
    def reserve(self, conn: Connection, *, workspace_id: str, now: datetime | None = None) -> int:
        """Return the reserved seconds, raising when the month is exhausted."""
        now = now or utcnow()
        used = self.used_seconds(conn, workspace_id=workspace_id, now=now)
        if used + self.policy.reserve_seconds > self.policy.monthly_seconds:
            raise QuotaExceeded(
                details={
                    "limit_minutes": self.policy.monthly_minutes,
                    "used_minutes": round(used / 60, 2),
                    "remaining_minutes": max(
                        0, round((self.policy.monthly_seconds - used) / 60, 2)
                    ),
                    "resets_at": next_month_start(now).isoformat(),
                }
            )
        return self.policy.reserve_seconds

    def record(
        self,
        conn: Connection,
        *,
        workspace_id: str,
        job_id: str,
        reserved_seconds: int,
        now: datetime | None = None,
    ) -> None:
        now = now or utcnow()
        conn.execute(
            pg_insert(usage_ledger)
            .values(
                id=str(uuid4()),
                workspace_id=workspace_id,
                job_id=job_id,
                usage_kind=MEDIA_KIND,
                provider="platform",
                model="cpu",
                input_tokens=0,
                cached_tokens=0,
                output_tokens=0,
                amount_microunits=None,
                state=RESERVED,
                billed_quantity=reserved_seconds,
                billed_unit="second",
                request_key=f"quota:{job_id}",
                created_at=now,
            )
            .on_conflict_do_nothing(
                index_elements=[usage_ledger.c.workspace_id, usage_ledger.c.request_key]
            )
        )

    # ---------------------------------------------------------------- recovery
    def release(self, *, workspace_id: str, job_id: str, now: datetime | None = None) -> bool:
        with self.engine.begin() as conn:
            result = conn.execute(
                update(usage_ledger)
                .where(
                    usage_ledger.c.workspace_id == workspace_id,
                    usage_ledger.c.request_key == f"quota:{job_id}",
                    usage_ledger.c.state == RESERVED,
                )
                .values(state=RELEASED, billed_quantity=0, created_at=usage_ledger.c.created_at)
            )
        return bool(result.rowcount)

    def settle_job(
        self, *, workspace_id: str, job_id: str, status: str, media_seconds: int | None,
        provider: str | None = None, amount_microunits: int | None = None,
        now: datetime | None = None,
    ) -> None:
        """Settle on success with the measured duration; release on failure/cancel.

        ``provider`` records which ASR actually ran (local fallback vs cloud) and
        ``amount_microunits`` records its real cost so T4.4 aggregates the ledger
        instead of assuming the configured provider.
        """
        if status in ("failed", "cancelled"):
            self.release(workspace_id=workspace_id, job_id=job_id, now=now)
            return
        if status != "succeeded":
            return
        billed = int(media_seconds or 0)
        values: dict = {
            "state": SETTLED,
            "billed_quantity": billed if billed > 0 else usage_ledger.c.billed_quantity,
        }
        if provider:
            values["model"] = provider
        if amount_microunits is not None:
            values["amount_microunits"] = int(amount_microunits)
        with self.engine.begin() as conn:
            conn.execute(
                update(usage_ledger)
                .where(
                    usage_ledger.c.workspace_id == workspace_id,
                    usage_ledger.c.request_key == f"quota:{job_id}",
                    usage_ledger.c.state == RESERVED,
                )
                .values(**values)
            )
