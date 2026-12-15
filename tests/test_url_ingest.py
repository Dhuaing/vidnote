"""Tests for SSRF-safe video URL & collection ingestion (Self-Hosted unlimited vs Hosted capped)."""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from vidnote.adapters.db import (
    JobRepository,
    UserRepository,
    WorkspaceRepository,
    create_schema,
    make_postgres_engine,
)
from vidnote.adapters.db.job_artifacts import UploadArtifacts
from vidnote.adapters.media.private_store import PrivateMediaStore
from vidnote.application.jobs import JobWorker
from vidnote.application.uploads import UrlPipeline
from vidnote.auth import AuthService, AuthSettings
from vidnote.extract.url_ingest import (
    UrlIngestPolicy,
    UrlIngestRejected,
    extract_url_from_text,
    url_ingest_policy_from_environment,
    validate_public_url,
)
from vidnote import web

SECRET = "url-ingest-test-secret-0123456789-abcdef"
PASSWORD = "correct-horse-1"
FAKE_MP4 = b"\x00\x00\x00\x18ftypisom" + b"vidnote" * 16


def test_extract_url_from_douyin_and_bilibili_share_text() -> None:
    douyin_share = "4.82 复制打开抖音，看看【示例作品】学会拆解工作流 https://v.douyin.com/iRNBho6u/ 03/12"
    assert extract_url_from_text(douyin_share) == "https://v.douyin.com/iRNBho6u/"

    bili_share = "推荐这个视频（https://www.bilibili.com/video/BV1xx411c7mD）。"
    assert extract_url_from_text(bili_share) == "https://www.bilibili.com/video/BV1xx411c7mD"

    with pytest.raises(UrlIngestRejected) as exc:
        extract_url_from_text("这里没有任何链接")
    assert exc.value.code == "INVALID_URL"


def test_validate_public_url_blocks_ssrf_and_allows_public_ip() -> None:
    blocked = (
        "file:///etc/passwd",
        "ftp://example.com/v.mp4",
        "javascript:alert(1)",
        "https://user:pass@example.com/v.mp4",
        "http://localhost/healthz",
        "http://sub.localhost/a",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://127.0.0.1:8001/healthz",
        "http://10.0.0.5/internal",
        "http://172.16.0.1/internal",
        "http://192.168.1.1/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.1/cgnat",
        "http://[::1]/loopback",
    )
    for bad in blocked:
        with pytest.raises(UrlIngestRejected):
            validate_public_url(bad, resolve_dns=False)

    # DNS rebinding / hostname resolving to private IP must also be blocked
    with pytest.raises(UrlIngestRejected) as exc:
        validate_public_url(
            "https://evil-rebind.example.com/video",
            resolve_dns=True,
            resolver=lambda host, port: ["169.254.169.254"],
        )
    assert exc.value.code == "UNSAFE_URL"

    # Public routable IP passes cleanly
    ok = validate_public_url(
        "https://www.bilibili.com/video/BV1xx411c7mD",
        resolve_dns=True,
        resolver=lambda host, port: ["93.184.216.34"],
    )
    assert ok == "https://www.bilibili.com/video/BV1xx411c7mD"


def test_url_ingest_policy_hosted_cap_vs_selfhosted_unlimited(monkeypatch) -> None:
    monkeypatch.delenv("VIDNOTE_URL_INGEST_ENABLED", raising=False)
    monkeypatch.delenv("VIDNOTE_HOSTED_COLLECTION_MAX_VIDEOS", raising=False)
    monkeypatch.delenv("VIDNOTE_SELFHOSTED_COLLECTION_MAX_VIDEOS", raising=False)

    policy = url_ingest_policy_from_environment()
    assert policy.enabled is True
    assert policy.collection_cap(hosted=True) == 10
    assert policy.collection_cap(hosted=False) is None

    monkeypatch.setenv("VIDNOTE_HOSTED_COLLECTION_MAX_VIDEOS", "5")
    policy2 = url_ingest_policy_from_environment()
    assert policy2.collection_cap(hosted=True) == 5
    assert policy2.collection_cap(hosted=False) is None


