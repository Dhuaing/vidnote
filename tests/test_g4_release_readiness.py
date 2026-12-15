"""G4 Invite-Only Hosted Release Readiness tests: rotation, HTTPS origin, Hosted Compose, source gate."""

from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from pathlib import Path
import threading
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text
import yaml

from dva.adapters.db import (
    UserRepository,
    WorkspaceRepository,
    create_schema,
    make_postgres_engine,
)
from dva.auth import AuthService, AuthSettings
from dva.ops import ops_tokens_from_environment
from dva import web

REPO_ROOT = Path(__file__).resolve().parents[1]
SECRET_V1 = "hosted-secret-v1-0123456789-abcdefghijkl"
SECRET_V2 = "hosted-secret-v2-9876543210-zyxwvutsrqpo"
OPS_V1 = "ops-token-v1-0123456789-abcdef"
OPS_V2 = "ops-token-v2-9876543210-fedcba"
PASSWORD = "correct-horse-1"
VIDEO = b"\x00\x00\x00\x18ftypisom" + b"x" * 40


def _stub_engine(ws_id: str, owner_id: str):
    class _Row:
        def __init__(self, val):
            self._val = val

        def first(self):
            return (self._val,) if self._val is not None else None

        def scalar_one_or_none(self):
            return self._val

    class _Conn:
        def execute(self, stmt):
            sql = str(stmt)
            return _Row(owner_id if "FROM workspaces JOIN users" in sql else ws_id)

    class _Engine:
        @contextmanager
        def connect(self):
            yield _Conn()

    return _Engine()


def test_auth_settings_previous_secret_key_validation() -> None:
    s1 = AuthSettings(secret_key=SECRET_V1)
    assert s1.csrf_keys() == (SECRET_V1,)

    s2 = AuthSettings(secret_key=SECRET_V2, previous_secret_key=SECRET_V1)
    assert s2.csrf_keys() == (SECRET_V2, SECRET_V1)

    same = AuthSettings(secret_key=SECRET_V2, previous_secret_key=SECRET_V2)
    assert same.csrf_keys() == (SECRET_V2,)

    with pytest.raises(ValueError, match="DVA_SECRET_KEY_PREVIOUS"):
        AuthSettings(secret_key=SECRET_V2, previous_secret_key="too-short")


def test_ops_tokens_support_file_secret_and_dual_rotation(tmp_path, monkeypatch) -> None:
    for var in (
        "DVA_OPS_TOKEN",
        "DVA_OPS_TOKEN_FILE",
        "DVA_OPS_TOKEN_PREVIOUS",
        "DVA_OPS_TOKEN_PREVIOUS_FILE",
    ):
        monkeypatch.delenv(var, raising=False)

    assert ops_tokens_from_environment() == ()

    f_active = tmp_path / "ops_active.txt"
    f_prev = tmp_path / "ops_prev.txt"
    f_active.write_text(OPS_V2 + "\n", encoding="utf-8")
    f_prev.write_text(OPS_V1 + "\n", encoding="utf-8")

    # Previous without active must fail fast
    monkeypatch.setenv("DVA_OPS_TOKEN_PREVIOUS_FILE", str(f_prev))
    with pytest.raises(ValueError, match="DVA_OPS_TOKEN_PREVIOUS"):
        ops_tokens_from_environment()

    # Active + previous both loaded from Docker secret files
    monkeypatch.setenv("DVA_OPS_TOKEN_FILE", str(f_active))
    assert ops_tokens_from_environment() == (OPS_V2, OPS_V1)

    # Short previous fails fast
    f_prev.write_text("short\n", encoding="utf-8")
    with pytest.raises(ValueError, match="DVA_OPS_TOKEN_PREVIOUS"):
        ops_tokens_from_environment()


