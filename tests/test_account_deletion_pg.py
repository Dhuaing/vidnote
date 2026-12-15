"""Account deletion cascade and media TTL sweep (T3.5)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text, update

from vidnote.adapters.db import (
    UserRepository,
    WorkspaceRepository,
    create_schema,
    make_postgres_engine,
)
from vidnote.adapters.db.core import (
    analysis_jobs, auth_throttle, job_admissions, media_objects, sessions, usage_ledger,
    users, workspaces,
)
from vidnote.adapters.db.job_artifacts import UploadArtifacts
from vidnote.adapters.db.upload_tasks import UploadTasks
from vidnote.adapters.media.private_store import PrivateMediaStore
from vidnote.auth import AuthService, AuthSettings
from vidnote.web import create_app

ORIGIN = "http://127.0.0.1:8001"
SECRET = "delete-secret-key-0123456789-abcdefghij"
VIDEO = b"\x00\x00\x00\x18ftypisom" + b"x" * 40


@pytest.fixture
def space(tmp_path, monkeypatch):
    url = os.environ.get("VIDNOTE_TEST_PG_URL")
    if not url:
        pytest.skip("set VIDNOTE_TEST_PG_URL to run account deletion tests")
    monkeypatch.delenv("VIDNOTE_QUOTA_ENABLED", raising=False)
    name = "delete_test_" + uuid4().hex
    admin = make_postgres_engine(url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{name}"'))
    engine = make_postgres_engine(url, connect_args={"options": f"-csearch_path={name}"})
    try:
        create_schema(engine)
        owner = UserRepository(engine).create(email="delete-owner@example.invalid", password_hash="!")
        bootstrap = WorkspaceRepository(engine).create(owner_user_id=owner["id"], name="bootstrap")
        service = AuthService(engine, AuthSettings(secret_key=SECRET, dev_tokens=True))
        app = create_app(engine, workspace_id=bootstrap["id"], media_root=tmp_path,
                         cleanup_interval=0, hosted_auth=service)
        client = TestClient(app, base_url=ORIGIN)
        code = service.create_invite()
        email = f"delete-{uuid4().hex[:6]}@example.com"
        assert client.post("/api/auth/register",
                           json={"invite_code": code, "email": email, "password": "correct-horse-1"},
                           headers={"Origin": ORIGIN}).status_code == 201
        assert client.post("/api/auth/login",
                           json={"email": email, "password": "correct-horse-1"},
                           headers={"Origin": ORIGIN}).status_code == 200
        workspace_id = client.get("/api/session").json()["workspace"]["id"]
        yield {"client": client, "engine": engine, "email": email,
               "workspace_id": workspace_id, "tmp": tmp_path, "store": PrivateMediaStore(tmp_path)}
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{name}" CASCADE'))
        admin.dispose()


def csrf(client):
    return client.get("/api/session").json()["csrf_token"]


def upload(space):
    client = space["client"]
    response = client.post(
        "/api/uploads",
        content=VIDEO,
        headers={"Origin": ORIGIN, "X-CSRF-Token": csrf(client), "Content-Type": "video/mp4",
                 "X-File-Extension": "mp4", "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 202, response.text
    return response.json()["id"]


def test_account_deletion_requires_csrf_and_exact_email(space):
    client = space["client"]
    job_id = upload(space)

    no_csrf = client.request("DELETE", "/api/account", json={"confirm_email": space["email"]},
                             headers={"Origin": ORIGIN})
    assert no_csrf.status_code == 403
    assert no_csrf.json()["error"]["code"] == "CSRF_REJECTED"

    wrong = client.request("DELETE", "/api/account", json={"confirm_email": "other@example.com"},
                           headers={"Origin": ORIGIN, "X-CSRF-Token": csrf(client)})
    assert wrong.status_code == 400
    assert wrong.json()["error"]["code"] == "CONFIRMATION_MISMATCH"

    # Nothing was deleted by the rejected attempts.
    assert client.get(f"/api/jobs/{job_id}").status_code == 200


def test_account_deletion_removes_every_row_and_file(space):
    client = space["client"]
    job_id = upload(space)

    workspace_dir = space["tmp"] / space["workspace_id"]
    assert workspace_dir.is_dir() and list(workspace_dir.rglob("*.mp4"))

    # Leave a throttle bucket behind to prove it is cleaned too.
    client.post("/api/auth/login", json={"email": space["email"], "password": "wrong-password-1"},
                headers={"Origin": ORIGIN})

    response = client.request("DELETE", "/api/account",
                              json={"confirm_email": space["email"]},
                              headers={"Origin": ORIGIN, "X-CSRF-Token": csrf(client)})
    assert response.status_code == 200, response.text
    assert response.json()["deleted_jobs"] == 1

    with space["engine"].connect() as conn:
        for table in (analysis_jobs, media_objects, usage_ledger, job_admissions,
                      workspaces, sessions, users):
            remaining = conn.execute(select(func.count()).select_from(table)).scalar_one()
            # The fixture's bootstrap owner/workspace belong to another user and must survive.
            survivors = 1 if table in (workspaces, users) else 0
            assert remaining == survivors, table.name
        # Only this account's email bucket is cleared; the shared IP bucket remains.
        email_buckets = conn.execute(
            select(func.count()).select_from(auth_throttle).where(
                auth_throttle.c.bucket.like("login:email:%"))
        ).scalar_one()
        assert email_buckets == 0
    assert not workspace_dir.exists()

    assert client.get("/api/session").json()["user"] is None
    assert client.post("/api/auth/login",
                       json={"email": space["email"], "password": "correct-horse-1"},
                       headers={"Origin": ORIGIN}).status_code == 401


def test_extraction_shortens_media_ttl_to_24h(space):
    job_id = upload(space)
    with space["engine"].begin() as conn:
        conn.execute(update(analysis_jobs).where(analysis_jobs.c.id == job_id).values(
            status="running", stage="extracting", attempts=1,
            lease_until=datetime.now(timezone.utc) + timedelta(minutes=5)))
    with space["engine"].connect() as conn:
        job = conn.execute(select(analysis_jobs).where(analysis_jobs.c.id == job_id)).mappings().one()

    UploadArtifacts(space["engine"]).save_extraction(
        dict(job), {"full_text": "", "segments": [], "ocr": []})

    with space["engine"].connect() as conn:
        expires_at = conn.execute(
            select(media_objects.c.expires_at).where(media_objects.c.job_id == job_id)
        ).scalar_one()
    delta = expires_at - datetime.now(timezone.utc)
    assert timedelta(hours=23) < delta <= timedelta(hours=25)


def test_expired_media_is_swept_and_marked_deleted(space):
    job_id = upload(space)
    with space["engine"].begin() as conn:
        conn.execute(update(analysis_jobs).where(analysis_jobs.c.id == job_id)
                     .values(status="succeeded", stage="completed"))
        conn.execute(update(media_objects).where(media_objects.c.job_id == job_id)
                     .values(expires_at=datetime.now(timezone.utc) - timedelta(minutes=1)))

    workspace_dir = space["tmp"] / space["workspace_id"]
    job_dir = workspace_dir / job_id
    assert list(job_dir.rglob("*.mp4"))

    UploadTasks(space["engine"], space["store"], space["workspace_id"]).maintain()

    assert not job_dir.exists()
    with space["engine"].connect() as conn:
        row = conn.execute(select(media_objects).where(media_objects.c.job_id == job_id)).mappings().one()
    assert row["deleted_at"] is not None
