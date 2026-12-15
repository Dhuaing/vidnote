"""Real PostgreSQL lifecycle checks; VIDNOTE_TEST_PG_URL must point to a test DB."""
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text

from vidnote.adapters.db import (
    JobRepository, UserRepository, WorkspaceRepository, create_schema, make_postgres_engine,
)
from vidnote.application.jobs import JobWorker, RetryableJobError


@pytest.fixture
def jobs():
    url = os.environ.get("VIDNOTE_TEST_PG_URL")
    if not url:
        pytest.skip("set VIDNOTE_TEST_PG_URL for real PostgreSQL lifecycle tests")
    schema = "job_test_" + uuid4().hex
    admin = make_postgres_engine(url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = make_postgres_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        create_schema(engine)
        user = UserRepository(engine).create(email="jobs@example.invalid", password_hash="disabled")
        ws = WorkspaceRepository(engine).create(owner_user_id=user["id"], name="test")
        repo = JobRepository(engine)
        job, _ = repo.create(workspace_id=ws["id"], created_by=user["id"],
                             source_type="upload", idempotency_key="test")
        yield repo, job, engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def test_expired_attempt_cannot_heartbeat_or_finish_after_takeover(jobs):
    repo, job, _ = jobs
    now = datetime.now(timezone.utc)
    first = repo.claim_next(now=now, lease_until=now + timedelta(seconds=10))
    later = now + timedelta(seconds=11)
    second = repo.claim_next(now=later, lease_until=later + timedelta(seconds=10))
    assert second["attempts"] == first["attempts"] + 1
    assert repo.heartbeat(job_id=job["id"], attempt=first["attempts"], now=later,
                          lease_until=later + timedelta(seconds=20)) is None
    assert repo.finish(job_id=job["id"], attempt=first["attempts"], status="succeeded", now=later) is None
    assert repo.finish(job_id=job["id"], attempt=second["attempts"], status="succeeded", now=later)


def test_retry_is_delayed_and_preserves_checkpoint(jobs):
    repo, job, _ = jobs
    now = datetime.now(timezone.utc)
    repo.claim_next(now=now, lease_until=now + timedelta(seconds=60))
    repo.heartbeat(job_id=job["id"], attempt=1, now=now, lease_until=now + timedelta(seconds=60),
                   stage="ocr", progress={"completed_stages": ["asr"]})
    repo.finish(job_id=job["id"], attempt=1, status="retrying", now=now,
                retry_at=now + timedelta(seconds=5), error_code="PROVIDER_TIMEOUT")
    assert repo.claim_next(now=now, lease_until=now + timedelta(seconds=60)) is None
    retried = repo.claim_next(now=now + timedelta(seconds=6), lease_until=now + timedelta(seconds=60))
    assert retried["attempts"] == 2
    assert retried["progress"] == {"completed_stages": ["asr"]}
    assert retried["stage"] == "ocr"


def test_cancel_and_expiry_are_fences_and_terminal_is_immutable(jobs):
    repo, job, _ = jobs
    now = datetime.now(timezone.utc)
    repo.claim_next(now=now, lease_until=now + timedelta(seconds=10))
    assert repo.finish(job_id=job["id"], attempt=1, status="succeeded", now=now + timedelta(seconds=11)) is None
    assert repo.cancel_owned(workspace_id=str(uuid4()), job_id=job["id"]) is None
    assert repo.cancel_owned(workspace_id=job["workspace_id"], job_id=job["id"])
    assert repo.finish(job_id=job["id"], attempt=1, status="succeeded", now=now) is None
    assert repo.heartbeat(job_id=job["id"], attempt=1, now=now, lease_until=now + timedelta(seconds=60)) is None
    assert repo.claim_next(now=now, lease_until=now + timedelta(seconds=60)) is None


def test_expired_jobs_stop_at_attempt_limit(jobs):
    repo, job, _ = jobs
    now = datetime.now(timezone.utc)
    repo.max_attempts = 1
    repo.claim_next(now=now, lease_until=now + timedelta(seconds=1))
    assert repo.claim_next(now=now + timedelta(seconds=2), lease_until=now + timedelta(seconds=60)) is None
    stored = repo.get_owned(workspace_id=job["workspace_id"], job_id=job["id"])
    assert stored["status"] == "failed"
    assert stored["error_code"] == "ATTEMPTS_EXHAUSTED"


def test_concurrent_claim_and_skip_locked(jobs):
    repo, job, engine = jobs
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        conn.execute(text("SELECT id FROM analysis_jobs FOR UPDATE"))
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(repo.claim_next, now=now, lease_until=now + timedelta(seconds=60)).result(timeout=5) is None
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(repo.claim_next, now=now, lease_until=now + timedelta(seconds=60)) for _ in range(2)]
        claimed = [f.result(timeout=5) for f in futures]
    assert sum(r is not None for r in claimed) == 1


