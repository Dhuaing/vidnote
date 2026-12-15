"""Hosted auth contract: invites, Argon2id login, cookie/CSRF and recovery."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from vidnote.adapters.db import SessionRepository, UserRepository, WorkspaceRepository, create_schema, make_postgres_engine
from vidnote.adapters.db.core import sessions, users
from vidnote.auth import AuthService, AuthSettings
from vidnote.security import token_hash
from vidnote.web import create_app

ORIGIN = "http://127.0.0.1:8001"
SECRET = "test-secret-key-0123456789-abcdefghijklmnop"


@pytest.fixture
def hosted(tmp_path):
    url = os.environ.get("VIDNOTE_TEST_PG_URL")
    if not url:
        pytest.skip("set VIDNOTE_TEST_PG_URL to run hosted auth tests")
    name = "auth_test_" + uuid4().hex
    admin = make_postgres_engine(url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{name}"'))
    engine = make_postgres_engine(url, connect_args={"options": f"-csearch_path={name}"})
    try:
        create_schema(engine)
        owner = UserRepository(engine).create(email="auth-owner@example.invalid", password_hash="!")
        ws = WorkspaceRepository(engine).create(owner_user_id=owner["id"], name="auth")
        service = AuthService(
            engine,
            AuthSettings(secret_key=SECRET, dev_tokens=True, max_login_attempts=3,
                         max_login_attempts_per_ip=50),
        )
        app = create_app(engine, workspace_id=ws["id"], media_root=tmp_path,
                         cleanup_interval=0, hosted_auth=service)
        with TestClient(app, base_url=ORIGIN) as client:
            yield {"client": client, "engine": engine, "service": service}
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{name}" CASCADE'))
        admin.dispose()


def post(hosted, path, payload, *, headers=None):
    merged = {"Origin": ORIGIN}
    if headers:
        merged.update(headers)
    return hosted["client"].post(path, json=payload, headers=merged)


def register(hosted, *, code=None, email=None, password="correct-horse-1"):
    code = code if code is not None else hosted["service"].create_invite()
    email = email or f"user-{uuid4().hex[:8]}@example.com"
    return post(hosted, "/api/auth/register", {"invite_code": code, "email": email, "password": password}), email


def test_session_bootstrap_is_anonymous_without_cookie(hosted):
    body = hosted["client"].get("/api/session").json()
    assert body["mode"] == "hosted"
    assert body["user"] is None
    assert body["workspace"] is None
    assert body["capabilities"]["accounts"] is True
    # Quota is opt-in; without VIDNOTE_QUOTA_ENABLED the usage page stays on the BYOK copy.
    assert body["capabilities"]["usage"] is False
    assert "csrf_token" not in body


def test_register_requires_a_valid_single_use_invite(hosted):
    rejected, email = register(hosted, code="not-a-real-code")
    assert rejected.status_code == 400
    assert rejected.json()["error"]["code"] == "INVALID_INVITE"

    accepted, email = register(hosted)
    assert accepted.status_code == 201, accepted.text
    assert accepted.json()["dev_token"]
    with hosted["engine"].connect() as conn:
        assert conn.execute(select(func.count()).select_from(users)).scalar_one() == 2

    reused, _ = register(hosted, code="reused")
    assert reused.status_code == 400


def test_invite_cannot_be_consumed_twice(hosted):
    code = hosted["service"].create_invite()
    first, _ = register(hosted, code=code)
    assert first.status_code == 201
    second, _ = register(hosted, code=code)
    assert second.status_code == 400
    assert second.json()["error"]["code"] == "INVALID_INVITE"


def test_register_rejects_bad_input_and_duplicate_email(hosted):
    weak, _ = register(hosted, password="short1")
    assert weak.status_code == 422 and weak.json()["error"]["code"] == "WEAK_PASSWORD"

    bad_email, _ = register(hosted, email="not-an-email")
    assert bad_email.status_code == 422 and bad_email.json()["error"]["code"] == "INVALID_EMAIL"

    code = hosted["service"].create_invite()
    first, email = register(hosted, code=code)
    assert first.status_code == 201
    duplicate, _ = register(hosted, email=email)
    assert duplicate.status_code == 409 and duplicate.json()["error"]["code"] == "EMAIL_TAKEN"


def test_login_cookie_attributes_and_session_payload(hosted):
    _, email = register(hosted, password="correct-horse-1")
    response = post(hosted, "/api/auth/login", {"email": email, "password": "correct-horse-1"})
    assert response.status_code == 200, response.text
    cookie = response.headers["set-cookie"].lower()
    assert "vidnote_session=" in cookie
    assert "httponly" in cookie
    assert "samesite=strict" in cookie
    assert "secure" not in cookie  # loopback http origin must stay usable

    session = hosted["client"].get("/api/session").json()
    assert session["mode"] == "hosted"
    assert session["user"]["email"] == email
    assert session["user"]["email_verified"] is False
    assert session["csrf_token"]
    assert session["capabilities"]["accounts"] is True

    hosted["client"].cookies.clear()
    # The bootstrap endpoint stays 200 for anonymous callers so the SPA can render login.
    assert hosted["client"].get("/api/session").json()["user"] is None


def test_mutations_require_matching_origin_and_csrf(hosted):
    _, email = register(hosted)
    post(hosted, "/api/auth/login", {"email": email, "password": "correct-horse-1"})
    csrf = hosted["client"].get("/api/session").json()["csrf_token"]

    missing = hosted["client"].post("/api/auth/logout", headers={"Origin": ORIGIN})
    assert missing.status_code == 403
    assert missing.json()["error"]["code"] == "CSRF_REJECTED"

    bad_origin = hosted["client"].post(
        "/api/auth/logout",
        headers={"Origin": "http://evil.example", "X-CSRF-Token": csrf},
    )
    assert bad_origin.status_code == 403
    assert bad_origin.json()["error"]["code"] == "INVALID_ORIGIN"

    ok = hosted["client"].post(
        "/api/auth/logout", headers={"Origin": ORIGIN, "X-CSRF-Token": csrf}
    )
    assert ok.status_code == 200
    assert hosted["client"].get("/api/session").json()["user"] is None


def test_login_is_rate_limited_after_repeated_failures(hosted):
    _, email = register(hosted)
    for _ in range(3):
        bad = post(hosted, "/api/auth/login", {"email": email, "password": "wrong-password-1"})
        assert bad.status_code == 401

    blocked = post(hosted, "/api/auth/login", {"email": email, "password": "correct-horse-1"})
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "AUTH_RATE_LIMITED"
    assert int(blocked.headers["retry-after"]) > 0


def test_expired_session_is_rejected(hosted):
    user = UserRepository(hosted["engine"]).create(
        email="expired@example.com", password_hash="!", email_verified_at=datetime.now(timezone.utc)
    )
    raw = "expired-token-value"
    SessionRepository(hosted["engine"]).create(
        user_id=user["id"],
        token_hash=token_hash(raw),
        expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    hosted["client"].cookies.set("vidnote_session", raw)
    assert hosted["client"].get("/api/session").json()["user"] is None


def test_email_verification_token_is_single_use(hosted):
    response, email = register(hosted)
    token = response.json()["dev_token"]
    first = post(hosted, "/api/auth/verify-email", {"token": token})
    assert first.status_code == 200, first.text
    with hosted["engine"].connect() as conn:
        verified = conn.execute(select(users.c.email_verified_at).where(users.c.email == email)).scalar_one()
    assert verified is not None

    again = post(hosted, "/api/auth/verify-email", {"token": token})
    assert again.status_code == 400
    assert again.json()["error"]["code"] == "INVALID_TOKEN"


def test_password_reset_rotates_credentials_and_revokes_sessions(hosted):
    _, email = register(hosted, password="old-password-1")
    post(hosted, "/api/auth/login", {"email": email, "password": "old-password-1"})
    assert hosted["client"].get("/api/session").status_code == 200

    requested = post(hosted, "/api/auth/request-reset", {"email": email})
    assert requested.status_code == 200
    token = requested.json()["dev_token"]

    reset = post(hosted, "/api/auth/reset-password", {"token": token, "password": "new-password-2"})
    assert reset.status_code == 200, reset.text

    assert hosted["client"].get("/api/session").json()["user"] is None
    old_login = post(hosted, "/api/auth/login", {"email": email, "password": "old-password-1"})
    assert old_login.status_code == 401
    new_login = post(hosted, "/api/auth/login", {"email": email, "password": "new-password-2"})
    assert new_login.status_code == 200

    reuse = post(hosted, "/api/auth/reset-password", {"token": token, "password": "another-pass-3"})
    assert reuse.status_code == 400


def test_unknown_email_reset_does_not_enumerate_accounts(hosted):
    response = post(hosted, "/api/auth/request-reset", {"email": "nobody@example.com"})
    assert response.status_code == 200
    assert "dev_token" not in response.json()
