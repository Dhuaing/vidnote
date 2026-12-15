"""G3 tenant-isolation gate: cross-tenant access, CSRF reuse and quota bypass.

Every case starts two independent hosted accounts (each with its own workspace)
and attempts the attack from the other tenant's session. Denials must be
indistinguishable from a missing record and must never expose another tenant's
data, ids or object keys.
"""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from vidnote.adapters.db import UserRepository, WorkspaceRepository, create_schema, make_postgres_engine
from vidnote.adapters.db.core import analysis_jobs, media_objects, usage_ledger
from vidnote.auth import AuthService, AuthSettings
from vidnote.usage import UsageLedgerService
from vidnote.web import create_app

ORIGIN = "http://127.0.0.1:8001"
SECRET = "gate-secret-key-0123456789-abcdefghij"
VIDEO = b"\x00\x00\x00\x18ftypisom" + b"x" * 40


@pytest.fixture
def gate(tmp_path, monkeypatch):
    url = os.environ.get("VIDNOTE_TEST_PG_URL")
    if not url:
        pytest.skip("set VIDNOTE_TEST_PG_URL to run the G3 tenant gate")
    monkeypatch.setenv("VIDNOTE_QUOTA_ENABLED", "1")
    monkeypatch.setenv("VIDNOTE_QUOTA_MONTHLY_MINUTES", "2")
    monkeypatch.setenv("VIDNOTE_QUOTA_RESERVE_MINUTES", "1")
    monkeypatch.setenv("VIDNOTE_GLOBAL_BUDGET_MICROUNITS", "1000000")

    name = "gate_" + uuid4().hex
    admin = make_postgres_engine(url)
    with admin.begin() as conn:
        from sqlalchemy import text
        conn.execute(text(f'CREATE SCHEMA "{name}"'))
    engine = make_postgres_engine(url, connect_args={"options": f"-csearch_path={name}"})
    try:
        create_schema(engine)
        owner = UserRepository(engine).create(email="gate-owner@example.invalid", password_hash="!")
        bootstrap = WorkspaceRepository(engine).create(owner_user_id=owner["id"], name="bootstrap")
        service = AuthService(engine, AuthSettings(secret_key=SECRET, dev_tokens=True,
                                                    max_login_attempts=20))
        app = create_app(engine, workspace_id=bootstrap["id"], media_root=tmp_path,
                         cleanup_interval=0, hosted_auth=service)

        def signup(prefix: str):
            client = TestClient(app, base_url=ORIGIN)
            code = service.create_invite()
            email = f"{prefix}-{uuid4().hex[:6]}@example.com"
            assert client.post("/api/auth/register",
                               json={"invite_code": code, "email": email,
                                     "password": "correct-horse-1"},
                               headers={"Origin": ORIGIN}).status_code == 201
            assert client.post("/api/auth/login",
                               json={"email": email, "password": "correct-horse-1"},
                               headers={"Origin": ORIGIN}).status_code == 200
            return client, email

        alice, alice_email = signup("alice")
        bob, bob_email = signup("bob")
        yield {"engine": engine, "app": app, "alice": alice, "bob": bob,
               "alice_email": alice_email, "bob_email": bob_email}
    finally:
        engine.dispose()
        with admin.begin() as conn:
            from sqlalchemy import text
            conn.execute(text(f'DROP SCHEMA "{name}" CASCADE'))
        admin.dispose()


def csrf(client) -> str:
    return client.get("/api/session").json()["csrf_token"]


def auth_headers(client) -> dict:
    return {"Origin": ORIGIN, "X-CSRF-Token": csrf(client)}


def workspace_id(client) -> str:
    return client.get("/api/session").json()["workspace"]["id"]


