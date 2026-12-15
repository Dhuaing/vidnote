"""Security, secret-handling, healthcheck, and Compose contract tests for T2.4."""

from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import logging
from pathlib import Path
import threading
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
import yaml

from vidnote.config import load_config, read_secret, require_llm_key, resolve_database_url
from vidnote import web, worker

REPO_ROOT = Path(__file__).resolve().parents[1]
SECRET_SENTINEL = "sk-super-secret-sentinel-987654321"


def test_env_example_does_not_activate_unforwarded_asr_knobs() -> None:
    """Compose fixes ASR model/compute inside the media child, so the sample env
    must not offer active variables that a self-hosted user would expect to work."""
    example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    active = [
        line.strip()
        for line in example.splitlines()
        if line.strip().startswith(("VIDNOTE_ASR_MODEL=", "VIDNOTE_ASR_COMPUTE_TYPE="))
    ]
    assert active == []


def test_read_secret_and_require_llm_key_support_file_secrets(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("VIDNOTE_LLM_KEY", raising=False)
    monkeypatch.delenv("VIDNOTE_LLM_KEY_FILE", raising=False)
    monkeypatch.delenv("VIDNOTE_LLM_KEY_LEARN", raising=False)
    monkeypatch.delenv("VIDNOTE_LLM_KEY_LEARN_FILE", raising=False)

    secret_file = tmp_path / "vidnote_llm_key.txt"
    secret_file.write_text(f"  {SECRET_SENTINEL}\n", encoding="utf-8")
    monkeypatch.setenv("VIDNOTE_LLM_KEY_FILE", str(secret_file))

    assert read_secret("VIDNOTE_LLM_KEY") == SECRET_SENTINEL
    assert require_llm_key("VIDNOTE_LLM_KEY") == SECRET_SENTINEL
    assert require_llm_key("VIDNOTE_LLM_KEY_LEARN") == SECRET_SENTINEL

    # Setting both env and _FILE is rejected without leaking secret or path
    monkeypatch.setenv("VIDNOTE_LLM_KEY", "sk-conflict")
    with pytest.raises(RuntimeError) as exc_info:
        read_secret("VIDNOTE_LLM_KEY")
    assert SECRET_SENTINEL not in str(exc_info.value)
    assert "sk-conflict" not in str(exc_info.value)
    assert str(secret_file) not in str(exc_info.value)

    # Missing file never leaks filesystem path in error message
    monkeypatch.delenv("VIDNOTE_LLM_KEY", raising=False)
    missing = tmp_path / "missing_secret_dir" / "key.txt"
    monkeypatch.setenv("VIDNOTE_LLM_KEY_FILE", str(missing))
    with pytest.raises(RuntimeError) as missing_exc:
        read_secret("VIDNOTE_LLM_KEY")
    assert str(missing) not in str(missing_exc.value)


def test_resolve_database_url_handles_special_chars_and_file_secret(tmp_path, monkeypatch) -> None:
    for var in (
        "VIDNOTE_DATABASE_URL",
        "VIDNOTE_DATABASE_URL_FILE",
        "VIDNOTE_POSTGRES_HOST",
        "VIDNOTE_POSTGRES_PASSWORD",
        "VIDNOTE_POSTGRES_PASSWORD_FILE",
        "VIDNOTE_POSTGRES_USER",
        "VIDNOTE_POSTGRES_DB",
        "VIDNOTE_POSTGRES_PORT",
    ):
        monkeypatch.delenv(var, raising=False)

    assert resolve_database_url() == ""

    pw_raw = "p@ss:w/rd?#%1_secret"
    pw_file = tmp_path / "pg_pw.txt"
    pw_file.write_text(pw_raw + "\n", encoding="utf-8")
    monkeypatch.setenv("VIDNOTE_POSTGRES_HOST", "postgres")
    monkeypatch.setenv("VIDNOTE_POSTGRES_PORT", "5432")
    monkeypatch.setenv("VIDNOTE_POSTGRES_USER", "vidnote_user")
    monkeypatch.setenv("VIDNOTE_POSTGRES_DB", "vidnote_db")
    monkeypatch.setenv("VIDNOTE_POSTGRES_PASSWORD_FILE", str(pw_file))

    url = resolve_database_url()
    assert not isinstance(url, str)
    assert url.drivername == "postgresql+psycopg"
    assert url.username == "vidnote_user"
    assert url.password == pw_raw
    assert url.host == "postgres"
    assert url.database == "vidnote_db"
    assert pw_raw not in url.render_as_string(hide_password=True)


def test_load_config_forbids_secrets_in_toml_and_base_url(tmp_path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    cfg_path = data_dir / "config.toml"

    for bad_key in ("api_key", "key", "token", "secret"):
        cfg_path.write_text(f'[llm]\n{bad_key} = "{SECRET_SENTINEL}"\n', encoding="utf-8")
        with pytest.raises(ValueError, match="禁止在 config.toml") as exc_info:
            load_config(tmp_path)
        assert SECRET_SENTINEL not in str(exc_info.value)

    cfg_path.write_text('[llm]\nmodel = "deepseek-flash"\n', encoding="utf-8")
    monkeypatch.setenv("VIDNOTE_LLM_BASE_URL", f"https://user:{SECRET_SENTINEL}@api.example.com/v1")
    with pytest.raises(ValueError, match="禁止包含用户名或密钥") as url_exc:
        load_config(tmp_path)
    assert SECRET_SENTINEL not in str(url_exc.value)

    monkeypatch.setenv("VIDNOTE_LLM_BASE_URL", "https://api.siliconflow.cn/v1")
    monkeypatch.setenv("VIDNOTE_LLM_MODEL", "Qwen/Qwen2.5-7B-Instruct")
    monkeypatch.setenv("VIDNOTE_ASR_MODEL", "small")
    cfg = load_config(tmp_path)
    assert cfg.llm_base_url == "https://api.siliconflow.cn/v1"
    assert cfg.llm_model == "Qwen/Qwen2.5-7B-Instruct"
    assert cfg.asr_model == "small"


def test_web_healthz_and_session_never_expose_secrets(tmp_path, monkeypatch) -> None:
    ws_id = str(uuid4())
    owner_id = str(uuid4())
    healthy = {"ok": True}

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
            if "FROM workspaces JOIN users" in sql:
                if not healthy["ok"]:
                    raise RuntimeError(f"db down {SECRET_SENTINEL}")
                return _Row(owner_id)
            return _Row(ws_id)

    class _Engine:
        @contextmanager
        def connect(self):
            yield _Conn()

    monkeypatch.setenv("VIDNOTE_LLM_KEY", SECRET_SENTINEL)
    app = web.create_app(
        _Engine(),
        media_root=tmp_path,
        workspace_id=ws_id,
        origin="http://127.0.0.1:8001",
        cleanup_interval=0,
        model_provider="api.deepseek.com",
    )
    with TestClient(app, base_url="http://127.0.0.1:8001") as client:
        r_ok = client.get("/healthz")
        assert r_ok.status_code == 200
        assert r_ok.json() == {"status": "ok"}
        assert COOKIE_ABSENT(r_ok)
        assert SECRET_SENTINEL not in r_ok.text

        r_bad_host = client.get("/healthz", headers={"Host": "evil.invalid"})
        assert r_bad_host.status_code == 421

        client.get("/")
        r_sess = client.get("/api/session")
        assert r_sess.status_code == 200
        assert r_sess.json()["model_provider"] == "api.deepseek.com"
        assert SECRET_SENTINEL not in r_sess.text

        healthy["ok"] = False
        r_fail = client.get("/healthz")
        assert r_fail.status_code == 503
        assert SECRET_SENTINEL not in r_fail.text


def COOKIE_ABSENT(response) -> bool:
    return "set-cookie" not in {k.lower() for k in response.headers.keys()}


def test_probe_health_bypasses_http_proxy_and_checks_host(monkeypatch) -> None:
    seen_hosts: list[str] = []
    status_code = {"code": 200}

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen_hosts.append(self.headers.get("Host", ""))
            self.send_response(status_code["code"])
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
        # Even with a broken HTTP_PROXY set, loopback health probe must bypass proxy
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        assert web.probe_health(port=port, origin=f"http://127.0.0.1:{port}") == 0
        assert seen_hosts[-1] == f"127.0.0.1:{port}"

        status_code["code"] = 503
        assert web.probe_health(port=port, origin=f"http://127.0.0.1:{port}") == 1

        # Non-loopback origin is rejected without probing
        assert web.probe_health(port=port, origin="https://public.example.com") == 1
    finally:
        server.shutdown()
        server.server_close()


def test_worker_and_web_cli_errors_never_log_secret_values(tmp_path, monkeypatch, caplog) -> None:
    caplog.set_level(logging.INFO)
    bad_file = tmp_path / "secret_dir_name" / "llm.key"
    monkeypatch.setenv("VIDNOTE_DATABASE_URL", f"postgresql+psycopg://vidnote:{SECRET_SENTINEL}@127.0.0.1:1/vidnote")
    monkeypatch.setenv("VIDNOTE_DATABASE_URL_FILE", str(bad_file))

    rc = worker.main(["--check"])
    assert rc == 2
    assert web.main(["--host", "192.168.1.10"]) == 1

    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert SECRET_SENTINEL not in logged
    assert "secret_dir_name" not in logged


def test_compose_dockerfile_and_ignore_security_contracts() -> None:
    compose = yaml.safe_load((REPO_ROOT / "compose.yaml").read_text(encoding="utf-8"))
    overlay = yaml.safe_load((REPO_ROOT / "compose.secrets.yaml").read_text(encoding="utf-8"))
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    dockerignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")

    services = compose["services"]
    assert {"postgres", "init", "web", "worker"} <= set(services)

    # Postgres must not publish ports to host; web must bind loopback 127.0.0.1 only
    assert "ports" not in services["postgres"]
    web_ports = services["web"]["ports"]
    assert web_ports and all(str(p).startswith("127.0.0.1:") for p in web_ports)

    # API/init must never receive model API keys in either env or secrets mode
    for svc_name in ("web", "init"):
        env_keys = set((services[svc_name].get("environment") or {}).keys())
        overlay_env_keys = set((overlay["services"][svc_name].get("environment") or {}).keys())
        svc_secrets = set(overlay["services"][svc_name].get("secrets") or [])
        assert "VIDNOTE_LLM_KEY" not in env_keys | overlay_env_keys
        assert "VIDNOTE_LLM_KEY_FILE" not in env_keys | overlay_env_keys
        assert "vidnote_llm_key" not in svc_secrets

    # Worker receives model key and drops Linux capabilities
    assert "vidnote_llm_key" in set(overlay["services"]["worker"]["secrets"])

    # Hosted worker fixes the local ASR model/compute inside the media child process.
    # Compose must not expose those two knobs; provider/cloud settings are honored.
    worker_env_keys = set((services["worker"].get("environment") or {}).keys())
    assert not {"VIDNOTE_ASR_MODEL", "VIDNOTE_ASR_COMPUTE_TYPE"} & worker_env_keys
    for svc_name in ("init", "web", "worker"):
        assert services[svc_name].get("cap_drop") == ["ALL"]
        assert "no-new-privileges:true" in services[svc_name].get("security_opt", [])

    # Healthchecks and persistent volumes on stateful/runtime services
    for svc_name in ("postgres", "web", "worker"):
        assert "healthcheck" in services[svc_name]
    assert {"vidnote_postgres_data", "vidnote_private_media", "vidnote_app_data", "vidnote_model_cache"} <= set(
        compose["volumes"]
    )

    # Non-root image without baked-in LLM keys
    assert "USER 10001:10001" in dockerfile
    assert "VIDNOTE_LLM_KEY" not in dockerfile

    # Ignore files protect .env and secrets/ from git commits and Docker build context
    assert {".env", ".env.*", "secrets", "data"} <= {line.strip() for line in dockerignore}
    assert {".env", ".env.*", "!.env.example", "secrets/"} <= {line.strip() for line in gitignore}
    assert "sk-" not in env_example
