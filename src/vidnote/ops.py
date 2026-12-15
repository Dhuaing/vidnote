"""Read-only operational metrics and alert evaluation for hosted deployments.

Covers the T4.4 monitoring surface: job backlog and oldest age, worker lease
reclaim, media-deletion lag, ASR/LLM cost split and authentication throttling.
The service only aggregates existing tables; it never mutates state and never
returns workspace IDs, emails, object keys or filenames.

Exposed two ways:
* ``GET /api/ops/status`` (hosted, requires ``VIDNOTE_OPS_TOKEN`` via ``X-Ops-Token``);
* ``python -m vidnote.web --ops`` for cron/on-call inspection on the server.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.engine import Engine

from vidnote.adapters.db.core import analysis_jobs, auth_throttle, media_objects, usage_ledger
from vidnote.adapters.db.errors import utcnow
from vidnote.auth import MAX_LOGIN_ATTEMPTS, MAX_LOGIN_ATTEMPTS_PER_IP
from vidnote.extract.asr_cloud import asr_cost_microunits_per_minute
from vidnote.quota import MEDIA_KIND, RESERVED, SETTLED, month_start

ACTIVE_STATUSES = ("queued", "running", "retrying")
TERMINAL_STATUSES = ("succeeded", "failed", "cancelled")
AUTH_WINDOW_SECONDS = 900
BY_MODEL_LIMIT = 10
TOKEN_MIN_LENGTH = 16


@dataclass(frozen=True)
class OpsPolicy:
    """Alert thresholds and the ASR unit price used for the cost split.

    ``0`` disables a count-based alert; ``asr_cost_microunits_per_minute`` is
    ``0`` until T4.1 freezes the production ASR price, so the ASR cost stays
    ``None`` rather than inventing a number.

    ``auth_attacks_warn`` only counts *hot* buckets (one whose own attempt count
    has reached the per-kind login limit); it never changes which bucket is hot.
    """

    backlog_warn: int = 25
    oldest_job_age_warn_seconds: int = 900
    expired_lease_warn: int = 1
    pending_deletions_warn: int = 10
    media_delete_lag_warn_seconds: int = 3600
    auth_attacks_warn: int = 5
    budget_usage_warn_ratio: float = 0.8
    asr_cost_microunits_per_minute: int = 0
    global_budget_microunits: int = 0

    def __post_init__(self) -> None:
        for name in (
            "backlog_warn",
            "oldest_job_age_warn_seconds",
            "expired_lease_warn",
            "pending_deletions_warn",
            "media_delete_lag_warn_seconds",
            "auth_attacks_warn",
            "asr_cost_microunits_per_minute",
            "global_budget_microunits",
        ):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be non-negative")
        if not 0 < self.budget_usage_warn_ratio <= 1:
            raise ValueError("budget_usage_warn_ratio must be in (0, 1]")


def ops_policy_from_environment() -> OpsPolicy:
    return OpsPolicy(
        backlog_warn=_int_env("VIDNOTE_OPS_BACKLOG_WARN", 25),
        oldest_job_age_warn_seconds=_int_env("VIDNOTE_OPS_OLDEST_JOB_SECONDS", 900),
        expired_lease_warn=_int_env("VIDNOTE_OPS_EXPIRED_LEASE_WARN", 1),
        pending_deletions_warn=_int_env("VIDNOTE_OPS_PENDING_DELETIONS_WARN", 10),
        media_delete_lag_warn_seconds=_int_env("VIDNOTE_OPS_MEDIA_DELETE_LAG_SECONDS", 3600),
        auth_attacks_warn=_int_env("VIDNOTE_OPS_AUTH_ATTACKS_WARN", 5),
        budget_usage_warn_ratio=_float_env("VIDNOTE_OPS_BUDGET_WARN_RATIO", 0.8),
        # Cloud ASR defaults to the published unit price; local CPU defaults to 0.
        asr_cost_microunits_per_minute=asr_cost_microunits_per_minute(),
        global_budget_microunits=_int_env("VIDNOTE_GLOBAL_BUDGET_MICROUNITS", 0),
    )


def _read_ops_token(env_name: str) -> str:
    from vidnote.config import read_secret

    try:
        token = (read_secret(env_name) or "").strip()
    except RuntimeError as exc:
        raise ValueError(f"{env_name} 配置无效") from exc
    if not token:
        return ""
    if len(token) < TOKEN_MIN_LENGTH:
        raise ValueError(f"{env_name} must be at least {TOKEN_MIN_LENGTH} characters")
    return token


def ops_token_from_environment() -> str:
    """Read the active ops token from env or a Docker secret, failing fast if malformed.

    An absent token keeps the endpoint disabled (404). A configured but too-short
    token is a deployment error, not something to silently ignore.
    """
    return _read_ops_token("VIDNOTE_OPS_TOKEN")


def ops_tokens_from_environment() -> tuple[str, ...]:
    """Return active + optional previous ops token for zero-downtime rotation."""
    active = _read_ops_token("VIDNOTE_OPS_TOKEN")
    previous = _read_ops_token("VIDNOTE_OPS_TOKEN_PREVIOUS")
    if previous and not active:
        raise ValueError("VIDNOTE_OPS_TOKEN_PREVIOUS requires active VIDNOTE_OPS_TOKEN")
    if not active:
        return ()
    if previous and previous != active:
        return (active, previous)
    return (active,)


def _int_env(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc


def _float_env(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number") from exc


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _age_seconds(now: datetime, value: datetime | None) -> int | None:
    if value is None:
        return None
    return max(0, int((now - value).total_seconds()))


def _minutes(seconds: int) -> float:
    return round(seconds / 60, 2)


def _bucket_kind(bucket: str) -> str:
    parts = str(bucket).split(":", 2)
    return parts[1] if len(parts) >= 2 else "other"


def _bucket_limit(bucket: str) -> int | None:
    kind = _bucket_kind(bucket)
    if kind == "email":
        return MAX_LOGIN_ATTEMPTS
    if kind == "ip":
        return MAX_LOGIN_ATTEMPTS_PER_IP
    return None


class OpsService:
    """Aggregates the operational snapshot; safe to call from any process."""

    def __init__(self, engine: Engine, policy: OpsPolicy | None = None) -> None:
        self.engine, self.policy = engine, policy or OpsPolicy()

    # ------------------------------------------------------------------ report
    def report(self, now: datetime | None = None) -> dict[str, Any]:
        now = now or utcnow()
        metrics = self.metrics(now)
        alerts = self.alerts(metrics)
        status = "ok"
        if any(alert["severity"] == "critical" for alert in alerts):
            status = "critical"
        elif alerts:
            status = "degraded"
        return {
            "generated_at": now.isoformat(),
            "status": status,
            "healthy": status == "ok",
            "alerts": alerts,
            "metrics": metrics,
        }

    # ----------------------------------------------------------------- metrics
    def metrics(self, now: datetime | None = None) -> dict[str, Any]:
        """Aggregate in a few round trips using PostgreSQL ``FILTER`` clauses."""
        now = now or utcnow()
        day_ago = now - timedelta(hours=24)
        window_start = now - timedelta(seconds=AUTH_WINDOW_SECONDS)
        month = month_start(now)

        jobs = analysis_jobs
        active = jobs.c.status.in_(ACTIVE_STATUSES)
        recent = jobs.c.updated_at >= day_ago
        deleting = jobs.c.stage == "deleting"
        expired_lease = and_(
            jobs.c.status == "running",
            jobs.c.lease_until.is_not(None),
            jobs.c.lease_until < now,
        )
        retry_due = and_(
            jobs.c.status == "retrying",
            jobs.c.lease_until.is_not(None),
            jobs.c.lease_until <= now,
        )

        with self.engine.connect() as conn:
            job_row = conn.execute(
                select(
                    func.count().filter(jobs.c.status == "queued").label("queued"),
                    func.count().filter(jobs.c.status == "running").label("running"),
                    func.count().filter(jobs.c.status == "retrying").label("retrying"),
                    func.count().filter(retry_due).label("retrying_due"),
                    func.count().filter(expired_lease).label("expired_leases"),
                    func.count().filter(and_(jobs.c.status == "succeeded", recent)).label("succeeded_24h"),
                    func.count().filter(and_(jobs.c.status == "failed", recent)).label("failed_24h"),
                    func.count().filter(and_(jobs.c.status == "cancelled", recent)).label("cancelled_24h"),
                    func.count().filter(and_(
                        jobs.c.status == "failed",
                        jobs.c.error_code == "ATTEMPTS_EXHAUSTED",
                        recent,
                    )).label("exhausted_24h"),
                    func.count().filter(deleting).label("pending_deletions"),
                    func.min(jobs.c.created_at).filter(jobs.c.status == "queued").label("oldest_queued"),
                    func.min(jobs.c.lease_until).filter(expired_lease).label("oldest_expired_lease"),
                    func.min(jobs.c.updated_at).filter(deleting).label("oldest_pending_delete"),
                )
                .select_from(jobs)
                .where(or_(active, recent, deleting))
            ).mappings().one()
            media_row = conn.execute(
                select(
                    func.count().label("overdue_objects"),
                    func.min(media_objects.c.expires_at).label("oldest_overdue"),
                )
                .select_from(media_objects)
                .where(media_objects.c.deleted_at.is_(None), media_objects.c.expires_at <= now)
            ).mappings().one()
            usage_row = conn.execute(
                select(
                    func.coalesce(
                        func.sum(usage_ledger.c.billed_quantity).filter(usage_ledger.c.state == SETTLED), 0
                    ).label("media_settled"),
                    func.coalesce(
                        func.sum(usage_ledger.c.billed_quantity).filter(usage_ledger.c.state == RESERVED), 0
                    ).label("media_reserved"),
                    # Settled rows with a recorded amount carry their real ASR cost
                    # (cloud metered or local 0); legacy rows without an amount are
                    # estimated from the configured unit price.
                    func.coalesce(
                        func.sum(usage_ledger.c.amount_microunits).filter(and_(
                            usage_ledger.c.state == SETTLED,
                            usage_ledger.c.amount_microunits.is_not(None),
                        )), 0
                    ).label("media_recorded_cost"),
                    func.coalesce(
                        func.sum(usage_ledger.c.billed_quantity).filter(and_(
                            usage_ledger.c.state == SETTLED,
                            usage_ledger.c.amount_microunits.is_(None),
                        )), 0
                    ).label("media_unpriced_seconds"),
                ).where(
                    usage_ledger.c.usage_kind == MEDIA_KIND,
                    usage_ledger.c.created_at >= month,
                )
            ).mappings().one()
            llm_totals = conn.execute(
                select(
                    func.count().label("calls"),
                    func.coalesce(func.sum(usage_ledger.c.input_tokens), 0).label("input_tokens"),
                    func.coalesce(func.sum(usage_ledger.c.cached_tokens), 0).label("cached_tokens"),
                    func.coalesce(func.sum(usage_ledger.c.output_tokens), 0).label("output_tokens"),
                    func.coalesce(func.sum(usage_ledger.c.amount_microunits), 0).label("cost"),
                ).where(
                    usage_ledger.c.usage_kind == "llm",
                    usage_ledger.c.state == SETTLED,
                    usage_ledger.c.created_at >= month,
                )
            ).mappings().one()
            by_model = [
                {
                    "model": str(row["model"]),
                    "calls": int(row["calls"]),
                    "tokens": int(row["input_tokens"]) + int(row["output_tokens"]),
                    "cost_microunits": int(row["cost"]),
                }
                for row in conn.execute(
                    select(
                        usage_ledger.c.model,
                        func.count().label("calls"),
                        func.coalesce(func.sum(usage_ledger.c.input_tokens), 0).label("input_tokens"),
                        func.coalesce(func.sum(usage_ledger.c.output_tokens), 0).label("output_tokens"),
                        func.coalesce(func.sum(usage_ledger.c.amount_microunits), 0).label("cost"),
                    )
                    .where(
                        usage_ledger.c.usage_kind == "llm",
                        usage_ledger.c.state == SETTLED,
                        usage_ledger.c.created_at >= month,
                    )
                    .group_by(usage_ledger.c.model)
                    .order_by(func.coalesce(func.sum(usage_ledger.c.amount_microunits), 0).desc())
                    .limit(BY_MODEL_LIMIT)
                ).mappings().all()
            ]
            throttle_rows = conn.execute(
                select(auth_throttle.c.bucket, auth_throttle.c.attempts).where(
                    auth_throttle.c.window_start >= window_start
                )
            ).all()

        # A bucket is "hot" only when it reached the real per-kind login limit;
        # auth_attacks_warn below is purely the count-of-hot-buckets alert threshold.
        throttled_email = throttled_ip = 0
        max_attempts = 0
        for bucket, attempts in throttle_rows:
            value = int(attempts)
            max_attempts = max(max_attempts, value)
            limit = _bucket_limit(bucket)
            if limit is None or value < limit:
                continue
            if _bucket_kind(bucket) == "email":
                throttled_email += 1
            else:
                throttled_ip += 1

        media_settled = int(usage_row["media_settled"])
        media_reserved = int(usage_row["media_reserved"])
        recorded_cost = int(usage_row["media_recorded_cost"])
        unpriced_seconds = int(usage_row["media_unpriced_seconds"])
        legacy_estimate = (
            int(round(unpriced_seconds / 60 * self.policy.asr_cost_microunits_per_minute))
            if self.policy.asr_cost_microunits_per_minute
            else 0
        )
        asr_cost = recorded_cost + legacy_estimate
        llm_cost = int(llm_totals["cost"])
        budget = self.policy.global_budget_microunits
        oldest_queued = job_row["oldest_queued"]
        oldest_expired_lease = job_row["oldest_expired_lease"]
        oldest_pending_delete = job_row["oldest_pending_delete"]
        oldest_overdue = media_row["oldest_overdue"]
        return {
            "jobs": {
                "queued": int(job_row["queued"]),
                "running": int(job_row["running"]),
                "retrying": int(job_row["retrying"]),
                "retrying_due": int(job_row["retrying_due"]),
                "oldest_queued_at": _iso(oldest_queued),
                "oldest_queued_age_seconds": _age_seconds(now, oldest_queued),
                "expired_leases": int(job_row["expired_leases"]),
                "oldest_expired_lease_at": _iso(oldest_expired_lease),
                "oldest_expired_lease_seconds": _age_seconds(now, oldest_expired_lease),
                "failed_attempts_exhausted_24h": int(job_row["exhausted_24h"]),
                "succeeded_24h": int(job_row["succeeded_24h"]),
                "failed_24h": int(job_row["failed_24h"]),
                "cancelled_24h": int(job_row["cancelled_24h"]),
            },
            "media": {
                "pending_deletions": int(job_row["pending_deletions"]),
                "oldest_pending_delete_at": _iso(oldest_pending_delete),
                "oldest_pending_delete_seconds": _age_seconds(now, oldest_pending_delete),
                "overdue_objects": int(media_row["overdue_objects"]),
                "oldest_overdue_at": _iso(oldest_overdue),
                "oldest_overdue_seconds": _age_seconds(now, oldest_overdue),
            },
            "cost": {
                "month": month.date().isoformat(),
                "asr": {
                    "settled_minutes": _minutes(media_settled),
                    "reserved_minutes": _minutes(media_reserved),
                    "cost_microunits": asr_cost,
                    "recorded_cost_microunits": recorded_cost,
                    "unpriced_legacy_minutes": _minutes(unpriced_seconds),
                    "legacy_estimate_microunits": legacy_estimate,
                },
                "llm": {
                    "calls": int(llm_totals["calls"]),
                    "input_tokens": int(llm_totals["input_tokens"]),
                    "cached_tokens": int(llm_totals["cached_tokens"]),
                    "output_tokens": int(llm_totals["output_tokens"]),
                    "cost_microunits": llm_cost,
                    "by_model": by_model,
                },
                "global_budget_microunits": budget,
                "budget_used_ratio": (
                    round(llm_cost / budget, 4) if budget > 0 else None
                ),
            },
            "auth": {
                "window_seconds": AUTH_WINDOW_SECONDS,
                "active_buckets": len(throttle_rows),
                "throttled_email_buckets": throttled_email,
                "throttled_ip_buckets": throttled_ip,
                "max_attempts": max_attempts,
            },
        }

    # ------------------------------------------------------------------ alerts
    def alerts(self, metrics: dict[str, Any]) -> list[dict[str, Any]]:
        policy = self.policy
        jobs, media, cost, auth = (
            metrics["jobs"], metrics["media"], metrics["cost"], metrics["auth"]
        )
        found: list[dict[str, Any]] = []

        def add(code: str, severity: str, message: str, value: Any, threshold: Any) -> None:
            found.append({
                "code": code,
                "severity": severity,
                "message": message,
                "value": value,
                "threshold": threshold,
            })

        backlog = jobs["queued"] + jobs["retrying_due"]
        if policy.backlog_warn and backlog > policy.backlog_warn:
            add("BACKLOG_HIGH", "warning", "待处理任务积压超过阈值", backlog, policy.backlog_warn)
        oldest_age = jobs["oldest_queued_age_seconds"] or 0
        if policy.oldest_job_age_warn_seconds and oldest_age > policy.oldest_job_age_warn_seconds:
            add("OLDEST_JOB_STALE", "warning", "最老排队任务等待过久", oldest_age,
                policy.oldest_job_age_warn_seconds)
        if policy.expired_lease_warn and jobs["expired_leases"] >= policy.expired_lease_warn:
            # A running job whose lease expired means a worker died or is stuck.
            add("EXPIRED_LEASES", "critical", "存在未续租的运行中任务（worker 可能异常退出）",
                jobs["expired_leases"], policy.expired_lease_warn)
        if policy.pending_deletions_warn and media["pending_deletions"] >= policy.pending_deletions_warn:
            add("PENDING_DELETIONS", "warning", "待清理删除任务积压", media["pending_deletions"],
                policy.pending_deletions_warn)
        overdue_age = media["oldest_overdue_seconds"] or 0
        if policy.media_delete_lag_warn_seconds and overdue_age > policy.media_delete_lag_warn_seconds:
            add("MEDIA_DELETION_LAGGING", "warning", "过期媒体未按期清理", overdue_age,
                policy.media_delete_lag_warn_seconds)
        throttled = auth["throttled_email_buckets"] + auth["throttled_ip_buckets"]
        if policy.auth_attacks_warn and throttled >= policy.auth_attacks_warn:
            add("AUTH_THROTTLE_HOT", "warning", "认证限速持续触发，疑似撞库/暴力尝试", throttled,
                policy.auth_attacks_warn)
        ratio = cost["budget_used_ratio"]
        if ratio is not None and ratio >= 1:
            add("GLOBAL_BUDGET_EXHAUSTED", "critical", "全站月度模型预算已用尽", ratio, 1)
        elif ratio is not None and ratio >= policy.budget_usage_warn_ratio:
            add("GLOBAL_BUDGET_NEAR", "warning", "全站月度模型预算接近上限", ratio,
                policy.budget_usage_warn_ratio)
        return found