def test_pg_url_ingest_selfhosted_unlimited_vs_hosted_capped_and_worker_fetch(
    tmp_path, monkeypatch
) -> None:
    url = os.environ.get("VIDNOTE_TEST_PG_URL")
    if not url:
        pytest.skip("set VIDNOTE_TEST_PG_URL to run URL ingest PG test")

    schema = "url_ing_" + uuid4().hex
    admin = make_postgres_engine(url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = make_postgres_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        create_schema(engine)
        owner = UserRepository(engine).create(
            email=f"self-{uuid4().hex[:8]}@localhost.invalid", password_hash="!local!"
        )
        ws = WorkspaceRepository(engine).create(owner_user_id=owner["id"], name="local")

        fake_entries = [
            {"url": f"https://www.bilibili.com/video/BV1test{i:04d}", "title": f"系列教程第 {i} 讲"}
            for i in range(1, 16)
        ]

        def fake_discover(src_url: str, *, max_videos=None, timeout=45.0, cookies_file=None):
            return fake_entries[:max_videos] if max_videos else list(fake_entries)

        def fake_validate(raw_url: str) -> str:
            return validate_public_url(
                raw_url, resolve_dns=True, resolver=lambda host, port: ["93.184.216.34"]
            )

        # ---- 1. Self-Hosted: collection has NO cap (admits all 15 videos into queue) ----
        for k in (
            "VIDNOTE_QUOTA_ENABLED",
            "VIDNOTE_MAX_ACTIVE_JOBS",
            "VIDNOTE_DAILY_JOB_LIMIT",
            "VIDNOTE_MONTHLY_JOB_LIMIT",
            "VIDNOTE_HOSTED_COLLECTION_MAX_VIDEOS",
            "VIDNOTE_SELFHOSTED_COLLECTION_MAX_VIDEOS",
            "VIDNOTE_URL_INGEST_ENABLED",
        ):
            monkeypatch.delenv(k, raising=False)

        self_app = web.create_app(
            engine,
            media_root=tmp_path / "self_media",
            workspace_id=ws["id"],
            cleanup_interval=0,
            url_discoverer=fake_discover,
            url_validator=fake_validate,
        )
        sc = TestClient(self_app, base_url="http://127.0.0.1:8001")
        sc.get("/")
        s_sess = sc.get("/api/session").json()
        assert s_sess["capabilities"]["url_ingest"] is True
        assert s_sess["capabilities"]["collection_max_videos"] is None
        s_csrf = s_sess["csrf_token"]

        # SSRF blocked even in self-hosted mode
        bad = sc.post(
            "/api/links",
            json={"text": "http://127.0.0.1:8001/healthz", "mode": "single"},
            headers={"Origin": "http://127.0.0.1:8001", "X-CSRF-Token": s_csrf},
        )
        assert bad.status_code == 422
        assert bad.json()["error"]["code"] == "UNSAFE_URL"

        # Collection mode in self-hosted admits all 15 without cap
        col = sc.post(
            "/api/links",
            json={"text": "https://space.bilibili.com/12345", "mode": "collection"},
            headers={"Origin": "http://127.0.0.1:8001", "X-CSRF-Token": s_csrf},
        )
        assert col.status_code == 202, col.text
        body = col.json()
        assert body["admitted"] == 15
        assert body["total_discovered"] == 15
        assert body["max_videos"] is None
        assert len(sc.get("/api/jobs").json()["jobs"]) == 15

        # ---- 2. Worker executes fetch -> extract -> knowledge on a URL job ----
        job_id = body["jobs"][0]["id"]
        # Cancel jobs 1..14 so worker claims job 0 deterministically
        for extra in body["jobs"][1:]:
            sc.post(
                f"/api/jobs/{extra['id']}/cancel",
                headers={"Origin": "http://127.0.0.1:8001", "X-CSRF-Token": s_csrf},
            )

        artifacts = UploadArtifacts(engine)
        store_media = PrivateMediaStore(tmp_path / "self_media")

        def fake_fetcher(job, source_url: str, ctx) -> str:
            tmp_mp4 = tmp_path / f"dl-{job['id']}.mp4"
            tmp_mp4.write_bytes(FAKE_MP4)
            artifacts.register_media(
                job, tmp_mp4, store=store_media, extension="mp4", mime="video/mp4", size=len(FAKE_MP4)
            )
            return "真实抓取标题：高效复盘"

        def fake_extractor(job, media, ctx):
            assert media["media_type"] == "video/mp4"
            return {
                "full_text": "先定义验收标准，再逐步拆解执行。",
                "segments": [{"start": 2.0, "end": 5.0, "text": "先定义验收标准，再逐步拆解执行。"}],
                "ocr": [],
                "duration_seconds": 60,
                "asr_provider": "local",
            }

        class FakeLlm:
            usage_sink = None

            def chat_structured(self, *args, **kwargs):
                return SimpleNamespace(
                    points=[
                        SimpleNamespace(
                            category="A",
                            content="先定义验收标准再动手执行。",
                            quote="先定义验收标准，再逐步拆解执行。",
                            difficulty="core",
                            status="active",
                            source_t=2.0,
                        )
                    ]
                )

        # Patch extract_points_for_video via a direct monkeypatch on uploads module
        monkeypatch.setattr(
            "vidnote.application.uploads.extract_points_for_video",
            lambda *a, **kw: (
                "ok",
                [
                    SimpleNamespace(
                        category="A",
                        content="先定义验收标准再动手执行。",
                        quote="先定义验收标准，再逐步拆解执行。",
                        difficulty="core",
                        status="active",
                        source_t=2.0,
                    )
                ],
                {},
            ),
        )
        url_pipe = UrlPipeline(
            artifacts, fake_fetcher, fake_extractor, FakeLlm, model="test-model"
        )
        worker = JobWorker(
            JobRepository(engine),
            authorize=artifacts.authorize,
            pipelines={"url": url_pipe.stages()},
        )
        assert worker.run_once() is True
        done_job = sc.get(f"/api/jobs/{job_id}").json()
        assert done_job["status"] == "succeeded"
        assert done_job["title"] == "真实抓取标题：高效复盘"
        assert "fetch" in done_job["completed_stages"]
        res = sc.get(f"/api/jobs/{job_id}/result")
        assert res.status_code == 200
        assert "先定义验收标准再动手执行" in res.json()["markdown"]

        # ---- 3. Hosted mode: collection cap enforced + active slot & quota respected ----
        monkeypatch.setenv("VIDNOTE_QUOTA_ENABLED", "1")
        monkeypatch.setenv("VIDNOTE_QUOTA_MONTHLY_MINUTES", "120")
        monkeypatch.setenv("VIDNOTE_QUOTA_RESERVE_MINUTES", "30")
        monkeypatch.setenv("VIDNOTE_MAX_ACTIVE_JOBS", "2")
        monkeypatch.setenv("VIDNOTE_HOSTED_COLLECTION_MAX_VIDEOS", "3")

        auth = AuthService(engine, AuthSettings(secret_key=SECRET, dev_tokens=True))
        hosted_app = web.create_app(
            engine,
            media_root=tmp_path / "hosted_media",
            workspace_id=ws["id"],
            cleanup_interval=0,
            hosted_auth=auth,
            url_discoverer=fake_discover,
            url_validator=fake_validate,
        )
        hc = TestClient(hosted_app, base_url="http://127.0.0.1:8001")
        email = f"u-{uuid4().hex[:8]}@example.com"
        auth.register(invite_code=auth.create_invite(), email=email, password=PASSWORD)
        login = hc.post(
            "/api/auth/login",
            json={"email": email, "password": PASSWORD},
            headers={"Origin": "http://127.0.0.1:8001"},
        )
        h_csrf = login.json()["csrf_token"]
        h_sess = hc.get("/api/session").json()
        assert h_sess["capabilities"]["url_ingest"] is True
        assert h_sess["capabilities"]["collection_max_videos"] == 3

        # Requesting max_videos > hosted cap (3) is rejected 422
        too_many = hc.post(
            "/api/links",
            json={"text": "https://space.bilibili.com/12345", "mode": "collection", "max_videos": 8},
            headers={"Origin": "http://127.0.0.1:8001", "X-CSRF-Token": h_csrf},
        )
        assert too_many.status_code == 422
        assert too_many.json()["error"]["code"] == "COLLECTION_LIMIT_EXCEEDED"

        # Omitting max_videos caps discovery at 3 AND stops cleanly at active_jobs slot limit (2)
        h_col = hc.post(
            "/api/links",
            json={"text": "https://space.bilibili.com/12345", "mode": "collection"},
            headers={"Origin": "http://127.0.0.1:8001", "X-CSRF-Token": h_csrf},
        )
        assert h_col.status_code == 202, h_col.text
        h_body = h_col.json()
        assert h_body["max_videos"] == 3
        assert h_body["total_discovered"] == 3
        assert h_body["admitted"] == 2
        assert h_body["skipped_by_limit"] == 1
        assert h_body["limit_message"]
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()
