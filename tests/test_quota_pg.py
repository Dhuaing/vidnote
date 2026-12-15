"""Media-minute quota: reservation on upload, release on cancel, settlement, exhaustion."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text, update

from vidnote.adapters.db import (
    UserRepository,
    WorkspaceRepository,
    create_schema,
    make_postgres_engine,
)
from vidnote.adapters.db.core import analysis_jobs, usage_ledger
from vidnote.auth import AuthService, AuthSettings
from vidnote.web import create_app

ORIGIN = "http://127.0.0.1:8001"
SECRET = "quota-secret-key-0123456789-abcdefghij"
VIDEO = b"\x00\x00\x00\x18ftypisom" + b"x" * 40


@pytest.fixture
def space(tmp_path, monkeypatch):
    url = os.environ.get("VIDNOTE_TEST_PG_URL")
    if not url:
        pytest.skip("set VIDNOTE_TEST_PG_URL to run quota tests")
    monkeypatch.setenv("VIDNOTE_QUOTA_ENABLED", "1")
    monkeypatch.setenv("VIDNOTE_QUOTA_MONTHLY_MINUTES", "2")
    monkeypatch.setenv("VIDNOTE_QUOTA_RESERVE_MINUTES", "1")
    name = "quota_test_" + uuid4().hex
    admin = make_postgres_engine(url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{name}"'))
    engine = make_postgres_engine(url, connect_args={"options": f"-csearch_path={name}"})
    try:
        create_schema(engine)
        owner = UserRepository(engine).create(email="quota-owner@example.invalid", password_hash="!")
        bootstrap = WorkspaceRepository(engine).create(owner_user_id=owner["id"], name="bootstrap")
        service = AuthService(engine, AuthSettings(secret_key=SECRET, dev_tokens=True))
        app = create_app(engine, workspace_id=bootstrap["id"], media_root=tmp_path,
                         cleanup_interval=0, hosted_auth=service)
        client = TestClient(app, base_url=ORIGIN)
        code = service.create_invite()
        email = f"quota-{uuid4().hex[:6]}@example.com"
        assert client.post("/api/auth/register",
                           json={"invite_code": code, "email": email, "password": "correct-horse-1"},
                           headers={"Origin": ORIGIN}).status_code == 201
        assert client.post("/api/auth/login",
                           json={"email": email, "password": "correct-horse-1"},
                           headers={"Origin": ORIGIN}).status_code == 200
        session = client.get("/api/session").json()
        yield {"client": client, "engine": engine, "workspace_id": session["workspace"]["id"],
               "tmp": tmp_path}
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{name}" CASCADE'))
        admin.dispose()


def headers(client):
    csrf = client.get("/api/session").json()["csrf_token"]
    return {"Origin": ORIGIN, "X-CSRF-Token": csrf}


def upload(space):
    client = space["client"]
    return client.post(
        "/api/uploads",
        content=VIDEO,
        headers={**headers(client), "Content-Type": "video/mp4",
                 "X-File-Extension": "mp4", "Idempotency-Key": str(uuid4())},
    )


def ledger_row(space, job_id):
    with space["engine"].connect() as conn:
        return conn.execute(
            select(usage_ledger).where(usage_ledger.c.request_key == f"quota:{job_id}")
        ).mappings().one_or_none()


def test_upload_reserves_monthly_minutes(space):
    response = upload(space)
    assert response.status_code == 202, response.text
    job_id = response.json()["id"]

    with space["engine"].connect() as conn:
        job = conn.execute(select(analysis_jobs).where(analysis_jobs.c.id == job_id)).mappings().one()
    assert job["quota_reserved"] == 60

    row = ledger_row(space, job_id)
    assert row["state"] == "reserved"
    assert row["billed_quantity"] == 60
    assert row["billed_unit"] == "second"

    assert space["client"].get("/api/session").json()["capabilities"]["usage"] is True
    usage = space["client"].get("/api/usage").json()
    assert usage["limit_minutes"] == 2
    assert usage["used_minutes"] == 1.0
    assert usage["remaining_minutes"] == 1.0


def test_cancel_releases_the_reservation(space):
    job_id = upload(space).json()["id"]
    assert space["client"].post(f"/api/jobs/{job_id}/cancel", headers=headers(space["client"])).status_code == 200
    assert ledger_row(space, job_id)["state"] == "released"
    assert space["client"].get("/api/usage").json()["used_minutes"] == 0.0
    # The workspace can start another job immediately.
    assert upload(space).status_code == 202


def test_settlement_bills_measured_seconds(space):
    from vidnote.quota import QuotaService, QuotaPolicy

    job_id = upload(space).json()["id"]
    QuotaService(space["engine"], QuotaPolicy(monthly_minutes=2, reserve_minutes=1)).settle_job(
        workspace_id=space["workspace_id"], job_id=job_id, status="succeeded", media_seconds=90
    )
    row = ledger_row(space, job_id)
    assert row["state"] == "settled"
    assert row["billed_quantity"] == 90
    assert space["client"].get("/api/usage").json()["used_minutes"] == 1.5


def test_settlement_records_provider_and_real_cost(space):
    from vidnote.quota import QuotaService, QuotaPolicy

    job_id = upload(space).json()["id"]
    QuotaService(space["engine"], QuotaPolicy(monthly_minutes=2, reserve_minutes=1)).settle_job(
        workspace_id=space["workspace_id"], job_id=job_id, status="succeeded",
        media_seconds=60, provider="cloud", amount_microunits=13_200,
    )
    row = ledger_row(space, job_id)
    assert row["state"] == "settled"
    assert row["model"] == "cloud"
    assert row["amount_microunits"] == 13_200


def test_exhaustion_is_reported(space):
    job_id = upload(space).json()["id"]
    # Consume the whole monthly allowance by settling this job at the cap.
    with space["engine"].begin() as conn:
        conn.execute(update(usage_ledger)
                     .where(usage_ledger.c.request_key == f"quota:{job_id}")
                     .values(state="settled", billed_quantity=120))

    blocked = upload(space)
    assert blocked.status_code == 429, blocked.text
    assert blocked.json()["error"]["code"] == "QUOTA_EXCEEDED"
    assert space["client"].get("/api/usage").json()["remaining_minutes"] == 0.0


def test_selfhosted_mode_has_no_quota(space, monkeypatch):
    monkeypatch.delenv("VIDNOTE_QUOTA_ENABLED", raising=False)
    app = create_app(space["engine"], workspace_id=space["workspace_id"],
                     media_root=space["tmp"], cleanup_interval=0)
    client = TestClient(app, base_url=ORIGIN)
    assert client.get("/").status_code == 200
    csrf = client.get("/api/session").json()["csrf_token"]
    response = client.post("/api/uploads", content=VIDEO,
                           headers={"Origin": ORIGIN, "X-CSRF-Token": csrf,
                                    "Content-Type": "video/mp4", "X-File-Extension": "mp4",
                                    "Idempotency-Key": str(uuid4())})
    assert response.status_code in (202, 409)
    with space["engine"].connect() as conn:
        assert conn.execute(select(usage_ledger)).first() is None
