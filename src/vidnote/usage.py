"""Hosted LLM usage ledger and the site-wide budget breaker."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Engine

from vidnote.adapters.db.core import usage_ledger
from vidnote.adapters.db.errors import utcnow
from vidnote.quota import month_start

LLM_KIND = "llm"


class GlobalBudgetExceeded(Exception):
    """The site-wide model budget for this month has been spent."""

    def __init__(self, message: str = "全站模型预算已用尽，请稍后再试") -> None:
        super().__init__(message)


@dataclass(frozen=True)
class UsagePolicy:
    """0 disables the breaker; hosted deployments set a monthly ceiling."""

    global_budget_microunits: int = 0

    def __post_init__(self) -> None:
        if self.global_budget_microunits < 0:
            raise ValueError("global budget must be non-negative")


def usage_from_environment(engine: Engine) -> "UsageLedgerService | None":
    """Ledger recording follows the hosted switch; self-hosted keeps the JSONL file."""
    if os.environ.get("VIDNOTE_QUOTA_ENABLED", "").strip().lower() not in ("1", "true", "yes"):
        return None
    return UsageLedgerService(
        engine,
        UsagePolicy(
            global_budget_microunits=int(
                os.environ.get("VIDNOTE_GLOBAL_BUDGET_MICROUNITS", "0") or 0
            )
        ),
    )


class UsageLedgerService:
    def __init__(self, engine: Engine, policy: UsagePolicy | None = None) -> None:
        self.engine, self.policy = engine, policy or UsagePolicy()

    # ------------------------------------------------------------------ ledger
    def record_llm(
        self,
        *,
        workspace_id: str,
        job_id: str,
        provider: str,
        model: str,
        purpose: str,
        record: dict,
        now: datetime | None = None,
    ) -> None:
        """Append one billable model call (provider reports every call, so every row counts)."""
        now = now or utcnow()
        with self.engine.begin() as conn:
            conn.execute(
                pg_insert(usage_ledger)
                .values(
                    id=str(uuid4()),
                    workspace_id=workspace_id,
                    job_id=job_id,
                    usage_kind=LLM_KIND,
                    provider=provider,
                    model=model,
                    input_tokens=int(record.get("prompt_tokens") or 0),
                    cached_tokens=int(record.get("cache_hit_tokens") or 0),
                    output_tokens=int(record.get("completion_tokens") or 0),
                    amount_microunits=int(record.get("cost_microunits") or 0),
                    state="settled",
                    billed_quantity=None,
                    billed_unit=None,
                    request_key=f"llm:{uuid4()}",
                    created_at=now,
                )
            )

    # ------------------------------------------------------------------ budgets
    def global_spend(self, now: datetime | None = None) -> int:
        now = now or utcnow()
        with self.engine.connect() as conn:
            total = conn.execute(
                select(func.coalesce(func.sum(usage_ledger.c.amount_microunits), 0)).where(
                    usage_ledger.c.usage_kind == LLM_KIND,
                    usage_ledger.c.state == "settled",
                    usage_ledger.c.created_at >= month_start(now),
                )
            ).scalar_one()
        return int(total or 0)

    def budget_exceeded(self, now: datetime | None = None) -> bool:
        limit = self.policy.global_budget_microunits
        return bool(limit) and self.global_spend(now) >= limit

    def ensure_budget(self, now: datetime | None = None) -> None:
        if self.budget_exceeded(now):
            raise GlobalBudgetExceeded()

    # ------------------------------------------------------------------ summary
    def summary(self, *, workspace_id: str, now: datetime | None = None) -> dict:
        now = now or utcnow()
        with self.engine.connect() as conn:
            row = conn.execute(
                select(
                    func.count().label("calls"),
                    func.coalesce(func.sum(usage_ledger.c.input_tokens), 0).label("input_tokens"),
                    func.coalesce(func.sum(usage_ledger.c.cached_tokens), 0).label("cached_tokens"),
                    func.coalesce(func.sum(usage_ledger.c.output_tokens), 0).label("output_tokens"),
                    func.coalesce(func.sum(usage_ledger.c.amount_microunits), 0).label("cost"),
                ).where(
                    usage_ledger.c.workspace_id == workspace_id,
                    usage_ledger.c.usage_kind == LLM_KIND,
                    usage_ledger.c.created_at >= month_start(now),
                )
            ).mappings().one()
        return {
            "llm_calls": int(row["calls"]),
            "input_tokens": int(row["input_tokens"]),
            "cached_tokens": int(row["cached_tokens"]),
            "output_tokens": int(row["output_tokens"]),
            "cost_microunits": int(row["cost"]),
        }
