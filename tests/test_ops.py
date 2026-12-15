"""Offline contract tests for the operational metrics policy and alert rules."""

from __future__ import annotations

import pytest

from vidnote.ops import (
    OpsPolicy,
    OpsService,
    ops_policy_from_environment,
    ops_token_from_environment,
)


def base_metrics() -> dict:
    return {
        "jobs": {
            "queued": 0, "running": 0, "retrying": 0, "retrying_due": 0,
            "oldest_queued_at": None, "oldest_queued_age_seconds": None,
            "expired_leases": 0, "oldest_expired_lease_at": None,
            "oldest_expired_lease_seconds": None,
            "failed_attempts_exhausted_24h": 0,
            "succeeded_24h": 0, "failed_24h": 0, "cancelled_24h": 0,
        },
        "media": {
            "pending_deletions": 0, "oldest_pending_delete_at": None,
            "oldest_pending_delete_seconds": None, "overdue_objects": 0,
            "oldest_overdue_at": None, "oldest_overdue_seconds": None,
        },
        "cost": {
            "month": "2026-12-01",
            "asr": {"settled_minutes": 0.0, "reserved_minutes": 0.0, "cost_microunits": None},
            "llm": {
                "calls": 0, "input_tokens": 0, "cached_tokens": 0, "output_tokens": 0,
                "cost_microunits": 0, "by_model": [],
            },
            "global_budget_microunits": 0,
            "budget_used_ratio": None,
        },
        "auth": {
            "window_seconds": 900, "active_buckets": 0,
            "throttled_email_buckets": 0, "throttled_ip_buckets": 0, "max_attempts": 0,
        },
    }


def alerts(metrics: dict, policy: OpsPolicy | None = None) -> list[dict]:
    return OpsService(object(), policy).alerts(metrics)


def test_policy_defaults_and_environment_parsing(monkeypatch) -> None:
    for name in (
        "VIDNOTE_OPS_BACKLOG_WARN", "VIDNOTE_OPS_OLDEST_JOB_SECONDS", "VIDNOTE_OPS_EXPIRED_LEASE_WARN",
        "VIDNOTE_OPS_PENDING_DELETIONS_WARN", "VIDNOTE_OPS_MEDIA_DELETE_LAG_SECONDS",
        "VIDNOTE_OPS_AUTH_ATTACKS_WARN", "VIDNOTE_OPS_BUDGET_WARN_RATIO",
        "VIDNOTE_ASR_COST_MICROUNITS_PER_MINUTE", "VIDNOTE_GLOBAL_BUDGET_MICROUNITS",
    ):
        monkeypatch.delenv(name, raising=False)
    assert ops_policy_from_environment() == OpsPolicy()

    monkeypatch.setenv("VIDNOTE_OPS_BACKLOG_WARN", "7")
    monkeypatch.setenv("VIDNOTE_OPS_OLDEST_JOB_SECONDS", "120")
    monkeypatch.setenv("VIDNOTE_OPS_BUDGET_WARN_RATIO", "0.5")
    monkeypatch.setenv("VIDNOTE_ASR_COST_MICROUNITS_PER_MINUTE", "900")
    monkeypatch.setenv("VIDNOTE_GLOBAL_BUDGET_MICROUNITS", "10000")
    policy = ops_policy_from_environment()
    assert policy.backlog_warn == 7
    assert policy.oldest_job_age_warn_seconds == 120
    assert policy.budget_usage_warn_ratio == 0.5
    assert policy.asr_cost_microunits_per_minute == 900
    assert policy.global_budget_microunits == 10000

    monkeypatch.setenv("VIDNOTE_OPS_BACKLOG_WARN", "many")
    with pytest.raises(ValueError, match="VIDNOTE_OPS_BACKLOG_WARN"):
        ops_policy_from_environment()


def test_policy_rejects_invalid_values() -> None:
    with pytest.raises(ValueError, match="budget_usage_warn_ratio"):
        OpsPolicy(budget_usage_warn_ratio=0)
    with pytest.raises(ValueError, match="budget_usage_warn_ratio"):
        OpsPolicy(budget_usage_warn_ratio=1.5)
    with pytest.raises(ValueError, match="backlog_warn"):
        OpsPolicy(backlog_warn=-1)


