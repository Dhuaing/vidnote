"""Private upload API lifecycle against a real PostgreSQL schema."""
from datetime import datetime, timedelta, timezone
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from vidnote.adapters.db import JobRepository, UserRepository, WorkspaceRepository, create_schema, make_postgres_engine
from vidnote.adapters.db.core import analysis_jobs, bloggers, knowledge_points, media_objects, videos, transcripts, ocr_frames, knowledge_point_sources
from vidnote.adapters.db.job_artifacts import UploadArtifacts
from vidnote.application.jobs import JobWorker
from vidnote.application.uploads import UploadPipeline
from vidnote.web import create_app

ORIGIN = "http://127.0.0.1:8001"
VIDEO = b"\x00\x00\x00\x18ftypisom" + b"x" * 40


@pytest.fixture
def space(tmp_path):
    url = os.environ.get("VIDNOTE_TEST_PG_URL")
    if not url:
        pytest.skip("set VIDNOTE_TEST_PG_URL to run real upload API tests")
    name = "upload_test_" + uuid4().hex
    admin = make_postgres_engine(url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{name}"'))
    engine = make_postgres_engine(url, connect_args={"options": f"-csearch_path={name}"})
    try:
        create_schema(engine)
        owner = UserRepository(engine).create(email="upload@example.invalid", password_hash="!")
        ws = WorkspaceRepository(engine).create(owner_user_id=owner["id"], name="test")
        app = create_app(engine, workspace_id=ws["id"], media_root=tmp_path, cleanup_interval=0)
        with TestClient(app, base_url=ORIGIN) as client:
            assert client.get("/").status_code == 200
            csrf = client.get("/api/session").json()["csrf_token"]
            yield client, {"Origin": ORIGIN, "X-CSRF-Token": csrf}, engine, app, ws, tmp_path
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{name}" CASCADE'))
        admin.dispose()


def upload(space, *, data=VIDEO, key=None, extra=None):
    client, headers, *_ = space
    return client.post("/api/uploads", content=data, headers={**headers, "Content-Type": "video/mp4",
                       "X-File-Extension": "mp4", "Idempotency-Key": key or str(uuid4()), **(extra or {})})


def test_upload_is_private_atomic_idempotent_and_single_active(space):
    client, headers, engine, app, ws, root = space
    key = str(uuid4())
    response = upload(space, key=key)
    assert response.status_code == 202, response.text
    jid = response.json()["id"]
    replay = upload(space, key=key)
    assert replay.status_code == 200 and replay.json()["id"] == jid
    busy = upload(space)
    assert busy.status_code == 429
    assert busy.json()["error"]["code"] == "ACTIVE_JOB_LIMIT_EXCEEDED"
    assert busy.json()["error"]["details"] == {"limit": 1, "active": 1}
    with engine.connect() as conn:
        obj = conn.execute(select(media_objects)).mappings().one()
        job = conn.execute(select(analysis_jobs)).mappings().one()
        assert job["workspace_id"] == ws["id"]
        assert (root / obj["object_key"]).read_bytes() == VIDEO
    assert not list((root / ".incoming").iterdir())
    assert len(list(root.rglob("*.mp4"))) == 1
    assert "object_key" not in client.get(f"/api/jobs/{jid}").text
    assert client.get(f"/api/jobs/{jid}/result").status_code == 409
    assert client.post(f"/api/jobs/{jid}/cancel", headers=headers).json()["status"] == "cancelled"
    assert client.delete(f"/api/jobs/{jid}", headers=headers).status_code == 204
    assert client.get(f"/api/jobs/{jid}").status_code == 404
    assert not list(root.rglob("*.mp4"))


def test_csrf_session_host_and_owner_boundaries(space):
    client, headers, engine, app, ws, root = space
    with TestClient(app, base_url=ORIGIN) as anonymous:
        assert anonymous.get("/api/jobs").status_code == 401
    assert client.get("/api/jobs", headers={"Host": "evil.invalid"}).status_code == 421
    assert upload(space, extra={"Origin": "https://evil.invalid"}).status_code == 403
    assert upload(space, extra={"X-CSRF-Token": ""}).status_code == 403
    assert upload(space, extra={"Origin": "null"}).status_code == 403
    assert client.get("/api/jobs").json()["jobs"] == []
    assert not list((root / ".incoming").iterdir())
    jid = upload(space).json()["id"]
    other = UserRepository(engine).create(email="other@example.invalid", password_hash="!")
    other_ws = WorkspaceRepository(engine).create(owner_user_id=other["id"], name="other")
    other_app = create_app(engine, workspace_id=other_ws["id"], media_root=root, cleanup_interval=0)
    with TestClient(other_app, base_url=ORIGIN) as second:
        second.get("/")
        token = second.get("/api/session").json()["csrf_token"]
        assert second.get(f"/api/jobs/{jid}").status_code == 404
        assert second.get(f"/api/jobs/{jid}/result").status_code == 404
        assert second.get(f"/api/jobs/{jid}/export").status_code == 404
        assert second.post(f"/api/jobs/{jid}/cancel", headers={"Origin": ORIGIN, "X-CSRF-Token": token}).status_code == 404
        assert second.delete(f"/api/jobs/{jid}", headers={"Origin": ORIGIN, "X-CSRF-Token": token}).status_code == 404
    assert client.get(f"/api/jobs/{jid}").json()["status"] == "queued"


def test_invalid_uploads_and_streaming_limit_leave_no_files(space, monkeypatch):
    client, headers, engine, app, ws, root = space
    assert upload(space, data=b"not a video at all").status_code == 422
    assert upload(space, extra={"Content-Type": "text/html"}).status_code == 422
    assert upload(space, extra={"X-File-Extension": "../../mp4"}).status_code == 422
    assert upload(space, extra={"Content-Length": str(201 * 1024 ** 2)}).status_code == 413
    monkeypatch.setattr("vidnote.web.MAX_UPLOAD_BYTES", 32)
    assert upload(space, data=iter([VIDEO[:20], VIDEO[20:]])).status_code == 413
    assert client.get("/api/jobs").json()["jobs"] == []
    assert not list(root.rglob("*.mp4"))
    assert not list((root / ".incoming").iterdir())


def test_upload_worker_result_export_and_full_delete(space):
    client, headers, engine, app, ws, root = space
    jid = upload(space).json()["id"]
    class LLM:
        def chat_structured(self, *args, **kwargs):
            return {"points": [{"category": "B", "content": "修改前先备份", "quote": "先备份再修改"}]}, "json_object"
    store = UploadArtifacts(engine)
    def extractor(job, media, ctx):
        assert (root / media["object_key"]).read_bytes() == VIDEO
        return {"full_text": "先备份再修改", "segments": [{"start": 2, "end": 4, "text": "先备份再修改"}], "ocr": []}
    pipeline = UploadPipeline(store, extractor, LLM, model="test-only")
    assert JobWorker(JobRepository(engine), authorize=store.authorize, pipelines={"upload": pipeline.stages()}).run_once()
    result = client.get(f"/api/jobs/{jid}/result")
    assert result.status_code == 200
    assert result.json()["points"][0]["source_t"] == 2
    assert "修改前先备份" in result.json()["markdown"]
    export = client.get(f"/api/jobs/{jid}/export")
    assert export.status_code == 200 and "attachment" in export.headers["content-disposition"]
    assert "修改前先备份" in export.text
    with engine.connect() as conn:
        expiry = conn.execute(select(media_objects.c.expires_at)).scalar_one()
        assert expiry < datetime.now(timezone.utc) + timedelta(hours=25)
    from vidnote.adapters.db import UsageRepository
    from vidnote.adapters.db.core import usage_ledger
    UsageRepository(engine).record(workspace_id=ws["id"], job_id=jid, usage_kind="llm",
                                   provider="test", model="test", request_key="test-deletion")
    leftover = root / ".work" / ws["id"] / jid / "extract-crashed"
    leftover.mkdir(parents=True)
    (leftover / "audio.wav").write_bytes(b"private intermediate")
    assert client.delete(f"/api/jobs/{jid}", headers=headers).status_code == 204
    with engine.connect() as conn:
        for table in (analysis_jobs, media_objects, bloggers, videos, transcripts, ocr_frames, knowledge_points, knowledge_point_sources):
            assert conn.execute(select(func.count()).select_from(table)).scalar_one() == 0, table.name
        # The usage ledger deliberately survives deletion (no quota refund); the
        # job link is cleared instead of cascading the billed rows away.
        ledger = conn.execute(select(usage_ledger)).mappings().all()
        assert len(ledger) == 1 and ledger[0]["job_id"] is None
    assert not list(root.rglob("*.mp4"))
    assert not list(root.rglob("*.wav"))


def test_active_delete_waits_for_lease_and_cleanup_retries(space, monkeypatch):
    client, headers, engine, app, ws, root = space
    jid = upload(space).json()["id"]
    repo = JobRepository(engine)
    repo.claim_next(lease_until=datetime.now(timezone.utc) + timedelta(seconds=60))
    response = client.delete(f"/api/jobs/{jid}", headers=headers)
    assert response.status_code == 202
    assert client.get(f"/api/jobs/{jid}").json()["stage"] == "deleting"
    assert repo.finish(job_id=jid, attempt=1, status="succeeded") is None
    # Expired raw-media cleanup must also respect the deletion stop grace.
    with engine.begin() as conn:
        conn.execute(media_objects.update().values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
    app.state.tasks.maintain()
    assert list(root.rglob("*.mp4"))
    with engine.begin() as conn:
        conn.execute(analysis_jobs.update().where(analysis_jobs.c.id == jid).values(
            lease_until=datetime.now(timezone.utc) - timedelta(seconds=1)))
    original = app.state.tasks.store.remove_job_files
    def fail(*args):
        raise PermissionError("private path must not be sent to browser")
    monkeypatch.setattr(app.state.tasks.store, "remove_job_files", fail)
    assert client.delete(f"/api/jobs/{jid}", headers=headers).status_code == 202
    assert "private path" not in client.get(f"/api/jobs/{jid}").text
    monkeypatch.setattr(app.state.tasks.store, "remove_job_files", original)
    app.state.tasks.maintain()
    assert client.get(f"/api/jobs/{jid}").status_code == 404


def test_cancel_then_delete_keeps_running_worker_grace(space):
    client, headers, engine, app, ws, root = space
    jid = upload(space).json()["id"]
    JobRepository(engine).claim_next(lease_until=datetime.now(timezone.utc) + timedelta(seconds=60))
    assert client.post(f"/api/jobs/{jid}/cancel", headers=headers).status_code == 200
    assert client.delete(f"/api/jobs/{jid}", headers=headers).status_code == 202


def test_delete_of_expired_attempt_still_allows_stop_grace(space):
    client, headers, engine, app, ws, root = space
    jid = upload(space).json()["id"]
    JobRepository(engine).claim_next(lease_until=datetime.now(timezone.utc) + timedelta(seconds=1))
    with engine.begin() as conn:
        conn.execute(analysis_jobs.update().where(analysis_jobs.c.id == jid).values(
            lease_until=datetime.now(timezone.utc) - timedelta(seconds=1)))
    assert client.delete(f"/api/jobs/{jid}", headers=headers).status_code == 202
    assert list(root.rglob("*.mp4"))


def test_media_expiry_and_orphan_cleanup(space):
    import time
    client, headers, engine, app, ws, root = space
    jid = upload(space).json()["id"]
    with engine.begin() as conn:
        conn.execute(media_objects.update().values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
    app.state.tasks.maintain()
    assert not list(root.rglob("*.mp4"))
    with engine.connect() as conn:
        assert conn.execute(select(media_objects.c.deleted_at)).scalar_one() is not None
    orphan = root / ws["id"] / str(uuid4())
    orphan.mkdir(parents=True)
    (orphan / "lost.mp4").write_bytes(VIDEO)
    old = time.time() - 8 * 86400
    os.utime(orphan, (old, old))
    app.state.tasks.reconcile_orphans()
    assert not orphan.exists()
    assert client.get(f"/api/jobs/{jid}").status_code == 200


def test_database_failure_rolls_back_upload_and_hides_errors(space, caplog):
    from sqlalchemy import event
    client, headers, engine, app, ws, root = space
    def fail(conn, cursor, statement, params, context, executemany):
        if statement.startswith("INSERT INTO media_objects"):
            raise RuntimeError("sensitive-connection-or-key")
    event.listen(engine, "before_cursor_execute", fail)
    try:
        response = upload(space)
    finally:
        event.remove(engine, "before_cursor_execute", fail)
    assert response.status_code == 503
    assert "sensitive-connection-or-key" not in response.text
    assert "sensitive-connection-or-key" not in caplog.text
    assert client.get("/api/jobs").json()["jobs"] == []
    assert not list(root.rglob("*.mp4"))
    assert not list((root / ".incoming").iterdir())


def test_server_restart_preserves_tasks_and_requires_new_local_cookie(space):
    client, headers, engine, app, ws, root = space
    jid = upload(space).json()["id"]
    cookie = client.cookies.get("vidnote_local_session")
    restarted = create_app(engine, workspace_id=ws["id"], media_root=root, cleanup_interval=0)
    with TestClient(restarted, base_url=ORIGIN) as fresh:
        fresh.cookies.set("vidnote_local_session", cookie)
        assert fresh.get("/api/jobs").status_code == 401
        fresh.get("/")
        assert fresh.get(f"/api/jobs/{jid}").status_code == 200


def test_postgres_composite_foreign_key_rejects_cross_workspace_video(space):
    from sqlalchemy.exc import IntegrityError
    client, headers, engine, app, ws, root = space
    other = WorkspaceRepository(engine).create(owner_user_id=ws["owner_user_id"], name="other")
    bid = str(uuid4())
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        conn.execute(bloggers.insert().values(id=bid, workspace_id=ws["id"], source_key="test",
                                              display_name="test", metadata={}, created_at=now))
    with pytest.raises(IntegrityError) as raised:
        with engine.begin() as conn:
            conn.execute(videos.insert().values(id=str(uuid4()), workspace_id=other["id"], blogger_id=bid,
                source_key="test", source_label="V1", metadata={}, created_at=now))
    assert raised.value.orig.diag.constraint_name == "fk_videos_workspace_blogger"


def test_cleanup_resumes_after_restart_even_with_disabled_owner(space, monkeypatch):
    client, headers, engine, app, ws, root = space
    jid = upload(space).json()["id"]
    def fail(*args):
        raise PermissionError()
    monkeypatch.setattr(app.state.tasks.store, "remove_job_files", fail)
    assert client.delete(f"/api/jobs/{jid}", headers=headers).status_code == 202
    UserRepository(engine).update_status(ws["owner_user_id"], "disabled")
    restarted = create_app(engine, workspace_id=ws["id"], media_root=root, cleanup_interval=0)
    with TestClient(restarted, base_url=ORIGIN) as fresh:
        fresh.get("/")
        assert fresh.get("/api/jobs").status_code == 404
        restarted.state.tasks.maintain()
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(analysis_jobs)).scalar_one() == 0
    assert not list(root.rglob("*.mp4"))


def test_frontend_bundle_is_explicitly_allowlisted(space):
    client, *_ = space
    index = client.get('/')
    assert index.status_code == 200
    assert 'type="module"' in index.text
    assert '/app.js' in index.text

    script = client.get('/app.js')
    assert script.status_code == 200
    assert script.headers['content-type'].startswith('text/javascript')

    stylesheet = client.get('/app.css')
    assert stylesheet.status_code == 200
    assert stylesheet.headers['content-type'].startswith('text/css')

    # 旧版拆分模块已随前端重做删除，服务端不再暴露 /assets/* 路由
    for legacy in ('api.js', 'demo.js', 'ui.js', 'views.js', 'reader.js', 'markdown.js', 'auth.js'):
        assert client.get(f'/assets/{legacy}').status_code == 404
    assert client.get('/assets/config.toml').status_code == 404
    assert client.get('/assets/..%2f..%2fdata%2fconfig.toml').status_code == 404
