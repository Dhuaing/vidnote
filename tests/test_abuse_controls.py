"""Offline contract tests for abuse policy, rejection payloads and the worker gate."""

from __future__ import annotations

import pytest

from vidnote.abuse import (
    AbusePolicy,
    ActiveJobLimitExceeded,
    AdmissionRejected,
    DailyJobLimitExceeded,
    DailyMediaLimitExceeded,
    DEFAULT_PAUSE_MESSAGE,
    MonthlyJobLimitExceeded,
    SubmissionsPaused,
    abuse_from_environment,
    ensure_policy_coherence,
    next_day_start,
    next_month_start,
    paused_from_environment,
)
from vidnote.worker import PauseAwareStore


class _PausedGuard:
    def __init__(self, paused: bool) -> None:
        self.value = paused

    def paused(self) -> bool:
        return self.value


class _FakeStore:
    def __init__(self) -> None:
        self.claims = 0

    def claim_next(self, **kwargs):
        self.claims += 1
        return {"id": "job-1", "workspace_id": "w1", "status": "queued"}

    def heartbeat(self, **kwargs):
        return {"ok": True}


def test_policy_rejects_invalid_slots_and_negative_limits() -> None:
    with pytest.raises(ValueError, match="max_active_jobs"):
        AbusePolicy(max_active_jobs=0)
    for field in ("daily_media_minutes", "daily_job_limit", "monthly_job_limit"):
        with pytest.raises(ValueError, match=field):
            AbusePolicy(**{field: -1})


def test_slot_quota_coherence() -> None:
    # Defaults: one slot × 120-minute reservation fits a 120-minute month.
    ensure_policy_coherence(monthly_minutes=120, reserve_minutes=120, max_active_jobs=1)
    ensure_policy_coherence(monthly_minutes=120, reserve_minutes=60, max_active_jobs=2)
    ensure_policy_coherence(monthly_minutes=None, reserve_minutes=5, max_active_jobs=9)

    with pytest.raises(ValueError, match="VIDNOTE_QUOTA_MONTHLY_MINUTES"):
        ensure_policy_coherence(monthly_minutes=120, reserve_minutes=120, max_active_jobs=2)
    with pytest.raises(ValueError, match="VIDNOTE_QUOTA_MONTHLY_MINUTES"):
        ensure_policy_coherence(monthly_minutes=600, reserve_minutes=400, max_active_jobs=2)


def test_environment_defaults_are_self_hosted_safe(monkeypatch) -> None:
    for key in ("VIDNOTE_MAX_ACTIVE_JOBS", "VIDNOTE_DAILY_JOB_LIMIT", "VIDNOTE_MONTHLY_JOB_LIMIT",
                "VIDNOTE_DAILY_MEDIA_MINUTES", "VIDNOTE_SUBMISSIONS_PAUSED", "VIDNOTE_PAUSE_MESSAGE"):
        monkeypatch.delenv(key, raising=False)
    guard = abuse_from_environment(object())
    assert guard.policy == AbusePolicy()
    assert guard.policy.max_active_jobs == 1
    assert guard.policy.daily_media_minutes == 0
    assert guard.policy.pause_message == DEFAULT_PAUSE_MESSAGE
    assert paused_from_environment() is False


def test_environment_values_are_parsed_and_invalid_numbers_fail_fast(monkeypatch) -> None:
    monkeypatch.setenv("VIDNOTE_MAX_ACTIVE_JOBS", "3")
    monkeypatch.setenv("VIDNOTE_DAILY_JOB_LIMIT", "5")
    monkeypatch.setenv("VIDNOTE_MONTHLY_JOB_LIMIT", "40")
    monkeypatch.setenv("VIDNOTE_DAILY_MEDIA_MINUTES", "15")
    monkeypatch.setenv("VIDNOTE_SUBMISSIONS_PAUSED", "yes")
    monkeypatch.setenv("VIDNOTE_PAUSE_MESSAGE", "维护中")
    guard = abuse_from_environment(object())
    assert guard.policy.max_active_jobs == 3
    assert guard.policy.daily_job_limit == 5
    assert guard.policy.monthly_job_limit == 40
    assert guard.policy.daily_media_minutes == 15
    assert guard.policy.submissions_paused is True
    assert guard.policy.pause_message == "维护中"

    monkeypatch.setenv("VIDNOTE_MAX_ACTIVE_JOBS", "lots")
    with pytest.raises(ValueError, match="VIDNOTE_MAX_ACTIVE_JOBS"):
        abuse_from_environment(object())


def test_rejections_expose_stable_codes_status_and_details() -> None:
    paused = SubmissionsPaused("暂停", details={"paused": True})
    assert isinstance(paused, AdmissionRejected)
    assert (paused.status, paused.code, paused.details) == (503, "SERVICE_PAUSED", {"paused": True})

    cases = [
        (ActiveJobLimitExceeded(details={"limit": 1, "active": 1}), 429, "ACTIVE_JOB_LIMIT_EXCEEDED"),
        (DailyJobLimitExceeded(details={"limit": 1}), 429, "DAILY_JOB_LIMIT_EXCEEDED"),
        (MonthlyJobLimitExceeded(details={"limit": 1}), 429, "MONTHLY_JOB_LIMIT_EXCEEDED"),
        (DailyMediaLimitExceeded(details={"limit_minutes": 1}), 429, "DAILY_MEDIA_LIMIT_EXCEEDED"),
    ]
    for error, status, code in cases:
        assert error.status == status
        assert error.code == code
        assert error.details


def test_reset_windows_are_stable_utc_boundaries() -> None:
    from datetime import datetime, timezone

    late = datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
    assert next_day_start(late).isoformat() == "2027-01-01T00:00:00+00:00"
    assert next_month_start(late).isoformat() == "2027-01-01T00:00:00+00:00"
    mid = datetime(2026, 12, 14, 8, 0, 0, tzinfo=timezone.utc)
    assert next_day_start(mid).isoformat() == "2026-12-15T00:00:00+00:00"
    assert next_month_start(mid).isoformat() == "2027-01-01T00:00:00+00:00"


def test_pause_aware_store_stops_claiming_and_delegates_otherwise() -> None:
    store = _FakeStore()
    gate = PauseAwareStore(store, _PausedGuard(True))
    assert gate.claim_next() is None
    assert store.claims == 0
    assert gate.heartbeat() == {"ok": True}  # everything else is delegated

    open_gate = PauseAwareStore(store, _PausedGuard(False))
    assert open_gate.claim_next()["id"] == "job-1"
    assert store.claims == 1