def test_asr_cost_defaults_follow_provider(monkeypatch) -> None:
    for name in ("VIDNOTE_ASR_COST_MICROUNITS_PER_MINUTE", "VIDNOTE_ASR_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    assert ops_policy_from_environment().asr_cost_microunits_per_minute == 0

    monkeypatch.setenv("VIDNOTE_ASR_PROVIDER", "cloud")
    assert ops_policy_from_environment().asr_cost_microunits_per_minute == 13200

    monkeypatch.setenv("VIDNOTE_ASR_COST_MICROUNITS_PER_MINUTE", "9000")
    assert ops_policy_from_environment().asr_cost_microunits_per_minute == 9000


def test_ops_token_requires_configured_strong_value(monkeypatch) -> None:
    monkeypatch.delenv("VIDNOTE_OPS_TOKEN", raising=False)
    monkeypatch.delenv("VIDNOTE_OPS_TOKEN_FILE", raising=False)
    assert ops_token_from_environment() == ""
    monkeypatch.setenv("VIDNOTE_OPS_TOKEN", "short")
    with pytest.raises(ValueError, match="VIDNOTE_OPS_TOKEN"):
        ops_token_from_environment()
    monkeypatch.setenv("VIDNOTE_OPS_TOKEN", "ops-token-0123456789-abcdef")
    assert ops_token_from_environment() == "ops-token-0123456789-abcdef"


def test_ops_token_supports_docker_secret_file(monkeypatch, tmp_path) -> None:
    secret = tmp_path / "ops_token"
    secret.write_text("file-token-0123456789-abcdef\n", encoding="utf-8")
    monkeypatch.delenv("VIDNOTE_OPS_TOKEN", raising=False)
    monkeypatch.setenv("VIDNOTE_OPS_TOKEN_FILE", str(secret))
    assert ops_token_from_environment() == "file-token-0123456789-abcdef"

    monkeypatch.setenv("VIDNOTE_OPS_TOKEN", "also-configured-0123456789")
    with pytest.raises(ValueError, match="VIDNOTE_OPS_TOKEN"):
        ops_token_from_environment()


def test_healthy_snapshot_has_no_alerts() -> None:
    assert alerts(base_metrics()) == []


def test_backlog_and_oldest_job_alerts() -> None:
    metrics = base_metrics()
    metrics["jobs"].update({"queued": 20, "retrying_due": 10})
    codes = {alert["code"] for alert in alerts(metrics, OpsPolicy(backlog_warn=25))}
    assert codes == {"BACKLOG_HIGH"}

    metrics["jobs"]["oldest_queued_age_seconds"] = 1200
    found = {alert["code"]: alert for alert in alerts(metrics, OpsPolicy(backlog_warn=25))}
    assert found["OLDEST_JOB_STALE"]["value"] == 1200
    assert found["OLDEST_JOB_STALE"]["severity"] == "warning"


def test_expired_lease_alert_is_critical_and_disabled_at_zero() -> None:
    metrics = base_metrics()
    metrics["jobs"]["expired_leases"] = 1
    metrics["jobs"]["oldest_expired_lease_seconds"] = 300
    found = alerts(metrics)
    assert [alert["code"] for alert in found] == ["EXPIRED_LEASES"]
    assert found[0]["severity"] == "critical"

    assert alerts(metrics, OpsPolicy(expired_lease_warn=0)) == []


def test_media_deletion_and_pending_alerts() -> None:
    metrics = base_metrics()
    metrics["media"].update({
        "pending_deletions": 10, "oldest_pending_delete_seconds": 7200,
        "overdue_objects": 2, "oldest_overdue_seconds": 7200,
    })
    codes = {alert["code"] for alert in alerts(metrics)}
    assert codes == {"PENDING_DELETIONS", "MEDIA_DELETION_LAGGING"}


def test_auth_throttle_alert_counts_email_and_ip_buckets() -> None:
    metrics = base_metrics()
    metrics["auth"].update({"throttled_email_buckets": 2, "throttled_ip_buckets": 3})
    found = alerts(metrics, OpsPolicy(auth_attacks_warn=5))
    assert [alert["code"] for alert in found] == ["AUTH_THROTTLE_HOT"]
    assert found[0]["value"] == 5


def test_auth_warn_zero_only_disables_the_alert_not_bucket_counting() -> None:
    metrics = base_metrics()
    metrics["auth"].update({"throttled_email_buckets": 2, "throttled_ip_buckets": 3})
    assert alerts(metrics, OpsPolicy(auth_attacks_warn=0)) == []

    found = alerts(metrics, OpsPolicy(auth_attacks_warn=1))
    assert [alert["code"] for alert in found] == ["AUTH_THROTTLE_HOT"]
    assert found[0]["value"] == 5


def test_budget_alerts_warn_then_critical() -> None:
    metrics = base_metrics()
    metrics["cost"]["global_budget_microunits"] = 10000
    metrics["cost"]["budget_used_ratio"] = 0.85
    found = alerts(metrics)
    assert [alert["code"] for alert in found] == ["GLOBAL_BUDGET_NEAR"]

    metrics["cost"]["budget_used_ratio"] = 1.0
    found = alerts(metrics)
    assert [alert["code"] for alert in found] == ["GLOBAL_BUDGET_EXHAUSTED"]
    assert found[0]["severity"] == "critical"