def test_concurrent_idempotency_is_atomic(jobs):
    repo, job, _ = jobs
    # Release the fixture job so the race exercises insertion, not just pre-check.
    repo.cancel_owned(workspace_id=job["workspace_id"], job_id=job["id"])
    def submit():
        return repo.create(workspace_id=job["workspace_id"], created_by=job["created_by"],
                           source_type="upload", idempotency_key="same-new-request")
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(submit) for _ in range(2)]
        results = [f.result(timeout=5) for f in futures]
    assert results[0][0]["id"] == results[1][0]["id"]
    assert sum(created for _, created in results) == 1
    # Concurrency slots are policy (UploadTasks admission), so a distinct request
    # still lands; the repository does not impose a schema-level active-job cap.
    other, created_other = repo.create(
        workspace_id=job["workspace_id"], created_by=job["created_by"],
        source_type="upload", idempotency_key="other-request")
    assert created_other is True and other["id"] != results[0][0]["id"]


def test_worker_resumes_completed_stages_on_retry(jobs):
    repo, job, engine = jobs
    calls = []
    def asr(ctx):
        calls.append("asr")
    def knowledge(ctx):
        calls.append("knowledge")
        if ctx.job["attempts"] == 1:
            raise RetryableJobError("do not persist or log provider details")
    worker = JobWorker(repo, authorize=lambda row: True,
                       pipelines={"upload": [("asr", asr), ("knowledge", knowledge)]})
    assert worker.run_once()
    stored = repo.get_owned(workspace_id=job["workspace_id"], job_id=job["id"])
    assert stored["status"] == "retrying"
    assert stored["progress"]["completed_stages"] == ["asr"]
    with engine.begin() as conn:
        conn.execute(text("UPDATE analysis_jobs SET lease_until = now() - interval '1 second'"))
    assert worker.run_once()
    assert calls == ["asr", "knowledge", "knowledge"]
    assert repo.get_owned(workspace_id=job["workspace_id"], job_id=job["id"])["status"] == "succeeded"


def test_worker_cancellation_does_not_run_later_stages(jobs):
    repo, job, _ = jobs
    calls = []
    def cancel(ctx):
        calls.append("cancel")
        repo.cancel_owned(workspace_id=job["workspace_id"], job_id=job["id"])
    worker = JobWorker(repo, authorize=lambda row: True, pipelines={"upload": [
        ("asr", cancel), ("knowledge", lambda ctx: calls.append("must not run"))]})
    assert worker.run_once()
    assert calls == ["cancel"]
    assert repo.get_owned(workspace_id=job["workspace_id"], job_id=job["id"])["status"] == "cancelled"


def test_worker_renews_during_long_stage(jobs):
    import threading
    import time
    repo, job, _ = jobs
    def slow_stage(ctx):
        deadline = time.monotonic() + 3
        initial = repo.get_owned(workspace_id=job["workspace_id"], job_id=job["id"])["heartbeat_at"]
        while time.monotonic() < deadline:
            row = repo.get_owned(workspace_id=job["workspace_id"], job_id=job["id"])
            if row["heartbeat_at"] > initial:
                return
            threading.Event().wait(0.02)
        pytest.fail("background heartbeat did not renew")
    worker = JobWorker(repo, authorize=lambda row: True,
                       pipelines={"upload": [("asr", slow_stage)]}, heartbeat_seconds=0.05)
    assert worker.run_once()
    assert repo.get_owned(workspace_id=job["workspace_id"], job_id=job["id"])["status"] == "succeeded"


def test_owner_authorization_and_fenced_artifact_writes(jobs):
    from vidnote.adapters.db.job_artifacts import UploadArtifacts
    from vidnote.application.jobs import LeaseLost
    from sqlalchemy import func, select
    from vidnote.adapters.db.core import videos
    repo, job, engine = jobs
    store = UploadArtifacts(engine)
    assert store.authorize(job)
    assert not store.authorize({**job, "created_by": str(uuid4())})
    claimed = repo.claim_next(lease_until=datetime.now(timezone.utc) + timedelta(seconds=60))
    data = {"full_text": "先备份再修改", "segments": [{"start": 1, "end": 3, "text": "先备份再修改"}], "ocr": []}
    store.save_extraction(claimed, data)
    store.save_extraction(claimed, data)
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(videos)).scalar_one() == 1
    assert store.extraction(claimed) == data
    with pytest.raises(LeaseLost):
        store.save_extraction({**claimed, "attempts": 0}, data)
    UserRepository(engine).update_status(job["created_by"], "disabled")
    assert not store.authorize(claimed)
    with pytest.raises(LeaseLost):
        store.save_extraction(claimed, data)
    assert store.extraction(claimed) == data


