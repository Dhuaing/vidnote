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
from vidnote.extract import url_ingest as ui
from vidnote.extract.url_ingest import (
    UrlIngestPolicy,
    UrlIngestRejected,
    _extract_entry_url,
    _iter_flat_entries,
    _run_ytdlp,
    extract_url_from_text,
    resolve_safe_redirects,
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

    # CJK text immediately glued after URL with zero space must not be absorbed
    glued = "https://v.douyin.com/iRNBho6u/复制打开抖音看作品"
    assert extract_url_from_text(glued) == "https://v.douyin.com/iRNBho6u/"

    with pytest.raises(UrlIngestRejected) as exc:
        extract_url_from_text("这里没有任何链接")
    assert exc.value.code == "INVALID_URL"


def test_resolve_safe_redirects_does_not_swallow_ssrf_and_caps_hops(monkeypatch) -> None:
    import urllib.error
    from email.message import Message

    def _redirect_err(url: str, location: str) -> urllib.error.HTTPError:
        hdrs = Message()
        hdrs["Location"] = location
        return urllib.error.HTTPError(url, 302, "Found", hdrs, None)

    class _SsrfOpener:
        def open(self, req, timeout=10.0):
            raise _redirect_err(req.full_url, "http://169.254.169.254/latest/meta-data/")

    monkeypatch.setattr("urllib.request.build_opener", lambda *a, **kw: _SsrfOpener())
    with pytest.raises(UrlIngestRejected) as exc:
        resolve_safe_redirects(
            "https://v.douyin.com/ssrf-hop/",
            resolver=lambda host, port: ["93.184.216.34"],
        )
    assert exc.value.code == "UNSAFE_URL"

    class _LoopOpener:
        def open(self, req, timeout=10.0):
            raise _redirect_err(req.full_url, "https://v.douyin.com/next-hop/")

    monkeypatch.setattr("urllib.request.build_opener", lambda *a, **kw: _LoopOpener())
    with pytest.raises(UrlIngestRejected) as exc2:
        resolve_safe_redirects(
            "https://v.douyin.com/start/",
            max_hops=2,
            resolver=lambda host, port: ["93.184.216.34"],
        )
    assert exc2.value.code == "UNSAFE_URL"


def test_nested_channel_entries_and_bare_ids_flattened() -> None:
    nested = {
        "entries": [
            {
                "title": "Videos",
                "entries": [
                    {"id": "dQw4w9WgXcQ", "url": "dQw4w9WgXcQ", "ie_key": "Youtube", "title": "YT 1"},
                    {"id": "BV1xx411c7mD", "ie_key": "BiliBili", "title": "B站 1"},
                ],
            },
            {
                "title": "Shorts",
                "entries": [
                    {"webpage_url": "https://www.douyin.com/video/123456", "title": "DY 1"},
                ],
            },
        ]
    }
    urls = [_extract_entry_url(item) for item in _iter_flat_entries(nested)]
    assert urls == [
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://www.bilibili.com/video/BV1xx411c7mD",
        "https://www.douyin.com/video/123456",
    ]


def test_run_ytdlp_handles_large_stdout_without_pipe_deadlock_and_copies_readonly_cookies(
    tmp_path, monkeypatch
) -> None:
    import subprocess as _subprocess
    import sys as _sys

    ro_cookies = tmp_path / "ro_cookies.txt"
    ro_cookies.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    seen_cmd: list[str] = []

    real_popen = _subprocess.Popen

    def fake_popen(cmd, **kwargs):
        seen_cmd[:] = list(cmd)
        # Emit > 200 KiB to stdout & > 80 KiB to stderr (would deadlock OS pipes if piped!)
        script = (
            "import sys; "
            "sys.stdout.write('x' * 220000); sys.stdout.flush(); "
            "sys.stderr.write('e' * 90000); sys.stderr.flush()"
        )
        return real_popen([_sys.executable, "-c", script], **kwargs)

    monkeypatch.setattr("vidnote.extract.url_ingest.subprocess.Popen", fake_popen)
    rc, out, err = _run_ytdlp(
        ["--", "https://example.com/v"],
        timeout=10.0,
        capture_stdout=True,
        cookies_file=ro_cookies,
    )
    assert rc == 0
    assert len(out) == 220000
    assert len(err) == 64 * 1024  # diagnostic stderr bounded to 64 KiB
    # Original read-only cookies file path is never handed directly to yt-dlp
    assert "--cookies" in seen_cmd
    passed_cookie = seen_cmd[seen_cmd.index("--cookies") + 1]
    assert Path(passed_cookie) != ro_cookies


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

        # Preflight check: now that both active slots (2/2) are occupied, another collection
        # request MUST be rejected 429 BEFORE invoking discover_fn (prevents yt-dlp DoS).
        discover_calls = 0

        def counting_discover(*a, **kw):
            nonlocal discover_calls
            discover_calls += 1
            return fake_discover(*a, **kw)

        hosted_app2 = web.create_app(
            engine,
            media_root=tmp_path / "hosted_media",
            workspace_id=ws["id"],
            cleanup_interval=0,
            hosted_auth=auth,
            url_discoverer=counting_discover,
            url_validator=fake_validate,
        )
        hc2 = TestClient(hosted_app2, base_url="http://127.0.0.1:8001")
        hc2.cookies.set("vidnote_session", login.cookies.get("vidnote_session"))
        busy_col = hc2.post(
            "/api/links",
            json={"text": "https://space.bilibili.com/99999", "mode": "collection"},
            headers={"Origin": "http://127.0.0.1:8001", "X-CSRF-Token": h_csrf},
        )
        assert busy_col.status_code == 429
        assert discover_calls == 0

        # Hosted mode MUST NOT expose self-hosted cookies manager routes or read managed cookies.
        h_sess = hc2.get("/api/session")
        assert h_sess.status_code == 200
        assert h_sess.json()["capabilities"]["cookies_manager"] is False
        assert hc2.get("/api/settings/cookies").status_code == 404
        assert hc2.put(
            "/api/settings/cookies",
            json={"content": ".douyin.com\tTRUE\t/\tTRUE\t1799999999\tttwid\tsecret"},
            headers={"Origin": "http://127.0.0.1:8001", "X-CSRF-Token": h_csrf},
        ).status_code == 404
        assert hc2.delete(
            "/api/settings/cookies",
            headers={"Origin": "http://127.0.0.1:8001", "X-CSRF-Token": h_csrf},
        ).status_code == 404
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def test_parse_netscape_cookies_valid_httponly_and_rejections():
    raw = (
        "#HttpOnly_.douyin.com\tTRUE\t/\tTRUE\t1799999999\tsessionid\tsuper-secret-token\n"
        "www.douyin.com\tFALSE\t/\tFALSE\t0\tttwid\tanother-secret\n"
        ".passport.bilibili.com\tTRUE\t/\tTRUE\t1799999999.5\tSESSDATA\tbili-secret\n"
    )
    normalized, domains, count = ui.parse_netscape_cookies(raw)
    assert normalized.startswith("# Netscape HTTP Cookie File\n")
    assert "#HttpOnly_.douyin.com\tTRUE\t/" in normalized
    assert count == 3
    assert domains == [
        {"domain": "douyin.com", "count": 2},
        {"domain": "bilibili.com", "count": 1},
    ]
    assert "super-secret-token" not in str(domains)

    # Reject raw Cookie header, malformed lines, binary NUL, empty comments, and oversized payloads.
    for bad in (
        "",
        "# Netscape HTTP Cookie File\n# only comments\n",
        "Cookie: sessionid=abc; ttwid=def",
        '{"cookies": []}',
        ".douyin.com\tTRUE\t/\tTRUE\tnot-a-timestamp\tsid\tval",
        ".douyin.com\tTRUE\t/\tTRUE\t0\tsid\tval\x00bad",
    ):
        with pytest.raises(ui.UrlIngestRejected) as exc_info:
            ui.parse_netscape_cookies(bad)
        assert exc_info.value.code == "INVALID_COOKIES"

    oversized = ".douyin.com\tTRUE\t/\tTRUE\t0\tk\t" + ("x" * (ui.MAX_COOKIES_BYTES + 64))
    with pytest.raises(ui.UrlIngestRejected) as big_exc:
        ui.parse_netscape_cookies(oversized)
    assert big_exc.value.code == "COOKIES_TOO_LARGE"
    assert big_exc.value.status == 413


def test_managed_cookies_lifecycle_and_env_precedence(tmp_path, monkeypatch):
    monkeypatch.delenv("VIDNOTE_YTDLP_COOKIES_FILE", raising=False)
    data_root = tmp_path / "data"

    empty = ui.cookies_status_summary(data_root=data_root, allow_managed=True)
    assert empty["configured"] is False
    assert empty["writable"] is True
    assert ui.resolve_cookies_file(data_root=data_root, allow_managed=True) == (None, None)

    sample = "#HttpOnly_.douyin.com\tTRUE\t/\tTRUE\t1799999999\tsessionid\tval1\n"
    saved = ui.save_managed_cookies(data_root, sample)
    assert saved["configured"] is True
    assert saved["source"] == "managed"
    assert saved["entry_count"] == 1
    assert saved["domains"] == [{"domain": "douyin.com", "count": 1}]

    # Self-hosted resolves managed file; Hosted (allow_managed=False) MUST ignore it.
    resolved_path, resolved_src = ui.resolve_cookies_file(data_root=data_root, allow_managed=True)
    assert resolved_src == "managed"
    assert resolved_path == (data_root / ui.MANAGED_COOKIES_FILENAME).resolve()
    assert ui.resolve_cookies_file(data_root=data_root, allow_managed=False) == (None, None)

    # Env var takes precedence and locks web mutations with 409.
    env_file = tmp_path / "env_cookies.txt"
    env_file.write_text(
        "# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\tenvval\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("VIDNOTE_YTDLP_COOKIES_FILE", str(env_file))
    env_path, env_src = ui.resolve_cookies_file(data_root=data_root, allow_managed=True)
    assert env_src == "env"
    assert env_path == env_file
    env_status = ui.cookies_status_summary(data_root=data_root, allow_managed=True)
    assert env_status["configured"] is True
    assert env_status["source"] == "env"
    assert env_status["writable"] is False
    assert env_status["domains"] == [{"domain": "bilibili.com", "count": 1}]
    with pytest.raises(ui.UrlIngestRejected) as locked:
        ui.save_managed_cookies(data_root, sample)
    assert locked.value.code == "COOKIES_LOCKED_BY_ENV"
    assert locked.value.status == 409
    with pytest.raises(ui.UrlIngestRejected) as locked_del:
        ui.delete_managed_cookies(data_root)
    assert locked_del.value.status == 409

    # Removing env restores managed mode & delete cleans up file.
    monkeypatch.delenv("VIDNOTE_YTDLP_COOKIES_FILE", raising=False)
    cleared = ui.delete_managed_cookies(data_root)
    assert cleared["configured"] is False
    assert not (data_root / ui.MANAGED_COOKIES_FILENAME).exists()


def test_selfhosted_cookies_web_api_and_discover_wiring(tmp_path, monkeypatch):
    pg_url = os.environ.get("VIDNOTE_TEST_PG_URL", "").strip()
    if not pg_url:
        pytest.skip("set VIDNOTE_TEST_PG_URL to run PostgreSQL cookie API tests")

    from fastapi.testclient import TestClient
    from sqlalchemy import text
    from vidnote import web
    from vidnote.adapters.db import make_postgres_engine

    monkeypatch.delenv("VIDNOTE_YTDLP_COOKIES_FILE", raising=False)
    monkeypatch.setenv("VIDNOTE_URL_INGEST_ENABLED", "1")
    monkeypatch.delenv("VIDNOTE_QUOTA_ENABLED", raising=False)

    schema = f"test_cookies_{uuid4().hex[:10]}"
    admin = make_postgres_engine(pg_url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = make_postgres_engine(pg_url, connect_args={"options": f"-csearch_path={schema}"})

    seen_cookies: list[Path | None] = []

    def fake_discover(url, *, max_videos=None, timeout=45.0, cookies_file=None):
        seen_cookies.append(cookies_file)
        return [{"url": "https://www.douyin.com/video/1234567890", "title": "测试抖音视频"}]

    try:
        ws_id = web.initialize(engine)
        data_root = tmp_path / "app_data"
        app = web.create_app(
            engine,
            media_root=tmp_path / "media",
            data_root=data_root,
            workspace_id=ws_id,
            cleanup_interval=0,
            url_discoverer=fake_discover,
            url_validator=lambda u: u,
        )
        client = TestClient(app, base_url="http://127.0.0.1:8001")
        assert client.get("/").status_code == 200
        sess = client.get("/api/session").json()
        csrf = sess["csrf_token"]
        assert sess["capabilities"]["cookies_manager"] is True

        # Initially unconfigured.
        st0 = client.get("/api/settings/cookies")
        assert st0.status_code == 200
        assert st0.json()["configured"] is False
        assert st0.json()["writable"] is True

        # Missing CSRF is rejected.
        secret_token = "never-leak-this-cookie-secret-value"
        cookie_payload = (
            f"#HttpOnly_.douyin.com\tTRUE\t/\tTRUE\t1799999999\tsessionid\t{secret_token}\n"
            "www.douyin.com\tFALSE\t/\tFALSE\t0\tttwid\tval2\n"
        )
        no_csrf = client.put(
            "/api/settings/cookies",
            json={"content": cookie_payload},
            headers={"Origin": "http://127.0.0.1:8001"},
        )
        assert no_csrf.status_code == 403

        # Valid save writes 0600 file and NEVER echoes secret or host path.
        put_res = client.put(
            "/api/settings/cookies",
            json={"content": cookie_payload},
            headers={"Origin": "http://127.0.0.1:8001", "X-CSRF-Token": csrf},
        )
        assert put_res.status_code == 200, put_res.text
        assert secret_token not in put_res.text
        assert str(data_root) not in put_res.text
        body = put_res.json()
        assert body["configured"] is True
        assert body["source"] == "managed"
        assert body["entry_count"] == 2
        assert body["domains"] == [{"domain": "douyin.com", "count": 2}]

        # Collection discovery automatically picks up the newly saved cookie file without restart.
        col = client.post(
            "/api/links",
            json={"text": "https://www.douyin.com/user/demo", "mode": "collection"},
            headers={"Origin": "http://127.0.0.1:8001", "X-CSRF-Token": csrf},
        )
        assert col.status_code == 202, col.text
        assert len(seen_cookies) == 1
        assert seen_cookies[0] == (data_root / ui.MANAGED_COOKIES_FILENAME).resolve()

        # Delete removes cookie file immediately.
        del_res = client.delete(
            "/api/settings/cookies",
            headers={"Origin": "http://127.0.0.1:8001", "X-CSRF-Token": csrf},
        )
        assert del_res.status_code == 200
        assert del_res.json()["configured"] is False
        assert not (data_root / ui.MANAGED_COOKIES_FILENAME).exists()

        # Oversized JSON body on /api/links is rejected 413 before parsing huge payloads.
        huge_body = '{"text":"https://www.bilibili.com/video/BV1xx","pad":"' + ("a" * (140 * 1024)) + '"}'
        too_big = client.post(
            "/api/links",
            content=huge_body.encode("utf-8"),
            headers={
                "Origin": "http://127.0.0.1:8001",
                "X-CSRF-Token": csrf,
                "Content-Type": "application/json",
            },
        )
        assert too_big.status_code == 413
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def test_canonical_cookies_load_cleanly_in_ytdlp_cookiejar(tmp_path):
    """Real yt-dlp YoutubeDLCookieJar must load our canonicalized cookies without LoadError."""
    from yt_dlp.cookies import YoutubeDLCookieJar

    tricky_raw = (
        "\n"
        "# leading comment before header\n"
        "# netscape http cookie file\n"
        "douyin.com\ttrue\t/\ttrue\t-1\tsessionid\tval1\n"
        ".www.douyin.com\tfalse\t/\tfalse\t1799999999.9\tttwid\tval2\n"
        "  #HttpOnly_.bilibili.com\tTRUE\t/\tTRUE\t\tSESSDATA\tval3\n"
        ".youtube.com\tTRUE\t/\tFALSE\t0\t\tnameless-val\n"
    )
    normalized, domains, count = ui.parse_netscape_cookies(tricky_raw)
    assert count == 4
    assert normalized.startswith("# Netscape HTTP Cookie File\n")
    cookie_path = tmp_path / "canonical.txt"
    cookie_path.write_text(normalized, encoding="utf-8")

    jar = YoutubeDLCookieJar(str(cookie_path))
    jar.load(ignore_discard=True, ignore_expires=True)
    loaded = list(jar)
    assert len(loaded) == 4
    assert any(c.name == "sessionid" and c.domain == ".douyin.com" and c.secure for c in loaded)
    assert any(c.name == "SESSDATA" and c.domain == ".bilibili.com" for c in loaded)

    # LoadError stderr must NOT be misclassified as platform URL_AUTH_REQUIRED.
    code, msg = ui._friendly_fetch_error("http.cookiejar.LoadError: 'cookies.txt' does not look like a Netscape format cookies file")
    assert code == "URL_FETCH_FAILED"
    assert "cookies.txt" in msg


def test_douyin_canonicalization_nonstandard_ssrf_and_youtube_tab_expansion(monkeypatch):
    # Douyin mobile share & web modal URLs canonicalize to yt-dlp-supported /video/<id>.
    assert (
        ui.canonicalize_platform_url("https://www.iesdouyin.com/share/video/740001234567890/?region=CN")
        == "https://www.douyin.com/video/740001234567890"
    )
    assert (
        ui.canonicalize_platform_url("https://www.douyin.com/jingxuan?modal_id=740001234567890&foo=1")
        == "https://www.douyin.com/video/740001234567890"
    )

    # Non-canonical IPv4 and single-label Docker hostnames blocked even with resolve_dns=False.
    for tricky in (
        "http://2130706433/",
        "http://0x7f000001/",
        "http://127.1/",
        "http://postgres:5432/",
        "http://web:8001/healthz",
    ):
        with pytest.raises(UrlIngestRejected) as exc_info:
            validate_public_url(tricky, resolve_dns=False)
        assert exc_info.value.code == "UNSAFE_URL", tricky

    # HEAD 405 must fall back to GET so GET-only SSRF redirects cannot bypass validation.
    import urllib.error

    class _FakeOpener:
        def open(self, req, timeout=10.0):
            if req.get_method() == "HEAD":
                raise urllib.error.HTTPError(req.full_url, 405, "Method Not Allowed", {}, None)
            raise urllib.error.HTTPError(
                req.full_url, 302, "Found", {"Location": "http://169.254.169.254/latest/meta-data/"}, None
            )

    monkeypatch.setattr("urllib.request.build_opener", lambda *a, **kw: _FakeOpener())
    with pytest.raises(UrlIngestRejected) as redir_exc:
        ui.resolve_safe_redirects("https://v.douyin.com/head405/", resolver=lambda h, p: ["93.184.216.34"])
    assert redir_exc.value.code == "UNSAFE_URL"

    # YouTube @handle 1-level YoutubeTab placeholders auto-expand /videos once.
    calls: list[list[str]] = []

    def fake_run(args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            return (
                0,
                '{"_type":"playlist","entries":['
                '{"_type":"url","url":"https://www.youtube.com/@demo/videos","ie_key":"YoutubeTab"},'
                '{"_type":"url","url":"https://www.youtube.com/@demo/shorts","ie_key":"YoutubeTab"}'
                ']}',
                "",
            )
        return (
            0,
            '{"_type":"playlist","entries":['
            '{"id":"vid12345678","ie_key":"Youtube","title":"Real Video 1"}'
            ']}',
            "",
        )

    monkeypatch.setattr(ui, "_run_ytdlp", fake_run)
    monkeypatch.setattr(
        ui,
        "validate_public_url",
        lambda u, resolve_dns=True, resolver=None: validate_public_url(
            u, resolve_dns=resolve_dns, resolver=lambda h, p: ["93.184.216.34"]
        ),
    )
    entries = ui.discover_collection(
        "https://www.youtube.com/@demo",
        max_videos=5,
        resolve_redirects=False,
    )
    assert len(calls) == 2
    assert calls[1][-1] == "https://www.youtube.com/@demo/videos"
    assert entries == [{"url": "https://www.youtube.com/watch?v=vid12345678", "title": "Real Video 1"}]


def test_quota_released_on_attempts_exhausted_and_lease_expiry():
    """RetryableJobError hitting max_attempts MUST release monthly quota reservation."""
    pg_url = os.environ.get("VIDNOTE_TEST_PG_URL", "").strip()
    if not pg_url:
        pytest.skip("set VIDNOTE_TEST_PG_URL to run PostgreSQL quota exhaustion test")

    from datetime import datetime, timedelta, timezone
    from vidnote.quota import QuotaPolicy, QuotaService
    from vidnote.worker import QuotaSettlingStore

    schema = f"test_qleak_{uuid4().hex[:10]}"
    admin = make_postgres_engine(pg_url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = make_postgres_engine(pg_url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        create_schema(engine)
        user = UserRepository(engine).create(email="qleak@example.com", password_hash="x")
        ws = WorkspaceRepository(engine).create(owner_user_id=user["id"], name="QLeak")
        quota = QuotaService(engine, QuotaPolicy(monthly_minutes=120, reserve_minutes=120))
        repo = JobRepository(engine, max_attempts=2)
        settling = QuotaSettlingStore(repo, quota)

        now = datetime.now(timezone.utc)
        # Job 1: exhaust via RetryableJobError on attempt 2 (finish called with status='retrying').
        j1, _ = repo.create(workspace_id=ws["id"], created_by=user["id"], source_type="url", idempotency_key="k1")
        with engine.begin() as conn:
            quota.record(conn, workspace_id=ws["id"], job_id=j1["id"], reserved_seconds=7200, now=now)
        assert quota.summary(workspace_id=ws["id"], now=now)["used_minutes"] == 120

        # Attempt 1 -> retrying (keeps reservation)
        claimed1 = settling.claim_next(lease_until=now + timedelta(seconds=60), now=now)
        assert claimed1 is not None and claimed1["attempts"] == 1
        settling.finish(job_id=j1["id"], attempt=1, status="retrying", retry_at=now + timedelta(seconds=5), error_code="TRANSIENT_FAILURE", now=now)
        assert quota.summary(workspace_id=ws["id"], now=now)["used_minutes"] == 120

        # Attempt 2 -> finish(..., status='retrying') promotes to failed ATTEMPTS_EXHAUSTED -> MUST release!
        t2 = now + timedelta(seconds=10)
        claimed2 = settling.claim_next(lease_until=t2 + timedelta(seconds=60), now=t2)
        assert claimed2 is not None and claimed2["attempts"] == 2
        settling.finish(job_id=j1["id"], attempt=2, status="retrying", retry_at=t2 + timedelta(seconds=5), error_code="TRANSIENT_FAILURE", now=t2)
        assert quota.summary(workspace_id=ws["id"], now=t2)["used_minutes"] == 0

        # Job 2: worker crashes on final attempt -> claim_next promotes to ATTEMPTS_EXHAUSTED -> MUST release!
        j2, _ = repo.create(workspace_id=ws["id"], created_by=user["id"], source_type="url", idempotency_key="k2")
        with engine.begin() as conn:
            quota.record(conn, workspace_id=ws["id"], job_id=j2["id"], reserved_seconds=7200, now=t2)
        for step in (1, 2):
            c = settling.claim_next(lease_until=t2 + timedelta(seconds=step * 10), now=t2 + timedelta(seconds=(step - 1) * 10))
            assert c is not None
            if step == 1:
                settling.finish(job_id=j2["id"], attempt=1, status="retrying", retry_at=t2 + timedelta(seconds=10), error_code="TRANSIENT_FAILURE", now=t2)
        # Simulate crash on attempt 2: lease expires, next claim_next reaps j2 as ATTEMPTS_EXHAUSTED.
        assert settling.claim_next(lease_until=t2 + timedelta(seconds=120), now=t2 + timedelta(seconds=60)) is None
        assert quota.summary(workspace_id=ws["id"], now=t2 + timedelta(seconds=60))["used_minutes"] == 0
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()
