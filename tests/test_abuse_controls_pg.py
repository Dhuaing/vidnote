"""Real-PostgreSQL acceptance for hosted abuse/cost controls (T4.3).

Covers the runtime pause switch, configurable active-job slots, daily/monthly
hard caps, over-limit payloads, multi-use invite quotas and the worker gate.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select, update

from vidnote.abuse import AbuseGuard, AbusePolicy, abuse_from_environment
from vidnote.adapters.db import (
    JobRepository,
    UserRepository,
    WorkspaceRepository,
    create_schema,
    make_postgres_engine,
)
from vidnote.adapters.db.core import analysis_jobs, job_admissions, media_objects, service_flags, usage_ledger
from vidnote.auth import AuthService, AuthSettings
from vidnote.auth import InvalidInvite
from vidnote.quota import QuotaPolicy, QuotaService
from vidnote.usage import UsageLedgerService, UsagePolicy
from vidnote.web import create_app
from vidnote.worker import PauseAwareStore

ORIGIN = "http://127.0.0.1:8001"
SECRET = "abuse-secret-key-0123456789-abcdefghij"
VIDEO = b"\x00\x00\x00\x18ftypisom" + b"x" * 40
PASSWORD = "correct-horse-1"

ABUSE_ENV = (
    "VIDNOTE_MAX_ACTIVE_JOBS",
    "VIDNOTE_DAILY_JOB_LIMIT",
    "VIDNOTE_MONTHLY_JOB_LIMIT",
    "VIDNOTE_DAILY_MEDIA_MINUTES",
    "VIDNOTE_SUBMISSIONS_PAUSED",
    "VIDNOTE_PAUSE_MESSAGE",
    "VIDNOTE_QUOTA_ENABLED",
    "VIDNOTE_QUOTA_MONTHLY_MINUTES",
    "VIDNOTE_QUOTA_RESERVE_MINUTES",
)


@pytest.fixture
def spaces(tmp_path, monkeypatch):
    """Builder for isolated hosted spaces; every call creates a fresh schema."""

    url = os.environ.get("VIDNOTE_TEST_PG_URL")
    if not url:
        pytest.skip("set VIDNOTE_TEST_PG_URL to run abuse control tests")
    created: list[tuple[object, object, str]] = []

    def build(**env):
        for key in ABUSE_ENV:
            monkeypatch.delenv(key, raising=False)
        for key, value in {
            "VIDNOTE_QUOTA_ENABLED": "1",
            "VIDNOTE_QUOTA_MONTHLY_MINUTES": "120",
            "VIDNOTE_QUOTA_RESERVE_MINUTES": "1",
            **env,
        }.items():
            monkeypatch.setenv(key, str(value))

        name = "abuse_test_" + uuid4().hex
        admin = make_postgres_engine(url)
        with admin.begin() as conn:
            from sqlalchemy import text

            conn.execute(text(f'CREATE SCHEMA "{name}"'))
        engine = make_postgres_engine(url, connect_args={"options": f"-csearch_path={name}"})
        created.append((engine, admin, name))
        create_schema(engine)
        bootstrap_owner = UserRepository(engine).create(
            email=f"bootstrap-{uuid4().hex[:8]}@example.invalid", password_hash="disabled"
        )
        bootstrap = WorkspaceRepository(engine).create(
            owner_user_id=bootstrap_owner["id"], name="bootstrap"
        )
        service = AuthService(engine, AuthSettings(secret_key=SECRET, dev_tokens=True))
        app = create_app(
            engine,
            workspace_id=bootstrap["id"],
            media_root=tmp_path / name,
            cleanup_interval=0,
            hosted_auth=service,
        )
        client = TestClient(app, base_url=ORIGIN)
        code = service.create_invite()
        email = f"abuse-{uuid4().hex[:8]}@example.com"
        # Create the fixture account directly so a space can start in paused mode;
        # the HTTP registration gate is exercised on its own in the pause test.
        service.register(invite_code=code, email=email, password=PASSWORD)
        assert client.post(
            "/api/auth/login",
            json={"email": email, "password": PASSWORD},
            headers={"Origin": ORIGIN},
        ).status_code == 200
        session = client.get("/api/session").json()
        return {
            "client": client,
            "engine": engine,
            "service": service,
            "workspace_id": session["workspace"]["id"],
            "user_id": session["user"]["id"],
            "guard": abuse_from_environment(engine),
            "schema": name,
            "app": app,
        }

    yield build

    for engine, admin, name in created:
        engine.dispose()
        with admin.begin() as conn:
            from sqlalchemy import text

            conn.execute(text(f'DROP SCHEMA "{name}" CASCADE'))
        admin.dispose()


def headers(client):
    csrf = client.get("/api/session").json()["csrf_token"]
    return {"Origin": ORIGIN, "X-CSRF-Token": csrf}


def upload(space, key=None):
    client = space["client"]
    return client.post(
        "/api/uploads",
        content=VIDEO,
        headers={
            **headers(client),
            "Content-Type": "video/mp4",
            "X-File-Extension": "mp4",
            "Idempotency-Key": key or str(uuid4()),
        },
    )


def register(client, service, *, email=None, code=None):
    return client.post(
        "/api/auth/register",
        json={
            "invite_code": code if code is not None else service.create_invite(),
            "email": email or f"new-{uuid4().hex[:8]}@example.com",
            "password": PASSWORD,
        },
        headers={"Origin": ORIGIN},
    )


# --------------------------------------------------------------- pause switch
def test_pause_blocks_uploads_and_registration_then_resumes(spaces):
    space = spaces()
    client = space["client"]

    first = upload(space)
    assert first.status_code == 202, first.text
    assert client.post(f"/api/jobs/{first.json()['id']}/cancel", headers=headers(client)).status_code == 200

    assert space["guard"].set_paused(True, actor="test") is True

    blocked = upload(space)
    assert blocked.status_code == 503
    assert blocked.json()["error"] == {
        "code": "SERVICE_PAUSED",
        "message": "站点已暂停接收新任务，请稍后再试",
        "details": {"paused": True},
    }
    assert register(client, space["service"]).status_code == 503
    assert client.get("/api/session").json()["capabilities"]["submissions_paused"] is True

    assert space["guard"].set_paused(False, actor="test") is False
    assert upload(space).status_code == 202
    assert register(client, space["service"]).status_code == 201
    assert client.get("/api/session").json()["capabilities"]["submissions_paused"] is False


def test_pause_flag_is_shared_between_processes_and_env_overrides_it(spaces):
    space = spaces()
    space["guard"].set_paused(True, actor="ops")
    # A new guard instance (as used by a worker process) observes the same switch.
    assert abuse_from_environment(space["engine"]).paused() is True
    with space["engine"].connect() as conn:
        assert conn.execute(
            select(service_flags.c.value).where(service_flags.c.key == "submissions_paused")
        ).scalar_one() is True

    ignored = spaces(VIDNOTE_SUBMISSIONS_PAUSED="1")
    # Env emergency override stays effective even after the database flag is cleared.
    ignored["guard"].set_paused(False, actor="ops")
    assert ignored["guard"].paused() is True
    assert upload(ignored).status_code == 503
    assert register(ignored["client"], ignored["service"]).status_code == 503


# ----------------------------------------------------------- concurrency slots
def test_active_job_limit_is_configurable_and_cancel_frees_a_slot(spaces):
    space = spaces(VIDNOTE_MAX_ACTIVE_JOBS="2")
    client = space["client"]

    first = upload(space)
    second = upload(space)
    assert (first.status_code, second.status_code) == (202, 202)

    busy = upload(space)
    assert busy.status_code == 429
    assert busy.json()["error"]["code"] == "ACTIVE_JOB_LIMIT_EXCEEDED"
    assert busy.json()["error"]["details"] == {"limit": 2, "active": 2}

    assert client.post(f"/api/jobs/{first.json()['id']}/cancel", headers=headers(client)).status_code == 200
    assert upload(space).status_code == 202


def test_default_slot_limit_is_one(spaces):
    space = spaces()
    assert upload(space).status_code == 202
    busy = upload(space)
    assert busy.status_code == 429
    assert busy.json()["error"]["details"] == {"limit": 1, "active": 1}


# ------------------------------------------------------------ daily/monthly caps
def test_daily_job_cap_reports_reset_time(spaces):
    space = spaces(VIDNOTE_DAILY_JOB_LIMIT="1", VIDNOTE_MAX_ACTIVE_JOBS="2")
    assert upload(space).status_code == 202

    blocked = upload(space)
    assert blocked.status_code == 429
    error = blocked.json()["error"]
    assert error["code"] == "DAILY_JOB_LIMIT_EXCEEDED"
    assert error["details"]["limit"] == 1
    assert error["details"]["used"] == 1
    assert error["details"]["resets_at"].endswith("T00:00:00+00:00")

    usage = space["client"].get("/api/usage").json()
    assert usage["daily"]["used_jobs"] == 1
    assert usage["daily"]["limit_jobs"] == 1


def test_monthly_job_cap(spaces):
    space = spaces(VIDNOTE_MONTHLY_JOB_LIMIT="1", VIDNOTE_MAX_ACTIVE_JOBS="2")
    assert upload(space).status_code == 202
    blocked = upload(space)
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "MONTHLY_JOB_LIMIT_EXCEEDED"
    assert blocked.json()["error"]["details"]["limit"] == 1
    assert space["client"].get("/api/usage").json()["monthly_jobs"]["used"] == 1


def test_daily_media_minutes_cap(spaces):
    space = spaces(VIDNOTE_DAILY_MEDIA_MINUTES="1", VIDNOTE_MAX_ACTIVE_JOBS="2")
    assert upload(space).status_code == 202  # reserves 60s against a 60s daily cap

    blocked = upload(space)
    assert blocked.status_code == 429
    error = blocked.json()["error"]
    assert error["code"] == "DAILY_MEDIA_LIMIT_EXCEEDED"
    assert error["details"]["limit_minutes"] == 1
    assert error["details"]["used_minutes"] == 1.0
    assert error["details"]["remaining_minutes"] == 0.0

    usage = space["client"].get("/api/usage").json()
    assert usage["daily"]["used_minutes"] == 1.0
    assert usage["daily"]["remaining_minutes"] == 0.0


def test_monthly_quota_rejection_carries_details(spaces):
    # One slot: a 1-minute month only fits a single 1-minute reservation.
    space = spaces(VIDNOTE_QUOTA_MONTHLY_MINUTES="1", VIDNOTE_QUOTA_RESERVE_MINUTES="1")
    assert upload(space).status_code == 202
    blocked = upload(space)
    assert blocked.status_code == 429
    error = blocked.json()["error"]
    assert error["code"] == "QUOTA_EXCEEDED"
    assert error["details"]["limit_minutes"] == 1
    assert error["details"]["remaining_minutes"] == 0.0
    assert error["details"]["resets_at"].endswith("T00:00:00+00:00")


# -------------------------------------------------------------- invite quotas
def test_multi_use_invite_code_allows_exactly_max_uses(spaces):
    space = spaces()
    client, service = space["client"], space["service"]
    code = service.create_invite(max_uses=2)
    assert register(client, service, code=code).status_code == 201
    assert register(client, service, code=code).status_code == 201
    exhausted = register(client, service, code=code)
    assert exhausted.status_code == 400
    assert exhausted.json()["error"]["code"] == "INVALID_INVITE"


def test_single_use_invite_is_still_the_default(spaces):
    space = spaces()
    client, service = space["client"], space["service"]
    code = service.create_invite()
    assert register(client, service, code=code).status_code == 201
    assert register(client, service, code=code).status_code == 400


def test_invite_uses_are_visible_and_bounded(spaces):
    space = spaces()
    repo = space["service"].invites
    with pytest.raises(ValueError, match="max_uses"):
        repo.create(code_hash=b"0" * 32, max_uses=0)


# --------------------------------------------------------- usage / schema view
def test_usage_and_session_expose_limits_and_state(spaces):
    space = spaces(VIDNOTE_MAX_ACTIVE_JOBS="2", VIDNOTE_DAILY_JOB_LIMIT="3", VIDNOTE_DAILY_MEDIA_MINUTES="10")
    usage = space["client"].get("/api/usage").json()
    assert usage["submissions_paused"] is False
    assert usage["active_jobs"] == {"limit": 2, "active": 0}
    assert usage["daily"]["limit_jobs"] == 3
    assert usage["daily"]["limit_minutes"] == 10
    assert usage["daily"]["remaining_minutes"] == 10.0
    assert usage["monthly_jobs"] == {"limit": 0, "used": 0}
    assert usage["resets_at"].endswith("+00:00")
    assert space["client"].get("/api/session").json()["capabilities"]["submissions_paused"] is False


def test_schema_replaces_active_unique_index_and_adds_flags(spaces):
    space = spaces()
    inspector = inspect(space["engine"])
    assert "service_flags" in inspector.get_table_names()
    indexes = {item["name"] for item in inspector.get_indexes("analysis_jobs")}
    assert "idx_jobs_active_owner" in indexes
    assert "uq_jobs_one_active_per_owner" not in indexes
    invite_columns = {column["name"] for column in inspector.get_columns("invite_codes")}
    assert {"max_uses", "uses"} <= invite_columns


# ---------------------------------------------------------------- worker gate
def test_worker_stops_claiming_while_paused(spaces):
    space = spaces()
    assert upload(space).status_code == 202
    store = PauseAwareStore(JobRepository(space["engine"]), space["guard"])
    lease = datetime.now(timezone.utc) + timedelta(seconds=60)

    space["guard"].set_paused(True, actor="test")
    assert store.claim_next(lease_until=lease) is None
    with space["engine"].connect() as conn:
        assert conn.execute(select(analysis_jobs.c.status)).scalar_one() == "queued"

    space["guard"].set_paused(False, actor="test")
    claimed = store.claim_next(lease_until=lease)
    assert claimed is not None and claimed["status"] == "running"


def test_pause_does_not_release_existing_reservations(spaces):
    space = spaces()
    job_id = upload(space).json()["id"]
    with space["engine"].begin() as conn:
        conn.execute(update(analysis_jobs).where(analysis_jobs.c.id == job_id)
                     .values(status="running"))
    space["guard"].set_paused(True, actor="test")
    usage = space["client"].get("/api/usage").json()
    assert usage["active_jobs"]["active"] == 1
    assert usage["used_minutes"] == 1.0  # the reservation is still held


# ------------------------------------- deletion must never refund caps/budget
def test_deleting_a_settled_job_does_not_refund_quota(spaces):
    space = spaces(
        VIDNOTE_QUOTA_MONTHLY_MINUTES="1",
        VIDNOTE_QUOTA_RESERVE_MINUTES="1",
    )
    client = space["client"]
    job_id = upload(space).json()["id"]
    QuotaService(space["engine"], QuotaPolicy(monthly_minutes=1, reserve_minutes=1)).settle_job(
        workspace_id=space["workspace_id"], job_id=job_id,
        status="succeeded", media_seconds=60,
    )

    assert client.delete(f"/api/jobs/{job_id}", headers=headers(client)).status_code == 204

    usage = client.get("/api/usage").json()
    assert usage["used_minutes"] == 1.0  # deleting the note does not refund it
    with space["engine"].connect() as conn:
        row = conn.execute(
            select(usage_ledger).where(usage_ledger.c.request_key == f"quota:{job_id}")
        ).mappings().one()
    assert row["job_id"] is None and row["state"] == "settled" and row["billed_quantity"] == 60

    blocked = upload(space)
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "QUOTA_EXCEEDED"


def test_deleting_a_job_does_not_reset_daily_job_limit(spaces):
    space = spaces(VIDNOTE_DAILY_JOB_LIMIT="1", VIDNOTE_MAX_ACTIVE_JOBS="2")
    client = space["client"]
    job_id = upload(space).json()["id"]
    assert client.delete(f"/api/jobs/{job_id}", headers=headers(client)).status_code == 204

    with space["engine"].connect() as conn:
        admissions = conn.execute(select(job_admissions)).mappings().all()
    assert len(admissions) == 1
    assert admissions[0]["job_id"] is None  # task gone, admission history kept

    blocked = upload(space)
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "DAILY_JOB_LIMIT_EXCEEDED"


def test_deleting_a_job_does_not_reset_site_budget(spaces):
    space = spaces(VIDNOTE_GLOBAL_BUDGET_MICROUNITS="1000", VIDNOTE_MAX_ACTIVE_JOBS="2")
    client = space["client"]
    job_id = upload(space).json()["id"]
    UsageLedgerService(
        space["engine"], UsagePolicy(global_budget_microunits=1000)
    ).record_llm(
        workspace_id=space["workspace_id"], job_id=job_id, provider="p", model="m",
        purpose="video", record={"cost_microunits": 1000},
    )

    assert client.delete(f"/api/jobs/{job_id}", headers=headers(client)).status_code == 204

    service = UsageLedgerService(
        space["engine"], UsagePolicy(global_budget_microunits=1000)
    )
    assert service.global_spend() == 1000
    blocked = upload(space)
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "GLOBAL_BUDGET_EXHAUSTED"


# ------------------------------------------ daily media cap vs monthly reserve
def test_daily_media_cap_is_clamped_against_default_reserve(spaces):
    space = spaces(
        VIDNOTE_DAILY_MEDIA_MINUTES="60",
        VIDNOTE_QUOTA_MONTHLY_MINUTES="600",
        VIDNOTE_QUOTA_RESERVE_MINUTES="120",
        VIDNOTE_MAX_ACTIVE_JOBS="2",
    )
    # Previously 0 + 120min reserve > 60min daily cap rejected every upload.
    assert upload(space).status_code == 202
    blocked = upload(space)
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "DAILY_MEDIA_LIMIT_EXCEEDED"


def test_incoherent_slot_quota_configuration_fails_startup(spaces):
    with pytest.raises(ValueError, match="VIDNOTE_QUOTA_MONTHLY_MINUTES"):
        spaces(
            VIDNOTE_MAX_ACTIVE_JOBS="2",
            VIDNOTE_QUOTA_RESERVE_MINUTES="120",
            VIDNOTE_QUOTA_MONTHLY_MINUTES="120",
        )


# ------------------------------------- hosted cleanup must sweep all tenants
def test_hosted_cleanup_sweeps_non_bootstrap_workspaces(spaces):
    space = spaces(VIDNOTE_MAX_ACTIVE_JOBS="2")
    client = space["client"]
    job_id = upload(space).json()["id"]
    lease = datetime.now(timezone.utc) + timedelta(seconds=60)
    assert JobRepository(space["engine"]).claim_next(lease_until=lease) is not None

    # Deleting a running job leaves a tombstone protected by the stop grace.
    assert client.delete(f"/api/jobs/{job_id}", headers=headers(client)).status_code == 202
    with space["engine"].begin() as conn:
        conn.execute(
            update(analysis_jobs).where(analysis_jobs.c.id == job_id)
            .values(lease_until=datetime.now(timezone.utc) - timedelta(seconds=1))
        )

    # The bootstrap instance's sweep must find the user workspace, not just its own.
    space["app"].state.tasks.maintain_hosted()
    assert client.get(f"/api/jobs/{job_id}").status_code == 404
    with space["engine"].connect() as conn:
        assert conn.execute(
            select(media_objects).where(media_objects.c.job_id == job_id)
        ).first() is None


# -------------------------------------------------------------------- ops CLI
def test_cli_controls_pause_status_and_invite_quota(spaces, monkeypatch, capsys):
    from sqlalchemy.engine import make_url

    from vidnote.web import main as web_main

    space = spaces()
    base = make_url(os.environ["VIDNOTE_TEST_PG_URL"])
    url = base.set(query={**base.query, "options": f"-csearch_path={space['schema']}"})
    monkeypatch.setenv("VIDNOTE_DATABASE_URL", url.render_as_string(hide_password=False))
    monkeypatch.setenv("VIDNOTE_HOSTED_ACCOUNTS", "1")
    monkeypatch.setenv("VIDNOTE_SECRET_KEY", SECRET)

    assert web_main(["--pause"]) == 0
    assert "VIDNOTE_SUBMISSIONS_PAUSED=1" in capsys.readouterr().out
    assert space["guard"].paused() is True

    assert web_main(["--status"]) == 0
    status = capsys.readouterr().out
    assert "VIDNOTE_SUBMISSIONS_PAUSED=1" in status
    assert "VIDNOTE_MAX_ACTIVE_JOBS=1" in status
    assert "VIDNOTE_DAILY_MEDIA_MINUTES=0" in status

    assert web_main(["--resume"]) == 0
    assert "VIDNOTE_SUBMISSIONS_PAUSED=0" in capsys.readouterr().out
    assert space["guard"].paused() is False

    assert web_main(["--create-invite", "batch", "--invite-uses", "2"]) == 0
    created = capsys.readouterr().out
    assert "VIDNOTE_INVITE_USES=2" in created
    code = created.split("VIDNOTE_INVITE_CODE=")[1].splitlines()[0].strip()
    service = space["service"]
    for index in range(2):
        service.register(
            invite_code=code,
            email=f"cli-{index}-{uuid4().hex[:6]}@example.com",
            password=PASSWORD,
        )
    with pytest.raises(InvalidInvite):
        service.register(
            invite_code=code,
            email=f"cli-x-{uuid4().hex[:6]}@example.com",
            password=PASSWORD,
        )