def test_hosted_origin_accepts_public_https_and_rejects_public_http(tmp_path) -> None:
    ws_id, owner_id = str(uuid4()), str(uuid4())
    engine = _stub_engine(ws_id, owner_id)
    assert AuthSettings(secret_key=SECRET_V1).dev_tokens is False
    hosted = AuthService(engine, AuthSettings(secret_key=SECRET_V1))
    hosted_dev = AuthService(engine, AuthSettings(secret_key=SECRET_V1, dev_tokens=True))

    # Self-hosted remains strictly loopback-only
    with pytest.raises(ValueError, match="loopback"):
        web.create_app(engine, media_root=tmp_path, workspace_id=ws_id,
                       origin="https://dva.example.com", cleanup_interval=0)

    # Public non-loopback Hosted origin must refuse dev_tokens=True (prevents account takeover)
    with pytest.raises(ValueError, match="dev_tokens"):
        web.create_app(engine, media_root=tmp_path, workspace_id=ws_id,
                       origin="https://dva.example.com", cleanup_interval=0,
                       hosted_auth=hosted_dev)

    # Hosted rejects plain http on public domain, invalid ports, and embedded credentials/paths
    for bad in (
        "http://dva.example.com",
        "https://user:pass@dva.example.com",
        "https://dva.example.com/subpath",
        "https://dva.example.com?x=1",
    ):
        with pytest.raises(ValueError, match="hosted origin"):
            web.create_app(engine, media_root=tmp_path, workspace_id=ws_id,
                           origin=bad, cleanup_interval=0, hosted_auth=hosted)
    with pytest.raises(ValueError, match="port"):
        web.create_app(engine, media_root=tmp_path, workspace_id=ws_id,
                       origin="https://dva.example.com:notaport", cleanup_interval=0,
                       hosted_auth=hosted)

    # Hosted normalizes uppercase domain in DVA_ORIGIN, enforces Host/Origin, and emits HSTS
    app = web.create_app(engine, media_root=tmp_path, workspace_id=ws_id,
                         origin="https://DVA.Example.com", cleanup_interval=0,
                         hosted_auth=hosted)
    with TestClient(app, base_url="https://dva.example.com") as client:
        ok = client.get("/healthz")
        assert ok.status_code == 200
        assert "max-age=" in ok.headers.get("strict-transport-security", "")
        assert client.get("/healthz", headers={"Host": "evil.invalid"}).status_code == 421
        # Lowercase browser Origin matches normalized uppercase DVA_ORIGIN on state-changing requests
        sess_post = client.post(
            "/api/auth/logout",
            headers={"Origin": "https://dva.example.com"},
        )
        # Reaches session check (401) instead of failing Origin validation (403)
        assert sess_post.status_code == 401


def test_probe_health_allows_hosted_public_https_origin(monkeypatch) -> None:
    seen_hosts: list[str] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen_hosts.append(self.headers.get("Host", ""))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')

        def log_message(self, format, *args):
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        # Default self-hosted still rejects public origin
        assert web.probe_health(port=port, origin="https://dva.example.com") == 1
        # Hosted mode probes local /healthz with the configured public Host header (lowercased)
        assert web.probe_health(
            port=port, origin="https://DVA.Example.com", allow_public_https=True
        ) == 0
        assert seen_hosts[-1] == "dva.example.com"
        # web.main(--healthcheck) wires DVA_HOSTED_ACCOUNTS=1 -> allow_public_https=True
        monkeypatch.setenv("DVA_ORIGIN", "https://DVA.Example.com")
        monkeypatch.delenv("DVA_HOSTED_ACCOUNTS", raising=False)
        assert web.main(["--healthcheck", "--port", str(port)]) == 1
        monkeypatch.setenv("DVA_HOSTED_ACCOUNTS", "1")
        assert web.main(["--healthcheck", "--port", str(port)]) == 0
        assert seen_hosts[-1] == "dva.example.com"
        # Plain http on public host is still rejected
        assert web.probe_health(
            port=port, origin="http://dva.example.com", allow_public_https=True
        ) == 1
    finally:
        server.shutdown()
        server.server_close()


def test_hosted_compose_overlay_security_and_source_upload_only_gate(tmp_path) -> None:
    hosted_yaml = yaml.safe_load((REPO_ROOT / "compose.hosted.yaml").read_text(encoding="utf-8"))
    web_svc = hosted_yaml["services"]["web"]
    worker_svc = hosted_yaml["services"]["worker"]

    web_env = web_svc["environment"]
    assert web_env["DVA_HOSTED_ACCOUNTS"] == "1"
    assert web_env["DVA_QUOTA_ENABLED"] == "1"
    assert str(web_env["DVA_AUTH_DEV_TOKENS"]).endswith(":-0}")
    assert "DVA_WEB_PORT" in str(web_env["DVA_ORIGIN"])
    assert web_env["DVA_SECRET_KEY"] == ""
    assert web_env["DVA_SECRET_KEY_FILE"] == "/run/secrets/dva_secret_key"
    assert web_env["DVA_OPS_TOKEN"] == ""
    assert web_env["DVA_OPS_TOKEN_FILE"] == "/run/secrets/dva_ops_token"
    assert {"dva_secret_key", "dva_ops_token"} <= set(web_svc["secrets"])
    assert "dva_llm_key" not in set(web_svc["secrets"])

    # Worker never receives session signing or ops secrets
    assert "DVA_SECRET_KEY" not in worker_svc["environment"]
    assert "DVA_SECRET_KEY_FILE" not in worker_svc["environment"]
    assert "DVA_OPS_TOKEN" not in worker_svc["environment"]
    assert "DVA_OPS_TOKEN_FILE" not in worker_svc["environment"]
    assert "DVA_ASR_COST_MICROUNITS_PER_MINUTE" in worker_svc["environment"]
    assert "secrets" not in worker_svc

    # Source connector gate: Hosted app exposes upload track only, no link/crawler routes
    ws_id, owner_id = str(uuid4()), str(uuid4())
    engine = _stub_engine(ws_id, owner_id)
    app = web.create_app(
        engine, media_root=tmp_path, workspace_id=ws_id,
        origin="http://127.0.0.1:8001", cleanup_interval=0,
        hosted_auth=AuthService(engine, AuthSettings(secret_key=SECRET_V1)),
    )
    api_paths = {getattr(r, "path", "") for r in app.routes if getattr(r, "path", "").startswith("/api/")}
    assert "/api/uploads" in api_paths
    forbidden_substrings = ("collect", "blogger", "douyin", "connector", "link", "ingest", "crawl")
    for path in api_paths:
        assert not any(tok in path.lower() for tok in forbidden_substrings), f"unexpected route: {path}"


