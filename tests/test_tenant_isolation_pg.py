"""Tenant isolation: jobs, files and results belong to the session workspace only."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from vidnote.adapters.db import (
    UserRepository,
    WorkspaceRepository,
    create_schema,
    make_postgres_engine,
)
from vidnote.adapters.db.core import analysis_jobs
from vidnote.adapters.db.job_artifacts import UploadArtifacts
from vidnote.auth import AuthService, AuthSettings
from vidnote.web import create_app

ORIGIN = "http://127.0.0.1:8001"
SECRET = "tenant-secret-key-0123456789-abcdefghij"
VIDEO = b"\x00\x00\x00\x18ftypisom" + b"x" * 40


@pytest.fixture
def tenants(tmp_path):
    url = os.environ.get("VIDNOTE_TEST_PG_URL")
    if not url:
        pytest.skip("set VIDNOTE_TEST_PG_URL to run tenant isolation tests")
    name = "tenant_test_" + uuid4().hex
    admin = make_postgres_engine(url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{name}"'))
    engine = make_postgres_engine(url, connect_args={"options": f"-csearch_path={name}"})
    try:
        create_schema(engine)
        owner = UserRepository(engine).create(email="tenant-owner@example.invalid", password_hash="!")
        ws = WorkspaceRepository(engine).create(owner_user_id=owner["id"], name="bootstrap")
        service = AuthService(
            engine,
            AuthSettings(secret_key=SECRET, dev_tokens=True, max_login_attempts=10),
        )
        app = create_app(
            engine, workspace_id=ws["id"], media_root=tmp_path,
            cleanup_interval=0, hosted_auth=service,
        )
        yield {"app": app, "engine": engine, "service": service}
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{name}" CASCADE'))
        admin.dispose()


def signup(tenants, email):
    code = tenants["service"].create_invite()
    client = TestClient(tenants["app"], base_url=ORIGIN)
    response = client.post(
        "/api/auth/register",
        json={"invite_code": code, "email": email, "password": "correct-horse-1"},
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 201, response.text
    login = client.post(
        "/api/auth/login",
        json={"email": email, "password": "correct-horse-1"},
        headers={"Origin": ORIGIN},
    )
    assert login.status_code == 200, login.text
    session = client.get("/api/session").json()
    return client, session


def auth_headers(client):
    csrf = client.get("/api/session").json()["csrf_token"]
    return {"Origin": ORIGIN, "X-CSRF-Token": csrf}


def upload_job(client):
    response = client.post(
        "/api/uploads",
        content=VIDEO,
        headers={
            **auth_headers(client),
            "Content-Type": "video/mp4",
            "X-File-Extension": "mp4",
            "Idempotency-Key": str(uuid4()),
        },
    )
    assert response.status_code == 202, response.text
    return response.json()["id"]


def test_each_user_gets_a_private_workspace(tenants):
    alice, alice_session = signup(tenants, f"alice-{uuid4().hex[:6]}@example.com")
    bob, bob_session = signup(tenants, f"bob-{uuid4().hex[:6]}@example.com")

    assert alice_session["workspace"]["id"] != bob_session["workspace"]["id"]
    assert alice_session["workspace"]["name"] == "我的学习空间"
    with tenants["engine"].connect() as conn:
        workspace = conn.execute(
            select(analysis_jobs.c.workspace_id).where(analysis_jobs.c.id.is_(None))
        ).first()
    assert workspace is None


def test_jobs_are_invisible_across_tenants(tenants):
    alice, _ = signup(tenants, f"alice-{uuid4().hex[:6]}@example.com")
    bob, _ = signup(tenants, f"bob-{uuid4().hex[:6]}@example.com")

    job_id = upload_job(alice)
    assert [j["id"] for j in alice.get("/api/jobs").json()["jobs"]] == [job_id]
    assert bob.get("/api/jobs").json()["jobs"] == []

    for path in (f"/api/jobs/{job_id}", f"/api/jobs/{job_id}/result",
                 f"/api/jobs/{job_id}/export"):
        response = bob.get(path)
        assert response.status_code == 404, (path, response.status_code)

    assert bob.post(f"/api/jobs/{job_id}/cancel", headers=auth_headers(bob)).status_code == 404
    assert bob.delete(f"/api/jobs/{job_id}", headers=auth_headers(bob)).status_code == 404

    assert alice.get(f"/api/jobs/{job_id}").status_code == 200
    assert alice.post(f"/api/jobs/{job_id}/cancel", headers=auth_headers(alice)).status_code == 200


def test_owner_cannot_be_injected_through_query_parameters(tenants):
    alice, alice_session = signup(tenants, f"alice-{uuid4().hex[:6]}@example.com")
    bob, bob_session = signup(tenants, f"bob-{uuid4().hex[:6]}@example.com")

    for key in ("workspace_id", "owner", "owner_user_id", "user_id", "created_by"):
        response = alice.get(f"/api/jobs?{key}={bob_session['workspace']['id']}")
        assert response.status_code == 400, key
        assert response.json()["error"]["code"] == "INVALID_PARAMETERS"


def test_worker_authorization_rereads_owner_from_database(tenants):
    alice, _ = signup(tenants, f"alice-{uuid4().hex[:6]}@example.com")
    job_id = upload_job(alice)
    with tenants["engine"].connect() as conn:
        job = conn.execute(
            select(analysis_jobs).where(analysis_jobs.c.id == job_id)
        ).mappings().one()
    artifacts = UploadArtifacts(tenants["engine"])
    assert artifacts.authorize(dict(job)) is True

    # Disabling the owner must invalidate any in-flight execution claim.
    UserRepository(tenants["engine"]).update_status(job["created_by"], "disabled")
    assert artifacts.authorize(dict(job)) is False
