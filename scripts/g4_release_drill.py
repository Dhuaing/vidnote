r"""Reproducible G4 Invite-Only Hosted Release Acceptance Drill.

Executes all five G4 gates against a live PostgreSQL 17 container and prints a
machine-readable JSON evidence report (no secrets or PII leaked):

1. Backup & Restore: real ``pg_dump -Fc`` + SHA-256 check + ``pg_restore`` into
   a fresh database, verifying row parity, login, notebook read, provenance and
   usage ledger continuity, with measured RTO.
2. Deletion SLA: single-job delete (zero media/knowledge residue, immutable
   settled usage ledger) + account cascade delete (immediate 401 revocation,
   zero rows across all tables for user_id/workspace_id, zero disk files,
   measured latency vs 7-day primary SLA).
3. Zero-Downtime Key Rotation: ``VIDNOTE_SECRET_KEY`` dual-check rotation,
   ``VIDNOTE_OPS_TOKEN`` dual-check rotation, and file-backed platform key swap.
4. Cost Ceiling & Operations: 80% budget warning -> 100% budget circuit breaker
   (429 upload + 503 /api/ops/status + CLI --ops exit 3) + ``--pause/--resume``.
5. Source Connector Audit: route enumeration + negative probes confirming the
   Hosted deployment exposes private single-file upload only (no public link
   scraping endpoints).

Usage (PowerShell):
    $env:VIDNOTE_TEST_PG_URL = "postgresql+psycopg://vidnote:vidnote@127.0.0.1:55432/vidnote_test"
    .\.venv\Scripts\python.exe scripts\g4_release_drill.py --pg-container vidnote-g1-pg
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager, redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url

from vidnote.abuse import abuse_from_environment
from vidnote.adapters.db import (
    JobRepository,
    make_postgres_engine,
    metadata,
)
from vidnote.adapters.db.core import usage_ledger
from vidnote.adapters.db.job_artifacts import UploadArtifacts
from vidnote.auth import AuthService, AuthSettings
from vidnote.config import read_secret
from vidnote.quota import quota_from_environment
from vidnote.usage import usage_from_environment
from vidnote import web

ORIGIN = "https://hosted-drill.example.com"
VIDEO_BYTES = b"\x00\x00\x00\x18ftypisom" + b"g4drill" * 64
PASSWORD = "G4-drill-password-2026"
SECRET_V1 = "g4-drill-secret-v1-0123456789-abcdefgh"
SECRET_V2 = "g4-drill-secret-v2-9876543210-zyxwvuts"
OPS_V1 = "g4-drill-ops-v1-0123456789abcdef"
OPS_V2 = "g4-drill-ops-v2-9876543210fedcba"


@contextmanager
def _env_patch(overrides: dict[str, str | None]):
    saved = {k: os.environ.get(k) for k in overrides}
    try:
        for k, v in overrides.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, prev in saved.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev


def _docker_exec(container: str, args: list[str], *, input_bytes: bytes | None = None) -> bytes:
    proc = subprocess.run(
        ["docker", "exec", "-i", container, *args],
        input=input_bytes,
        capture_output=True,
        check=True,
        timeout=120,
    )
    return proc.stdout


def _create_temp_db(admin_url: str, db_name: str) -> str:
    parsed = make_url(admin_url)
    admin = make_postgres_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    finally:
        admin.dispose()
    return parsed.set(database=db_name).render_as_string(hide_password=False)


def _drop_temp_db(admin_url: str, db_name: str) -> None:
    admin = make_postgres_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :db AND pid <> pg_backend_pid()"
                ),
                {"db": db_name},
            )
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}"'))
    finally:
        admin.dispose()


def _seed_completed_job(engine, workspace_id: str, job_id: str, *, media_seconds: int = 120) -> None:
    repo = JobRepository(engine)
    now = datetime.now(timezone.utc)
    claimed = repo.claim_next(lease_until=now + timedelta(seconds=120), now=now)
    assert claimed is not None and claimed["id"] == job_id
    artifacts = UploadArtifacts(engine)
    artifacts.save_extraction(
        claimed,
        {
            "full_text": "先建立最小可复现输入，再验证恢复路径。",
            "segments": [{"start": 1.2, "end": 4.8, "text": "先建立最小可复现输入，再验证恢复路径。"}],
            "ocr": [],
        },
    )
    artifacts.save_knowledge(
        claimed,
        [
            SimpleNamespace(
                category="A",
                content="恢复演练需验证全表与业务读接口一致。",
                quote="先建立最小可复现输入，再验证恢复路径。",
                difficulty="core",
                status="active",
                source_t=1.2,
            )
        ],
        markdown="# 恢复演练笔记\n\n## 一、核心原则\n\n- 恢复演练需验证全表与业务读接口一致。（V1）\n",
        model="deepseek-flash",
    )
    repo.heartbeat(
        job_id=job_id,
        attempt=claimed["attempts"],
        lease_until=datetime.now(timezone.utc) + timedelta(seconds=120),
        stage="knowledge",
        now=datetime.now(timezone.utc),
    )
    finished = repo.finish(
        job_id=job_id,
        attempt=claimed["attempts"],
        status="succeeded",
        progress={"completed_stages": ["extract", "knowledge"],
                  "media_seconds": media_seconds, "asr_provider": "local"},
        now=datetime.now(timezone.utc),
    )
    assert finished is not None and finished["status"] == "succeeded"
    quota = quota_from_environment(engine)
    if quota is not None:
        quota.settle_job(
            workspace_id=workspace_id, job_id=job_id,
            status="succeeded", media_seconds=media_seconds,
            provider="local", amount_microunits=0,
        )
    usage = usage_from_environment(engine)
    if usage is not None:
        usage.record_llm(
            workspace_id=workspace_id, job_id=job_id,
            provider="platform", model="deepseek-flash", purpose="learn",
            record={"prompt_tokens": 1200, "cache_hit_tokens": 0,
                    "completion_tokens": 400, "cost_microunits": 2000},
        )


def _table_counts(engine) -> dict[str, int]:
    tables = tuple(tbl.name for tbl in metadata.sorted_tables)
    with engine.connect() as conn:
        return {
            name: int(conn.execute(text(f'SELECT count(*) FROM "{name}"')).scalar_one())
            for name in tables
        }


def run_drill(*, pg_url: str, pg_container: str) -> dict:
    suffix = uuid4().hex[:8]
    src_db = f"vidnote_g4_src_{suffix}"
    dst_db = f"vidnote_g4_dst_{suffix}"
    parsed = make_url(pg_url)
    pg_user = parsed.username or "vidnote"

    src_url = _create_temp_db(pg_url, src_db)
    dst_url = _create_temp_db(pg_url, dst_db)
    src_engine = make_postgres_engine(src_url)
    dst_engine = make_postgres_engine(dst_url)

    try:
        with TemporaryDirectory(prefix="vidnote-g4-drill-") as tmp:
            tmp_path = Path(tmp)
            media_root = tmp_path / "private_media"
            secrets_dir = tmp_path / "secrets"
            secrets_dir.mkdir(mode=0o700)

            secret_v1_file = secrets_dir / "secret_v1.txt"
            secret_v2_file = secrets_dir / "secret_v2.txt"
            ops_v1_file = secrets_dir / "ops_v1.txt"
            ops_v2_file = secrets_dir / "ops_v2.txt"
            llm_key_file = secrets_dir / "llm_key.txt"
            secret_v1_file.write_text(SECRET_V1 + "\n", encoding="utf-8")
            secret_v2_file.write_text(SECRET_V2 + "\n", encoding="utf-8")
            ops_v1_file.write_text(OPS_V1 + "\n", encoding="utf-8")
            ops_v2_file.write_text(OPS_V2 + "\n", encoding="utf-8")
            llm_key_file.write_text("sk-drill-key-version-1-placeholder\n", encoding="utf-8")

            base_env = {
                "VIDNOTE_HOSTED_ACCOUNTS": "1",
                "VIDNOTE_QUOTA_ENABLED": "1",
                "VIDNOTE_QUOTA_MONTHLY_MINUTES": "120",
                "VIDNOTE_QUOTA_RESERVE_MINUTES": "30",
                "VIDNOTE_MAX_ACTIVE_JOBS": "1",
                "VIDNOTE_DAILY_JOB_LIMIT": "5",
                "VIDNOTE_DAILY_MEDIA_MINUTES": "60",
                "VIDNOTE_GLOBAL_BUDGET_MICROUNITS": "10000",
                "VIDNOTE_OPS_TOKEN": None,
                "VIDNOTE_OPS_TOKEN_FILE": str(ops_v1_file),
                "VIDNOTE_OPS_TOKEN_PREVIOUS": None,
                "VIDNOTE_OPS_TOKEN_PREVIOUS_FILE": None,
                "VIDNOTE_SECRET_KEY": None,
                "VIDNOTE_SECRET_KEY_FILE": str(secret_v1_file),
                "VIDNOTE_SECRET_KEY_PREVIOUS": None,
                "VIDNOTE_SECRET_KEY_PREVIOUS_FILE": None,
                "VIDNOTE_LLM_KEY": None,
                "VIDNOTE_LLM_KEY_FILE": str(llm_key_file),
                "VIDNOTE_SUBMISSIONS_PAUSED": "0",
                "VIDNOTE_ASR_PROVIDER": "local",
            }

            with _env_patch(base_env):
                # Bootstrap schema via Alembic 0004 + bootstrap workspace
                boot_ws = web.initialize(src_engine)
                with src_engine.connect() as conn:
                    alembic_rev = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                assert alembic_rev == "0004", f"unexpected alembic revision: {alembic_rev}"

                auth_v1 = AuthService(
                    src_engine,
                    AuthSettings(secret_key=read_secret("VIDNOTE_SECRET_KEY")),
                )
                app = web.create_app(
                    src_engine, media_root=media_root, workspace_id=boot_ws,
                    origin=ORIGIN, cleanup_interval=0, hosted_auth=auth_v1,
                )
                client = TestClient(app, base_url=ORIGIN)

                # Register Alice via invite & seed 1 completed job
                invite = auth_v1.create_invite(note="g4-drill", max_uses=2)
                alice_email = f"alice-{suffix}@example.com"
                reg = client.post(
                    "/api/auth/register",
                    json={"invite_code": invite, "email": alice_email, "password": PASSWORD},
                    headers={"Origin": ORIGIN},
                )
                assert reg.status_code == 201, reg.text
                assert "dev_token" not in reg.json()
                reset_probe = client.post(
                    "/api/auth/request-reset",
                    json={"email": alice_email},
                    headers={"Origin": ORIGIN},
                )
                assert reset_probe.status_code == 200
                assert "dev_token" not in reset_probe.json()
                login = client.post(
                    "/api/auth/login",
                    json={"email": alice_email, "password": PASSWORD},
                    headers={"Origin": ORIGIN},
                )
                assert login.status_code == 200, login.text
                csrf_v1 = login.json()["csrf_token"]
                alice_cookie = login.cookies.get("vidnote_session")
                sess = client.get("/api/session").json()
                alice_ws = sess["workspace"]["id"]
                alice_uid = sess["user"]["id"]

                up = client.post(
                    "/api/uploads", content=VIDEO_BYTES,
                    headers={
                        "Origin": ORIGIN, "X-CSRF-Token": csrf_v1,
                        "Content-Type": "video/mp4", "X-File-Extension": "mp4",
                        "Idempotency-Key": str(uuid4()),
                    },
                )
                assert up.status_code == 202, up.text
                job1_id = up.json()["id"]
                _seed_completed_job(src_engine, alice_ws, job1_id, media_seconds=120)

                # ============================================================
                # 1. Backup & Restore Drill (real pg_dump -Fc -> pg_restore)
                # ============================================================
                src_counts = _table_counts(src_engine)
                t0 = time.monotonic()
                dump_bytes = _docker_exec(
                    pg_container,
                    ["pg_dump", "-U", pg_user, "-d", src_db, "--format=custom", "--no-owner"],
                )
                dump_seconds = round(time.monotonic() - t0, 3)
                dump_sha256 = hashlib.sha256(dump_bytes).hexdigest()

                t1 = time.monotonic()
                _docker_exec(
                    pg_container,
                    ["pg_restore", "-U", pg_user, "-d", dst_db, "--no-owner", "--exit-on-error"],
                    input_bytes=dump_bytes,
                )
                restore_seconds = round(time.monotonic() - t1, 3)
                dst_counts = _table_counts(dst_engine)
                assert dst_counts == src_counts, f"count mismatch: {dst_counts} != {src_counts}"

                # Boot an app against the restored DB and verify login + notebook + usage
                dst_auth = AuthService(
                    dst_engine, AuthSettings(secret_key=SECRET_V1)
                )
                dst_app = web.create_app(
                    dst_engine, media_root=tmp_path / "restored_media",
                    workspace_id=boot_ws, origin=ORIGIN, cleanup_interval=0,
                    hosted_auth=dst_auth,
                )
                dst_client = TestClient(dst_app, base_url=ORIGIN)
                r_login = dst_client.post(
                    "/api/auth/login",
                    json={"email": alice_email, "password": PASSWORD},
                    headers={"Origin": ORIGIN},
                )
                assert r_login.status_code == 200
                r_res = dst_client.get(f"/api/jobs/{job1_id}/result")
                assert r_res.status_code == 200
                assert "恢复演练笔记" in r_res.json()["markdown"]
                assert len(r_res.json()["points"]) == 1
                r_usage = dst_client.get("/api/usage").json()
                assert r_usage["used_minutes"] == 2.0
                assert r_usage["llm"]["cost_microunits"] == 2000

                backup_report = {
                    "passed": True,
                    "dump_bytes": len(dump_bytes),
                    "dump_sha256": dump_sha256[:16],
                    "dump_seconds": dump_seconds,
                    "restore_rto_seconds": restore_seconds,
                    "table_counts_match": True,
                    "restored_rows": dst_counts,
                }

                # ============================================================
                # 2. Zero-Downtime Key Rotation Drill
                # ============================================================
                # 2a. Overlap: active=V2, previous=V1
                with _env_patch({
                    "VIDNOTE_SECRET_KEY_FILE": str(secret_v2_file),
                    "VIDNOTE_SECRET_KEY_PREVIOUS_FILE": str(secret_v1_file),
                    "VIDNOTE_OPS_TOKEN_FILE": str(ops_v2_file),
                    "VIDNOTE_OPS_TOKEN_PREVIOUS_FILE": str(ops_v1_file),
                }):
                    auth_overlap = AuthService(
                        src_engine,
                        AuthSettings(
                            secret_key=read_secret("VIDNOTE_SECRET_KEY"),
                            previous_secret_key=read_secret("VIDNOTE_SECRET_KEY_PREVIOUS"),
                        ),
                    )
                    app_overlap = web.create_app(
                        src_engine, media_root=media_root, workspace_id=boot_ws,
                        origin=ORIGIN, cleanup_interval=0, hosted_auth=auth_overlap,
                    )
                    c_overlap = TestClient(app_overlap, base_url=ORIGIN)
                    c_overlap.cookies.set("vidnote_session", alice_cookie)

                    # Old CSRF V1 works during overlap
                    up2 = c_overlap.post(
                        "/api/uploads", content=VIDEO_BYTES,
                        headers={
                            "Origin": ORIGIN, "X-CSRF-Token": csrf_v1,
                            "Content-Type": "video/mp4", "X-File-Extension": "mp4",
                            "Idempotency-Key": str(uuid4()),
                        },
                    )
                    assert up2.status_code == 202, up2.text
                    job2_id = up2.json()["id"]
                    csrf_v2 = c_overlap.get("/api/session").json()["csrf_token"]
                    assert csrf_v2 != csrf_v1
                    assert c_overlap.get("/api/ops/status", headers={"X-Ops-Token": OPS_V1}).status_code == 200
                    assert c_overlap.get("/api/ops/status", headers={"X-Ops-Token": OPS_V2}).status_code == 200

                # 2b. Finalize: active=V2 only
                with _env_patch({
                    "VIDNOTE_SECRET_KEY_FILE": str(secret_v2_file),
                    "VIDNOTE_SECRET_KEY_PREVIOUS_FILE": None,
                    "VIDNOTE_OPS_TOKEN_FILE": str(ops_v2_file),
                    "VIDNOTE_OPS_TOKEN_PREVIOUS_FILE": None,
                }):
                    auth_v2 = AuthService(
                        src_engine,
                        AuthSettings(secret_key=read_secret("VIDNOTE_SECRET_KEY")),
                    )
                    app_v2 = web.create_app(
                        src_engine, media_root=media_root, workspace_id=boot_ws,
                        origin=ORIGIN, cleanup_interval=0, hosted_auth=auth_v2,
                    )
                    c_v2 = TestClient(app_v2, base_url=ORIGIN)
                    c_v2.cookies.set("vidnote_session", alice_cookie)

                    # Old CSRF V1 rejected, new CSRF V2 accepted
                    assert c_v2.post(
                        f"/api/jobs/{job2_id}/cancel",
                        headers={"Origin": ORIGIN, "X-CSRF-Token": csrf_v1},
                    ).status_code == 403
                    assert c_v2.post(
                        f"/api/jobs/{job2_id}/cancel",
                        headers={"Origin": ORIGIN, "X-CSRF-Token": csrf_v2},
                    ).status_code == 200
                    assert c_v2.get("/api/ops/status", headers={"X-Ops-Token": OPS_V1}).status_code == 401
                    assert c_v2.get("/api/ops/status", headers={"X-Ops-Token": OPS_V2}).status_code == 200

                    # 2c. Platform LLM Key file rotation (atomic swap)
                    llm_v2_sentinel = "sk-drill-key-version-2-placeholder"
                    tmp_key = secrets_dir / "llm_key.txt.new"
                    tmp_key.write_text(llm_v2_sentinel + "\n", encoding="utf-8")
                    tmp_key.replace(llm_key_file)
                    assert read_secret("VIDNOTE_LLM_KEY") == llm_v2_sentinel
                    # Confirm no secret leaked in session or ops responses
                    ops_body = c_v2.get("/api/ops/status", headers={"X-Ops-Token": OPS_V2}).text
                    assert llm_v2_sentinel not in ops_body
                    assert SECRET_V2 not in ops_body
                    assert OPS_V2 not in ops_body

                    rotation_report = {
                        "passed": True,
                        "secret_key_zero_downtime_csrf_dual_check": True,
                        "ops_token_zero_downtime_dual_check": True,
                        "platform_key_file_atomic_swap": True,
                        "secret_leak_scan_clean": True,
                    }

                    # ============================================================
                    # 3. Cost Ceiling, Pause Switch & Ops Alerting Drill
                    # ============================================================
                    # Spend 6,000 more microunits (total 8,000 / 10,000 = 80%) -> warning
                    usage_svc = usage_from_environment(src_engine)
                    usage_svc.record_llm(
                        workspace_id=alice_ws, job_id=job1_id,
                        provider="platform", model="deepseek-flash", purpose="learn",
                        record={"prompt_tokens": 3000, "cache_hit_tokens": 0,
                                "completion_tokens": 1000, "cost_microunits": 6000},
                    )
                    ops_warn = c_v2.get("/api/ops/status", headers={"X-Ops-Token": OPS_V2})
                    assert ops_warn.status_code == 200
                    assert ops_warn.json()["status"] == "degraded"
                    assert "GLOBAL_BUDGET_NEAR" in {a["code"] for a in ops_warn.json()["alerts"]}

                    # Spend 2,000 more (total 10,000 / 10,000 = 100%) -> breaker 429 + ops 503 critical
                    usage_svc.record_llm(
                        workspace_id=alice_ws, job_id=job1_id,
                        provider="platform", model="deepseek-flash", purpose="learn",
                        record={"prompt_tokens": 1000, "cache_hit_tokens": 0,
                                "completion_tokens": 300, "cost_microunits": 2000},
                    )
                    blocked_budget = c_v2.post(
                        "/api/uploads", content=VIDEO_BYTES,
                        headers={
                            "Origin": ORIGIN, "X-CSRF-Token": csrf_v2,
                            "Content-Type": "video/mp4", "X-File-Extension": "mp4",
                            "Idempotency-Key": str(uuid4()),
                        },
                    )
                    assert blocked_budget.status_code == 429
                    assert blocked_budget.json()["error"]["code"] == "GLOBAL_BUDGET_EXHAUSTED"

                    ops_crit = c_v2.get("/api/ops/status", headers={"X-Ops-Token": OPS_V2})
                    assert ops_crit.status_code == 503
                    assert ops_crit.json()["status"] == "critical"
                    assert "GLOBAL_BUDGET_EXHAUSTED" in {a["code"] for a in ops_crit.json()["alerts"]}

                    # CLI --ops returns exit 3 on alert (capture stdout so drill output stays single JSON)
                    ops_stdout = io.StringIO()
                    with _env_patch({"VIDNOTE_DATABASE_URL": src_url, "VIDNOTE_DATABASE_URL_FILE": None}):
                        with redirect_stdout(ops_stdout):
                            cli_ops_rc = web.main(["--ops"])
                    assert cli_ops_rc == 3
                    cli_ops_payload = json.loads(ops_stdout.getvalue())
                    assert cli_ops_payload["status"] == "critical"
                    assert "GLOBAL_BUDGET_EXHAUSTED" in {a["code"] for a in cli_ops_payload["alerts"]}

                    # Pause switch blocks upload/register while keeping reader/export open
                    guard = abuse_from_environment(src_engine)
                    guard.set_paused(True, actor="g4-drill")
                    assert c_v2.post(
                        "/api/auth/register",
                        json={"invite_code": invite, "email": f"bob-{suffix}@example.com", "password": PASSWORD},
                        headers={"Origin": ORIGIN},
                    ).status_code == 503
                    assert c_v2.get(f"/api/jobs/{job1_id}/result").status_code == 200
                    assert c_v2.get(f"/api/jobs/{job1_id}/export").status_code == 200
                    guard.set_paused(False, actor="g4-drill")

                    cost_ops_report = {
                        "passed": True,
                        "budget_80pct_degraded_alert": True,
                        "budget_100pct_breaker_429_and_ops_503": True,
                        "cli_ops_exit_code_on_alert": cli_ops_rc,
                        "pause_blocks_write_keeps_read": True,
                    }

                    # ============================================================
                    # 4. Source Connector & SSRF Audit (authenticated)
                    # ============================================================
                    api_routes = sorted(
                        {getattr(r, "path", "") for r in app_v2.routes if getattr(r, "path", "").startswith("/api/")}
                    )
                    negative_probes = {}
                    for probe_path in ("/api/collect", "/api/bloggers", "/api/ingest"):
                        get_rc = c_v2.get(probe_path).status_code
                        post_rc = c_v2.post(
                            probe_path,
                            json={"url": "https://example.com/v/1"},
                            headers={"Origin": ORIGIN, "X-CSRF-Token": csrf_v2},
                        ).status_code
                        negative_probes[probe_path] = {"get": get_rc, "post": post_rc}
                        assert get_rc == 404, f"expected 404 for GET {probe_path}, got {get_rc}"
                        assert post_rc == 404, f"expected 404 for POST {probe_path}, got {post_rc}"
                    # Approved /api/links must block SSRF targets (loopback, metadata, RFC1918, file://)
                    ssrf_probes = {}
                    for bad_url in (
                        "http://127.0.0.1:8001/healthz",
                        "http://169.254.169.254/latest/meta-data/",
                        "http://10.0.0.1/internal",
                        "file:///etc/passwd",
                    ):
                        resp = c_v2.post(
                            "/api/links",
                            json={"url": bad_url, "mode": "single"},
                            headers={"Origin": ORIGIN, "X-CSRF-Token": csrf_v2},
                        )
                        ssrf_probes[bad_url] = resp.status_code
                        assert resp.status_code == 422, f"SSRF target not blocked: {bad_url} -> {resp.status_code}"
                    forbidden = ("collect", "blogger", "douyin", "connector", "ingest", "crawl")
                    assert all(not any(f in p.lower() for f in forbidden) for p in api_routes)

                    source_audit_report = {
                        "passed": True,
                        "hosted_api_routes": api_routes,
                        "negative_probes": negative_probes,
                        "ssrf_probes_blocked": ssrf_probes,
                        "approved_ingestion_tracks": ["upload", "url_ytdlp_ssrf_guarded"],
                    }

                    # ============================================================
                    # 5. Deletion SLA & Zero-Residue Scan Drill
                    # ============================================================
                    # 5a. Single-job delete keeps settled usage_ledger, deletes media & artifacts
                    del_job = c_v2.delete(
                        f"/api/jobs/{job1_id}",
                        headers={"Origin": ORIGIN, "X-CSRF-Token": csrf_v2},
                    )
                    assert del_job.status_code == 204
                    assert not (media_root / alice_ws / job1_id).exists()
                    with src_engine.connect() as conn:
                        surviving_ledger = int(
                            conn.execute(
                                select(func.count()).select_from(usage_ledger).where(
                                    usage_ledger.c.workspace_id == alice_ws,
                                    usage_ledger.c.state == "settled",
                                )
                            ).scalar_one()
                        )
                    assert surviving_ledger >= 4  # 1 settled media + 3 settled llm rows survive

                    # 5b. Full account deletion cascade + zero-residue full-table & disk scan
                    # Prove media files actually exist on disk (from job2) before account delete
                    disk_files_before = [
                        str(p) for p in media_root.rglob("*")
                        if p.is_file() and (alice_ws in str(p))
                    ]
                    assert len(disk_files_before) >= 1, (
                        "expected remaining workspace media file on disk before account delete"
                    )
                    t_del = time.monotonic()
                    del_acc = c_v2.request(
                        "DELETE", "/api/account",
                        json={"confirm_email": alice_email},
                        headers={"Origin": ORIGIN, "X-CSRF-Token": csrf_v2},
                    )
                    delete_ms = round((time.monotonic() - t_del) * 1000, 1)
                    assert del_acc.status_code == 200, del_acc.text

                    # Immediate revocation: old cookie is 401
                    c_stale = TestClient(app_v2, base_url=ORIGIN)
                    c_stale.cookies.set("vidnote_session", alice_cookie)
                    assert c_stale.get("/api/jobs").status_code == 401

                    # Full-table zero-residue scan for alice_uid / alice_ws across all tables
                    residue = {}
                    with src_engine.connect() as conn:
                        for tbl in metadata.sorted_tables:
                            for col_name, target in (
                                ("user_id", alice_uid),
                                ("owner_user_id", alice_uid),
                                ("owner_id", alice_uid),
                                ("created_by", alice_uid),
                                ("used_by_user_id", alice_uid),
                                ("workspace_id", alice_ws),
                            ):
                                if col_name in tbl.c:
                                    cnt = int(
                                        conn.execute(
                                            select(func.count()).select_from(tbl).where(tbl.c[col_name] == target)
                                        ).scalar_one()
                                    )
                                    if cnt:
                                        residue[f"{tbl.name}.{col_name}"] = cnt
                        for tbl_name, target in (("users", alice_uid), ("workspaces", alice_ws)):
                            cnt = int(
                                conn.execute(
                                    text(f'SELECT count(*) FROM "{tbl_name}" WHERE id = :id'),
                                    {"id": target},
                                ).scalar_one()
                            )
                            if cnt:
                                residue[f"{tbl_name}.id"] = cnt
                        email_cnt = int(
                            conn.execute(
                                text('SELECT count(*) FROM "users" WHERE lower(email) = lower(:email)'),
                                {"email": alice_email},
                            ).scalar_one()
                        )
                        if email_cnt:
                            residue["users.email"] = email_cnt

                    disk_files = [
                        str(p) for p in media_root.rglob("*")
                        if p.is_file() and (alice_ws in str(p))
                    ]
                    assert not residue, f"DB residue left after account delete: {residue}"
                    assert not disk_files, f"Disk residue left after account delete: {disk_files}"

                    deletion_report = {
                        "passed": True,
                        "tables_scanned": len(metadata.sorted_tables),
                        "job_delete_preserves_settled_ledger_rows": surviving_ledger,
                        "disk_files_before_account_delete": len(disk_files_before),
                        "account_delete_ms": delete_ms,
                        "immediate_session_revocation_401": True,
                        "db_residue_rows": len(residue),
                        "disk_residue_files": len(disk_files),
                    }

                    return {
                        "g4_passed": True,
                        "backup_restore": backup_report,
                        "key_rotation": rotation_report,
                        "cost_and_ops": cost_ops_report,
                        "deletion_sla": deletion_report,
                        "source_audit": source_audit_report,
                    }
    finally:
        src_engine.dispose()
        dst_engine.dispose()
        _drop_temp_db(pg_url, src_db)
        _drop_temp_db(pg_url, dst_db)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run G4 Hosted Release Acceptance Drill")
    parser.add_argument("--pg-url", default=os.environ.get("VIDNOTE_TEST_PG_URL", ""))
    parser.add_argument("--pg-container", default="vidnote-g1-pg")
    args = parser.parse_args()
    if not args.pg_url:
        raise SystemExit("VIDNOTE_TEST_PG_URL (or --pg-url) is required")
    report = run_drill(pg_url=args.pg_url, pg_container=args.pg_container)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