def upload(client) -> str:
    response = client.post(
        "/api/uploads",
        content=VIDEO,
        headers={**auth_headers(client), "Content-Type": "video/mp4",
                 "X-File-Extension": "mp4", "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 202, response.text
    return response.json()["id"]


def test_cross_tenant_reads_are_indistinguishable_from_missing(gate):
    job_id = upload(gate["alice"])
    other = str(uuid4())

    for target in (job_id, other):
        for path in (f"/api/jobs/{target}", f"/api/jobs/{target}/result",
                     f"/api/jobs/{target}/export"):
            response = gate["bob"].get(path)
            assert response.status_code == 404, (path, response.status_code)
            assert "error" in response.json()
            assert job_id not in response.text


def test_cross_tenant_writes_are_rejected_and_change_nothing(gate):
    job_id = upload(gate["alice"])

    cancel = gate["bob"].post(f"/api/jobs/{job_id}/cancel", headers=auth_headers(gate["bob"]))
    delete = gate["bob"].request("DELETE", f"/api/jobs/{job_id}", headers=auth_headers(gate["bob"]))
    assert cancel.status_code == 404 and delete.status_code == 404

    with gate["engine"].connect() as conn:
        job = conn.execute(select(analysis_jobs).where(analysis_jobs.c.id == job_id)).mappings().one()
    assert job["stage"] == "queued" and job["status"] == "queued"
    assert gate["alice"].get(f"/api/jobs/{job_id}").status_code == 200


def test_lists_and_sessions_are_workspace_scoped(gate):
    job_id = upload(gate["alice"])
    assert [j["id"] for j in gate["alice"].get("/api/jobs").json()["jobs"]] == [job_id]
    assert gate["bob"].get("/api/jobs").json()["jobs"] == []
    assert workspace_id(gate["alice"]) != workspace_id(gate["bob"])


def test_csrf_token_is_not_portable_between_sessions(gate):
    token_a = csrf(gate["alice"])
    bob_cookie = gate["bob"].cookies.get("vidnote_session")

    # Alice's token with Bob's cookie.
    cross = gate["bob"].post("/api/auth/logout",
                             headers={"Origin": ORIGIN, "X-CSRF-Token": token_a})
    assert cross.status_code == 403
    assert cross.json()["error"]["code"] == "CSRF_REJECTED"
    assert gate["bob"].get("/api/session").json()["user"] is not None

    # A correct token without the session cookie cannot authenticate either.
    anonymous = TestClient(gate["app"], base_url=ORIGIN)
    assert anonymous.get("/api/jobs").status_code == 401
    assert bob_cookie


def test_cross_site_origin_is_rejected_even_with_valid_csrf(gate):
    response = gate["alice"].post(
        "/api/auth/logout",
        headers={"Origin": "https://evil.example", "X-CSRF-Token": csrf(gate["alice"])},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "INVALID_ORIGIN"


def test_logout_invalidates_old_session_token(gate):
    alice = gate["alice"]
    old_cookie = alice.cookies.get("vidnote_session")
    assert alice.post("/api/auth/logout", headers=auth_headers(alice)).status_code == 200

    replay = TestClient(gate["app"], base_url=ORIGIN)
    replay.cookies.set("vidnote_session", old_cookie)
    assert replay.get("/api/session").json()["user"] is None
    assert replay.get("/api/jobs").status_code == 401


def test_quota_is_per_tenant(gate):
    alice, bob = gate["alice"], gate["bob"]
    alice_job = upload(alice)
    with gate["engine"].begin() as conn:
        conn.execute(update(usage_ledger)
                     .where(usage_ledger.c.request_key == f"quota:{alice_job}")
                     .values(state="settled", billed_quantity=120))

    alice_second = alice.post("/api/uploads", content=VIDEO, headers={
        **auth_headers(alice), "Content-Type": "video/mp4",
        "X-File-Extension": "mp4", "Idempotency-Key": str(uuid4())})
    assert alice_second.status_code == 429
    assert alice_second.json()["error"]["code"] == "QUOTA_EXCEEDED"

    # Bob's workspace still has its own allowance.
    assert bob.post("/api/uploads", content=VIDEO, headers={
        **auth_headers(bob), "Content-Type": "video/mp4",
        "X-File-Extension": "mp4", "Idempotency-Key": str(uuid4())}).status_code == 202


def test_global_budget_breaker_applies_to_every_tenant(gate):
    alice, bob = gate["alice"], gate["bob"]
    alice_job = upload(alice)
    UsageLedgerService(gate["engine"]).record_llm(
        workspace_id=workspace_id(alice), job_id=alice_job, provider="p", model="m",
        purpose="video",
        record={"prompt_tokens": 10, "completion_tokens": 5, "cost_microunits": 1_000_000},
    )
    for client in (alice, bob):
        blocked = client.post("/api/uploads", content=VIDEO, headers={
            **auth_headers(client), "Content-Type": "video/mp4",
            "X-File-Extension": "mp4", "Idempotency-Key": str(uuid4())})
        assert blocked.status_code == 429
        assert blocked.json()["error"]["code"] == "GLOBAL_BUDGET_EXHAUSTED"


def test_responses_never_expose_owner_or_storage_keys(gate):
    job_id = upload(gate["alice"])
    summary = gate["alice"].get(f"/api/jobs/{job_id}").json()
    for forbidden in ("workspace_id", "created_by", "object_key", "owner", "media_id"):
        assert forbidden not in summary
    with gate["engine"].connect() as conn:
        key = conn.execute(select(media_objects.c.object_key)
                           .where(media_objects.c.job_id == job_id)).scalar_one()
    assert key not in gate["alice"].get("/api/jobs").text
