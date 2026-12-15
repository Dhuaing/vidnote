"""Real-PostgreSQL acceptance for operational metrics and alerts (T4.4)."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from vidnote.adapters.db import (
    UserRepository,
    WorkspaceRepository,
    create_schema,
    make_postgres_engine,
)
from vidnote.adapters.db.core import analysis_jobs, auth_throttle, media_objects, usage_ledger
from vidnote.auth import AuthService, AuthSettings
from vidnote.ops import OpsPolicy, OpsService, ops_policy_from_environment
from vidnote.web import create_app, main as web_main

ORIGIN = "http://127.0.0.1:8001"
SECRET = "ops-secret-key-0123456789-abcdefghijkl"
TOKEN = "ops-token-0123456789-abcdef"


def _schema_builder(tmp_path, monkeypatch):
    url = os.environ.get("VIDNOTE_TEST_PG_URL")
    if not url:
        pytest.skip("set VIDNOTE_TEST_PG_URL to run ops monitoring tests")
    created: list[tuple[object, object, str]] = []

    def create(*, scenario: bool = True, token: bool = True):
        name = "ops_test_" + uuid4().hex
        admin = make_postgres_engine(url)
        with admin.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{name}"'))
        engine = make_postgres_engine(url, connect_args={"options": f"-csearch_path={name}"})
        created.append((engine, admin, name))
        create_schema(engine)

        monkeypatch.setenv("VIDNOTE_GLOBAL_BUDGET_MICROUNITS", "10000")
        monkeypatch.setenv("VIDNOTE_ASR_COST_MICROUNITS_PER_MINUTE", "100")
        if token:
            monkeypatch.setenv("VIDNOTE_OPS_TOKEN", TOKEN)
        else:
            monkeypatch.delenv("VIDNOTE_OPS_TOKEN", raising=False)

        now = datetime.now(timezone.utc)
        owner = UserRepository(engine).create(
            email=f"ops-owner-{uuid4().hex[:8]}@example.com", password_hash="disabled"
        )
        workspace = WorkspaceRepository(engine).create(
            owner_user_id=owner["id"], name="ops"
        )

        def job(job_id, status, *, stage="queued", attempts=0, created_at=None,
                updated_at=None, lease_until=None, error_code=None):
            stamp = created_at or now
            with engine.begin() as conn:
                conn.execute(analysis_jobs.insert().values(
                    id=job_id, workspace_id=workspace["id"], created_by=owner["id"],
                    source_type="upload", status=status, stage=stage, progress={},
                    idempotency_key=f"idem-{uuid4().hex}", quota_reserved=0,
                    attempts=attempts, lease_until=lease_until, heartbeat_at=None,
                    error_code=error_code, created_at=stamp, updated_at=updated_at or stamp,
                ))

        job_ids: dict[str, str] = {}
        if scenario:
            job_ids["queued_old"] = str(uuid4())
            job(job_ids["queued_old"], "queued", created_at=now - timedelta(seconds=1200))
            job_ids["queued_new"] = str(uuid4())
            job(job_ids["queued_new"], "queued", created_at=now - timedelta(seconds=10))
            job_ids["running"] = str(uuid4())
            job(job_ids["running"], "running", stage="extract", attempts=1,
                created_at=now - timedelta(seconds=600),
                lease_until=now - timedelta(seconds=300))
            job_ids["retrying"] = str(uuid4())
            job(job_ids["retrying"], "retrying", attempts=1,
                created_at=now - timedelta(seconds=500),
                lease_until=now - timedelta(seconds=60))
            job_ids["exhausted"] = str(uuid4())
            job(job_ids["exhausted"], "failed", attempts=3,
                created_at=now - timedelta(seconds=7200),
                updated_at=now - timedelta(seconds=3600),
                error_code="ATTEMPTS_EXHAUSTED")
            job_ids["deleting"] = str(uuid4())
            job(job_ids["deleting"], "cancelled", stage="deleting",
                created_at=now - timedelta(seconds=8000),
                updated_at=now - timedelta(seconds=7200))

            with engine.begin() as conn:
                conn.execute(media_objects.insert().values(
                    id=str(uuid4()), workspace_id=workspace["id"],
                    job_id=job_ids["queued_old"],
                    object_key=f"media/{uuid4().hex}.mp4", media_type="video/mp4",
                    size_bytes=1024, expires_at=now - timedelta(seconds=4000),
                    deleted_at=None, created_at=now - timedelta(seconds=9000),
                ))
                conn.execute(usage_ledger.insert().values(
                    id=str(uuid4()), workspace_id=workspace["id"],
                    job_id=job_ids["queued_old"], usage_kind="media", provider="platform",
                    model="cpu", input_tokens=0, cached_tokens=0, output_tokens=0,
                    amount_microunits=None, state="settled", billed_quantity=120,
                    billed_unit="second", request_key="quota:settled",
                    created_at=now,
                ))
                conn.execute(usage_ledger.insert().values(
                    id=str(uuid4()), workspace_id=workspace["id"],
                    job_id=job_ids["retrying"], usage_kind="media", provider="platform",
                    model="cpu", input_tokens=0, cached_tokens=0, output_tokens=0,
                    amount_microunits=None, state="reserved", billed_quantity=60,
                    billed_unit="second", request_key="quota:reserved",
                    created_at=now,
                ))
                for model, cost, tokens in (
                    ("deepseek-flash", 3000, 1000),
                    ("deepseek-flash", 2000, 800),
                    ("other-model", 1000, 400),
                ):
                    conn.execute(usage_ledger.insert().values(
                        id=str(uuid4()), workspace_id=workspace["id"],
                        job_id=job_ids["queued_old"], usage_kind="llm",
                        provider="platform", model=model,
                        input_tokens=tokens, cached_tokens=0, output_tokens=100,
                        amount_microunits=cost, state="settled",
                        billed_quantity=None, billed_unit=None,
                        request_key=f"llm:{uuid4()}", created_at=now,
                    ))
                for bucket, attempts, window in (
                    ("login:email:attacker@example.com", 6, now - timedelta(seconds=60)),
                    ("login:ip:203.0.113.9", 30, now - timedelta(seconds=120)),
                    ("login:email:old@example.com", 99, now - timedelta(hours=3)),
                    ("login:email:small@example.com", 2, now - timedelta(seconds=30)),
                ):
                    conn.execute(auth_throttle.insert().values(
                        bucket=bucket, window_start=window, attempts=attempts))
        else:
            job_ids["queued_old"] = str(uuid4())
            job(job_ids["queued_old"], "queued")

        service = AuthService(engine, AuthSettings(secret_key=SECRET, dev_tokens=True))
        app = create_app(
            engine, workspace_id=workspace["id"], media_root=tmp_path / name,
            cleanup_interval=0, hosted_auth=service,
        )
        client = TestClient(app, base_url=ORIGIN)
        return {
            "engine": engine, "client": client, "now": now,
            "workspace_id": workspace["id"], "owner_email": owner["email"],
            "job_ids": job_ids, "schema": name, "table": f"{name}",
        }

    yield create

    for engine, admin, name in created:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{name}" CASCADE'))
        admin.dispose()


@pytest.fixture
def ops_spaces(tmp_path, monkeypatch):
    yield from _schema_builder(tmp_path, monkeypatch)


def _policy(**overrides) -> OpsPolicy:
    values = dict(global_budget_microunits=10000, asr_cost_microunits_per_minute=100)
    values.update(overrides)
    return OpsPolicy(**values)


def test_metrics_aggregate_backlog_leases_media_cost_and_auth(ops_spaces):
    space = ops_spaces()
    report = OpsService(space["engine"], _policy()).report(now=space["now"])
    metrics = report["metrics"]

    jobs = metrics["jobs"]
    assert jobs["queued"] == 2
    assert jobs["running"] == 1
    assert jobs["retrying"] == 1
    assert jobs["retrying_due"] == 1
    assert jobs["oldest_queued_age_seconds"] == 1200
    assert jobs["expired_leases"] == 1
    assert jobs["oldest_expired_lease_seconds"] == 300
    assert jobs["failed_attempts_exhausted_24h"] == 1

    media = metrics["media"]
    assert media["pending_deletions"] == 1
    assert media["oldest_pending_delete_seconds"] == 7200
    assert media["overdue_objects"] == 1
    assert media["oldest_overdue_seconds"] == 4000

    cost = metrics["cost"]
    assert cost["month"] == space["now"].date().replace(day=1).isoformat()
    assert cost["asr"] == {
        "settled_minutes": 2.0, "reserved_minutes": 1.0,
        "cost_microunits": 200,          # legacy row without a recorded amount
        "recorded_cost_microunits": 0, "unpriced_legacy_minutes": 2.0,
        "legacy_estimate_microunits": 200,
    }
    assert cost["llm"]["calls"] == 3
    assert cost["llm"]["cost_microunits"] == 6000
    assert cost["llm"]["by_model"][0] == {
        "model": "deepseek-flash", "calls": 2, "tokens": 2000, "cost_microunits": 5000,
    }
    assert cost["budget_used_ratio"] == 0.6

    auth = metrics["auth"]
    assert auth["active_buckets"] == 3  # the 3h-old bucket is outside the window
    assert auth["throttled_email_buckets"] == 1
    assert auth["throttled_ip_buckets"] == 1
    assert auth["max_attempts"] == 30

    codes = {alert["code"] for alert in report["alerts"]}
    assert codes == {"OLDEST_JOB_STALE", "EXPIRED_LEASES", "MEDIA_DELETION_LAGGING"}
    assert report["status"] == "critical"
    assert report["healthy"] is False


def test_cost_split_without_asr_price_reports_zero_estimate(ops_spaces):
    space = ops_spaces()
    report = OpsService(space["engine"], _policy(asr_cost_microunits_per_minute=0)).report(
        now=space["now"]
    )
    asr = report["metrics"]["cost"]["asr"]
    assert asr["settled_minutes"] == 2.0
    # No recorded amount and a 0 unit price: legacy rows estimate to 0, not null.
    assert asr["unpriced_legacy_minutes"] == 2.0
    assert asr["legacy_estimate_microunits"] == 0
    assert asr["cost_microunits"] == 0


def test_asr_cost_prefers_recorded_ledger_amount(ops_spaces):
    space = ops_spaces(scenario=False)
    job_id = space["job_ids"]["queued_old"]
    with space["engine"].begin() as conn:
        conn.execute(usage_ledger.insert().values(
            id=str(uuid4()), workspace_id=space["workspace_id"], job_id=job_id,
            usage_kind="media", provider="platform", model="cloud",
            input_tokens=0, cached_tokens=0, output_tokens=0,
            amount_microunits=4_400, state="settled", billed_quantity=120,
            billed_unit="second", request_key=f"quota:{uuid4()}", created_at=space["now"],
        ))

    report = OpsService(space["engine"], _policy()).report(now=space["now"])
    asr = report["metrics"]["cost"]["asr"]
    # Recorded cloud cost wins over minutes × configured price (100/min).
    assert asr["recorded_cost_microunits"] == 4_400
    assert asr["legacy_estimate_microunits"] == 0
    assert asr["unpriced_legacy_minutes"] == 0.0
    assert asr["cost_microunits"] == 4_400


def test_auth_hotness_uses_login_limits_not_the_alert_threshold(ops_spaces):
    space = ops_spaces()
    report = OpsService(space["engine"], _policy(auth_attacks_warn=0)).report(now=space["now"])
    auth = report["metrics"]["auth"]
    # email 6 >= 5 and ip 30 >= 20 are hot; the attempts=2 email bucket is not.
    assert auth["throttled_email_buckets"] == 1
    assert auth["throttled_ip_buckets"] == 1
    assert "AUTH_THROTTLE_HOT" not in {alert["code"] for alert in report["alerts"]}

    report = OpsService(space["engine"], _policy(auth_attacks_warn=1)).report(now=space["now"])
    assert report["metrics"]["auth"]["throttled_email_buckets"] == 1
    assert "AUTH_THROTTLE_HOT" in {alert["code"] for alert in report["alerts"]}


def test_ops_endpoint_requires_token_and_never_leaks_identity(ops_spaces):
    space = ops_spaces()
    client = space["client"]

    anonymous = client.get("/api/ops/status")
    assert anonymous.status_code == 401
    assert anonymous.json()["error"]["code"] == "OPS_UNAUTHORIZED"
    assert client.get("/api/ops/status", headers={"X-Ops-Token": "wrong-token-0123456789"}).status_code == 401

    response = client.get("/api/ops/status", headers={"X-Ops-Token": TOKEN})
    assert response.status_code == 503  # critical alerts are reflected in the status code
    body = response.json()
    assert body["status"] == "critical"
    assert body["metrics"]["jobs"]["queued"] == 2
    payload = response.text
    assert space["owner_email"] not in payload
    assert space["workspace_id"] not in payload
    assert "object_key" not in payload
    assert "quota:settled" not in payload


def test_ops_endpoint_is_disabled_without_a_token(ops_spaces):
    space = ops_spaces(token=False)
    response = space["client"].get("/api/ops/status", headers={"X-Ops-Token": TOKEN})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


def test_ops_endpoint_returns_200_when_healthy(ops_spaces):
    space = ops_spaces(scenario=False)
    response = space["client"].get("/api/ops/status", headers={"X-Ops-Token": TOKEN})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["alerts"] == []
    assert body["metrics"]["jobs"]["queued"] == 1
    assert body["metrics"]["jobs"]["expired_leases"] == 0


def test_ops_cli_prints_json_and_exits_nonzero_on_alerts(ops_spaces, monkeypatch, capsys):
    from sqlalchemy.engine import make_url

    space = ops_spaces()
    base = make_url(os.environ["VIDNOTE_TEST_PG_URL"])
    url = base.set(query={**base.query, "options": f"-csearch_path={space['schema']}"})
    monkeypatch.setenv("VIDNOTE_DATABASE_URL", url.render_as_string(hide_password=False))

    code = web_main(["--ops"])
    captured = capsys.readouterr().out
    report = json.loads(captured)
    assert code == 3
    assert report["metrics"]["jobs"]["queued"] == 2
    assert {alert["code"] for alert in report["alerts"]} == {
        "OLDEST_JOB_STALE", "EXPIRED_LEASES", "MEDIA_DELETION_LAGGING",
    }


def test_ops_policy_from_environment_drives_thresholds(ops_spaces, monkeypatch):
    space = ops_spaces()
    monkeypatch.setenv("VIDNOTE_OPS_BACKLOG_WARN", "1")
    monkeypatch.setenv("VIDNOTE_OPS_AUTH_ATTACKS_WARN", "1")
    report = OpsService(space["engine"], ops_policy_from_environment()).report(now=space["now"])
    codes = {alert["code"] for alert in report["alerts"]}
    assert "BACKLOG_HIGH" in codes
    assert "AUTH_THROTTLE_HOT" in codes