def test_pg_zero_downtime_secret_and_ops_token_rotation(tmp_path, monkeypatch) -> None:
    url = os.environ.get("DVA_TEST_PG_URL")
    if not url:
        pytest.skip("set DVA_TEST_PG_URL to run G4 rotation test")

    schema = "g4_rot_" + uuid4().hex
    admin = make_postgres_engine(url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = make_postgres_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        create_schema(engine)
        owner = UserRepository(engine).create(
            email=f"boot-{uuid4().hex[:8]}@example.invalid", password_hash="disabled"
        )
        ws = WorkspaceRepository(engine).create(owner_user_id=owner["id"], name="boot")

        for k in (
            "DVA_QUOTA_ENABLED", "DVA_OPS_TOKEN", "DVA_OPS_TOKEN_FILE",
            "DVA_OPS_TOKEN_PREVIOUS", "DVA_OPS_TOKEN_PREVIOUS_FILE",
        ):
            monkeypatch.delenv(k, raising=False)

        # Phase 1: Active V1 / OPS_V1
        monkeypatch.setenv("DVA_OPS_TOKEN", OPS_V1)
        auth_v1 = AuthService(engine, AuthSettings(secret_key=SECRET_V1, dev_tokens=True))
        app_v1 = web.create_app(
            engine, workspace_id=ws["id"], media_root=tmp_path / "m",
            cleanup_interval=0, hosted_auth=auth_v1,
        )
        email = f"rot-{uuid4().hex[:8]}@example.com"
        auth_v1.register(invite_code=auth_v1.create_invite(), email=email, password=PASSWORD)

        c1 = TestClient(app_v1, base_url="http://127.0.0.1:8001")
        login = c1.post("/api/auth/login", json={"email": email, "password": PASSWORD},
                        headers={"Origin": "http://127.0.0.1:8001"})
        assert login.status_code == 200
        cookie_val = login.cookies.get("dva_session")
        csrf_v1 = login.json()["csrf_token"]
        assert c1.get("/api/ops/status", headers={"X-Ops-Token": OPS_V1}).status_code == 200

        # Phase 2: Overlap window (active=V2, previous=V1)
        monkeypatch.setenv("DVA_OPS_TOKEN", OPS_V2)
        monkeypatch.setenv("DVA_OPS_TOKEN_PREVIOUS", OPS_V1)
        auth_overlap = AuthService(
            engine, AuthSettings(secret_key=SECRET_V2, previous_secret_key=SECRET_V1, dev_tokens=True)
        )
        app_overlap = web.create_app(
            engine, workspace_id=ws["id"], media_root=tmp_path / "m",
            cleanup_interval=0, hosted_auth=auth_overlap,
        )
        c2 = TestClient(app_overlap, base_url="http://127.0.0.1:8001")
        c2.cookies.set("dva_session", cookie_val)

        # Old CSRF V1 still works during overlap (zero-downtime for open tabs)
        up1 = c2.post(
            "/api/uploads", content=VIDEO,
            headers={
                "Origin": "http://127.0.0.1:8001", "X-CSRF-Token": csrf_v1,
                "Content-Type": "video/mp4", "X-File-Extension": "mp4",
                "Idempotency-Key": str(uuid4()),
            },
        )
        assert up1.status_code == 202
        job_id = up1.json()["id"]

        # Refreshing /api/session issues the new CSRF V2 token
        csrf_v2 = c2.get("/api/session").json()["csrf_token"]
        assert csrf_v2 != csrf_v1

        # Both old and new ops tokens work during overlap
        assert c2.get("/api/ops/status", headers={"X-Ops-Token": OPS_V1}).status_code == 200
        assert c2.get("/api/ops/status", headers={"X-Ops-Token": OPS_V2}).status_code == 200

        # Phase 3: Finalize rotation (drop previous V1 / OPS_V1)
        monkeypatch.delenv("DVA_OPS_TOKEN_PREVIOUS", raising=False)
        auth_v2 = AuthService(engine, AuthSettings(secret_key=SECRET_V2, dev_tokens=True))
        app_v2 = web.create_app(
            engine, workspace_id=ws["id"], media_root=tmp_path / "m",
            cleanup_interval=0, hosted_auth=auth_v2,
        )
        c3 = TestClient(app_v2, base_url="http://127.0.0.1:8001")
        c3.cookies.set("dva_session", cookie_val)

        # Old CSRF V1 is now rejected; new CSRF V2 succeeds
        rej = c3.post(
            f"/api/jobs/{job_id}/cancel",
            headers={"Origin": "http://127.0.0.1:8001", "X-CSRF-Token": csrf_v1},
        )
        assert rej.status_code == 403
        assert rej.json()["error"]["code"] == "CSRF_REJECTED"

        ok = c3.post(
            f"/api/jobs/{job_id}/cancel",
            headers={"Origin": "http://127.0.0.1:8001", "X-CSRF-Token": csrf_v2},
        )
        assert ok.status_code == 200

        # Old ops token rejected; new ops token succeeds
        assert c3.get("/api/ops/status", headers={"X-Ops-Token": OPS_V1}).status_code == 401
        assert c3.get("/api/ops/status", headers={"X-Ops-Token": OPS_V2}).status_code == 200
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def test_pg_web_main_ops_without_secret_and_cli_pause_actor(tmp_path, monkeypatch, capsys) -> None:
    url = os.environ.get("DVA_TEST_PG_URL")
    if not url:
        pytest.skip("set DVA_TEST_PG_URL to run G4 web.main CLI test")

    from sqlalchemy.engine import make_url

    schema = "g4_cli_" + uuid4().hex
    admin = make_postgres_engine(url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = make_postgres_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        create_schema(engine)
        parsed = make_url(url)
        scoped_url = parsed.update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(
            hide_password=False
        )
        monkeypatch.setenv("DVA_DATABASE_URL", scoped_url)
        monkeypatch.delenv("DVA_DATABASE_URL_FILE", raising=False)
        monkeypatch.setenv("DVA_HOSTED_ACCOUNTS", "1")
        for k in (
            "DVA_SECRET_KEY",
            "DVA_SECRET_KEY_FILE",
            "DVA_SECRET_KEY_PREVIOUS",
            "DVA_SECRET_KEY_PREVIOUS_FILE",
            "DVA_SUBMISSIONS_PAUSED",
        ):
            monkeypatch.delenv(k, raising=False)

        # Read-only --ops works in Hosted mode without needing DVA_SECRET_KEY
        assert web.main(["--ops"]) == 0
        capsys.readouterr()

        # File-based secret + previous secret work with --create-invite and --pause/--resume --actor
        s_active = tmp_path / "sec_active.txt"
        s_prev = tmp_path / "sec_prev.txt"
        s_active.write_text(SECRET_V2 + "\n", encoding="utf-8")
        s_prev.write_text(SECRET_V1 + "\n", encoding="utf-8")
        monkeypatch.setenv("DVA_SECRET_KEY_FILE", str(s_active))
        monkeypatch.setenv("DVA_SECRET_KEY_PREVIOUS_FILE", str(s_prev))

        assert web.main(["--create-invite", "g4-cli", "--invite-uses", "2"]) == 0
        out = capsys.readouterr().out
        assert "DVA_INVITE_CODE=" in out and "DVA_INVITE_USES=2" in out

        assert web.main(["--pause", "--actor", "oncall-g4"]) == 0
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT value, updated_by FROM service_flags WHERE key = 'submissions_paused'")
            ).mappings().one()
        assert row["value"] is True and row["updated_by"] == "oncall-g4"

        assert web.main(["--resume", "--actor", "oncall-g4"]) == 0
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT value, updated_by FROM service_flags WHERE key = 'submissions_paused'")
            ).mappings().one()
        assert row["value"] is False and row["updated_by"] == "oncall-g4"
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()