def test_upload_pipeline_persists_verified_sources_and_reuses_artifacts(jobs):
    from vidnote.adapters.db.job_artifacts import UploadArtifacts
    from vidnote.application.uploads import UploadPipeline
    from vidnote.adapters.db.core import knowledge_points, knowledge_point_sources, videos
    from sqlalchemy import func, select
    repo, job, engine = jobs
    store = UploadArtifacts(engine)
    calls = []
    class LLM:
        def chat_structured(self, *args, **kwargs):
            calls.append("llm")
            return {"points": [{"category": "A", "content": "修改前先备份", "quote": "先备份再修改"},
                               {"category": "B", "content": "不可靠条目", "quote": "视频没说的内容"}]}, "json_object"
    class Artifacts(UploadArtifacts):
        def media(self, job):
            return {"id": "fake-media"}
    store = Artifacts(engine)
    def extractor(job, media, ctx):
        calls.append("extract")
        return {"full_text": "先备份再修改", "segments": [{"start": 1, "end": 3, "text": "先备份再修改"}], "ocr": []}
    pipeline = UploadPipeline(store, extractor, LLM, model="test-model")
    claimed = repo.claim_next(lease_until=datetime.now(timezone.utc) + timedelta(seconds=60))
    from vidnote.application.jobs import JobContext
    ctx = JobContext(repo, claimed, store.authorize, 60)
    pipeline.extract(ctx)
    pipeline.knowledge(ctx)
    # Simulate crash after artifact commit but before the stage checkpoint.
    pipeline.extract(ctx)
    pipeline.knowledge(ctx)
    assert calls == ["extract", "llm"]
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(knowledge_points)).scalar_one() == 2
        assert conn.execute(select(func.count()).select_from(knowledge_point_sources)).scalar_one() == 2
        verified = conn.execute(select(knowledge_points).where(knowledge_points.c.status == "active")).mappings().one()
        assert verified["source_t"] == 1
        markdown = conn.execute(select(videos.c.metadata)).scalar_one()["manual_markdown"]
        assert "修改前先备份" in markdown and "不可靠条目" not in markdown


def test_worker_process_check_and_disabled_owner(jobs):
    import subprocess
    import sys
    repo, job, engine = jobs
    with engine.connect() as conn:
        schema = conn.execute(text("select current_schema()" )).scalar_one()
    url = engine.url.update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(hide_password=False)
    env = {**os.environ, "VIDNOTE_DATABASE_URL": url, "VIDNOTE_LLM_KEY": "test-no-provider-call"}
    checked = subprocess.run([sys.executable, "-m", "vidnote.worker", "--check"], env=env,
                             capture_output=True, text=True, timeout=20)
    assert checked.returncode == 0, checked.stderr
    assert "WORKER_DATABASE_READY" in checked.stderr
    assert repo.get_owned(workspace_id=job["workspace_id"], job_id=job["id"])["status"] == "queued"
    UserRepository(engine).update_status(job["created_by"], "disabled")
    executed = subprocess.run([sys.executable, "-m", "vidnote.worker", "--once"], env=env,
                              capture_output=True, text=True, timeout=20)
    assert executed.returncode == 0, executed.stderr
    stored = repo.get_owned(workspace_id=job["workspace_id"], job_id=job["id"])
    assert stored["status"] == "failed" and stored["error_code"] == "OWNER_UNAVAILABLE"
    assert "test-no-provider-call" not in executed.stderr


def test_worker_process_crash_is_reclaimed(jobs, tmp_path):
    import subprocess
    import sys
    import time
    from vidnote.adapters.db.job_artifacts import UploadArtifacts
    repo, job, engine = jobs
    with engine.connect() as conn:
        schema = conn.execute(text("select current_schema()")).scalar_one()
    url = engine.url.update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(hide_password=False)
    env = {**os.environ, "VIDNOTE_DATABASE_URL": url, "VIDNOTE_LLM_KEY": "no-provider-call"}
    marker = tmp_path / "stage-started"
    script = """
import sys, time
from pathlib import Path
import vidnote.worker as entry
from vidnote.adapters.db.job_artifacts import UploadArtifacts
from vidnote.adapters.db import JobRepository
from vidnote.application.jobs import JobWorker
def factory(engine, **kwargs):
    def stage(ctx):
        Path(sys.argv[1]).write_text('ready')
        time.sleep(60)
    return JobWorker(JobRepository(engine), authorize=UploadArtifacts(engine).authorize,
                     pipelines={'upload': [('extract', stage)]})
entry.build_worker = factory
raise SystemExit(entry.main(['--once']))
"""
    proc = subprocess.Popen([sys.executable, "-c", script, str(marker)], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 10
        while not marker.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert marker.exists(), "worker did not start stage"
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
    assert repo.get_owned(workspace_id=job["workspace_id"], job_id=job["id"])["status"] == "running"
    # Advance lease expiry without waiting the production 60-second lease.
    with engine.begin() as conn:
        conn.execute(text("UPDATE analysis_jobs SET lease_until = now() - interval '1 second'"))
    worker = JobWorker(repo, authorize=UploadArtifacts(engine).authorize,
                       pipelines={"upload": [("extract", lambda ctx: None)]})
    assert worker.run_once()
    row = repo.get_owned(workspace_id=job["workspace_id"], job_id=job["id"])
    assert row["status"] == "succeeded" and row["attempts"] == 2
