"""tests/test_api.py —— T9.1 FastAPI 层：job 生命周期 + 查询端点（全 mock）。"""

import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from vidnote.config import load_config
from vidnote.db.repo import Repo
from vidnote.db.schema import connect
from vidnote.models import Transcript, VideoMeta
from vidnote.api import JOBS, create_app


@pytest.fixture
def repo(tmp_path):
    cfg = load_config(root=tmp_path)
    r = Repo(connect(cfg.paths.db))
    r.upsert_videos([VideoMeta.from_raw({"aweme_id": "a1", "desc": "视频一",
                                         "digg_count": 99,
                                         "statistics": {"digg_count": 99}},
                                        sec_uid="sec-test"),
                     VideoMeta.from_raw({"aweme_id": "a2", "desc": "视频二",
                                         "statistics": {"digg_count": 5}},
                                        sec_uid="sec-test")])
    r.upsert_blogger(type("P", (), {"sec_uid": "sec-test", "nickname": "测试博主",
                                    "signature": "", "follower_count": 1,
                                    "aweme_count": 2, "raw": {}})())
    return r


@pytest.fixture
def client(repo, tmp_path, monkeypatch):
    cfg = load_config(root=tmp_path)
    app = create_app(cfg)
    # base_url 指 127.0.0.1 → Host 头过 F2 白名单中间件
    with TestClient(app, base_url="http://127.0.0.1") as c:
        yield c, cfg, repo


def _wait_job(client, job_id, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        s = client.get(f"/api/jobs/{job_id}").json()
        if s["status"] != "running":
            return s
        time.sleep(0.05)
    raise AssertionError("job 超时")


def test_extract_job_lifecycle(client, monkeypatch, tmp_path):
    """extract → job 线程跑 mock run_extract → done + result + 进度行。"""
    c, cfg, repo = client
    import vidnote.pipeline.state as state

    monkeypatch.setattr("vidnote.browser.profile.resolve_target",
                        lambda t: "sec-test")
    monkeypatch.setattr("vidnote.browser.session.open_session", lambda cfg: object())
    monkeypatch.setattr("vidnote.browser.session.close_session", lambda ctx: None)

    def fake_extract(cfg_, sec_uid, steps=(), limit=0, console=None, lock=None):
        console.print("进度行1")
        return {"done": 2}

    monkeypatch.setattr(state, "run_extract", fake_extract)

    r = c.post("/api/extract", json={"target": "sec-test", "steps": "asr"})
    assert r.status_code == 200
    s = _wait_job(c, r.json()["job_id"])
    assert s["status"] == "done" and s["result"] == {"done": 2}
    assert "进度行1" in "\n".join(s["lines"])


def test_discover_reserves_browser_lock_for_background_job(client, monkeypatch):
    """discover 在线程启动前取得锁；同一 Profile 的第二个任务立即 409。"""
    import threading

    c, cfg, repo = client
    entered = threading.Event()
    finish = threading.Event()
    monkeypatch.setattr("vidnote.browser.profile.resolve_target", lambda t: "sec-test")
    monkeypatch.setattr("vidnote.browser.session.open_session", lambda cfg: object())
    monkeypatch.setattr("vidnote.browser.session.close_session", lambda ctx: None)

    def collect(*args, **kwargs):
        entered.set()
        assert finish.wait(3)
        return None, []

    monkeypatch.setattr("vidnote.browser.post_list.open_profile_and_collect", collect)
    first = c.post("/api/bloggers", json={"target": "sec-test"})
    assert first.status_code == 200
    assert entered.wait(2)
    second = c.post("/api/bloggers", json={"target": "sec-test"})
    assert second.status_code == 409
    extract = c.post("/api/extract", json={"target": "sec-test"})
    assert extract.status_code == 409  # discover 与 extract 共用同一把锁
    finish.set()
    status = _wait_job(c, first.json()["job_id"])
    assert status["status"] == "done"
    assert not __import__("vidnote.pipeline.lock", fromlist=["SingleInstanceLock"]).SingleInstanceLock(cfg.paths.root / ".vidnote.lock").held()


def test_extract_parallel_flag_routes(client, monkeypatch, tmp_path):
    c, cfg, repo = client
    import vidnote.pipeline.parallel as par
    import vidnote.pipeline.state as state

    monkeypatch.setattr("vidnote.browser.profile.resolve_target", lambda t: "sec-test")
    monkeypatch.setattr("vidnote.browser.session.open_session", lambda cfg: object())
    monkeypatch.setattr("vidnote.browser.session.close_session", lambda ctx: None)
    called = {"par": 0, "seq": 0}

    monkeypatch.setattr(state, "run_extract",
                        lambda *a, **k: called.__setitem__("seq", called["seq"] + 1))
    monkeypatch.setattr(par, "run_extract_parallel",
                        lambda *a, **k: called.__setitem__("par", called["par"] + 1))

    c.post("/api/extract", json={"target": "x", "parallel": True})
    c.post("/api/extract", json={"target": "x"})
    assert called == {"par": 1, "seq": 1}


def test_extract_conflict_when_locked(client, monkeypatch, tmp_path):
    c, cfg, repo = client
    # pid 用当前存活进程（pid=1 之类死号会被死-PID 陈旧判定接管，测不到 409）
    (tmp_path / ".vidnote.lock").write_text(
        json.dumps({"pid": os.getpid(), "ts": int(time.time())}), encoding="utf-8")
    monkeypatch.setattr("vidnote.browser.profile.resolve_target", lambda t: "sec-test")
    r = c.post("/api/extract", json={"target": "x"})
    assert r.status_code == 409


def test_summarize_requires_key(client, monkeypatch):
    c, cfg, repo = client
    monkeypatch.setattr("vidnote.browser.profile.resolve_target", lambda t: "sec-test")
    monkeypatch.delenv("VIDNOTE_LLM_KEY", raising=False)
    r = c.post("/api/summarize", json={"target": "x"})
    assert r.status_code == 400


def test_index_html_served(client):
    """GET / → index.html（静态挂载在 /api 之后，不抢路由）。"""
    c, cfg, repo = client
    r = c.get("/")
    assert r.status_code == 200
    assert "博主视频分析" in r.text
    assert r.headers["content-type"].startswith("text/html")


def test_host_allowlist(client):
    """威胁建模 F2：DNS rebinding 防御——非 localhost Host 一律 421。"""
    c, cfg, repo = client
    assert c.get("/api/bloggers").status_code == 200          # 正常（TestClient 默认 host）
    r = c.get("/api/bloggers", headers={"Host": "evil.example.com"})
    assert r.status_code == 421
    r = c.get("/api/bloggers", headers={"Host": "127.0.0.1:8000"})
    assert r.status_code == 200                               # 带端口也放行


def test_query_endpoints(client):
    c, cfg, repo = client
    repo.set_transcript(Transcript(aweme_id="a1", source="asr", full_text="文本"))
    assert c.get("/api/bloggers").json()[0]["nickname"] == "测试博主"
    st = c.get("/api/bloggers/sec-test/status").json()
    assert st["video_total"] == 2
    vids = c.get("/api/bloggers/sec-test/videos").json()
    assert vids[0]["aweme_id"] == "a1" and vids[0]["digg_count"] == 99  # digg 降序
    assert c.get("/api/bloggers/sec-test/report").status_code == 404  # report 已移除：路由不存在
    assert c.get("/api/jobs/j999").status_code == 404


def test_job_404_after_restart(client):
    c, cfg, repo = client
    JOBS.clear()
    assert c.get("/api/jobs/j1").status_code == 404


def test_discover_releases_lock_even_if_browser_close_fails(client, monkeypatch):
    """discover 的 close_session 抛异常时，后台 job 仍须释放浏览器锁。"""
    c, cfg, repo = client
    monkeypatch.setattr("vidnote.browser.profile.resolve_target", lambda t: "sec-test")
    monkeypatch.setattr("vidnote.browser.session.open_session", lambda _cfg: object())
    monkeypatch.setattr("vidnote.browser.post_list.open_profile_and_collect",
                        lambda *a, **k: (None, []))

    def fail_close(_ctx):
        raise RuntimeError("browser close failed")

    monkeypatch.setattr("vidnote.browser.session.close_session", fail_close)
    response = c.post("/api/bloggers", json={"target": "sec-test"})
    assert response.status_code == 200
    status = _wait_job(c, response.json()["job_id"])
    assert status["status"] == "error"
    lock_type = __import__("vidnote.pipeline.lock", fromlist=["SingleInstanceLock"]).SingleInstanceLock
    assert not lock_type(cfg.paths.root / ".vidnote.lock").held()


def test_job_progress_buffer_is_bounded():
    import vidnote.api as api

    api.JOBS.clear()
    job = api.Job("test")
    console = job.console()
    for i in range(api._MAX_JOB_LINES + 25):
        console.print(f"line-{i}")
    state = job.summary()
    assert len(job.lines) == api._MAX_JOB_LINES
    assert len(state["lines"]) == 50
    assert state["lines"][-1] == f"line-{api._MAX_JOB_LINES + 24}"


def test_job_retention_prunes_only_finished_jobs(monkeypatch):
    import vidnote.api as api

    api.JOBS.clear()
    monkeypatch.setattr(api, "_MAX_RETAINED_JOBS", 3)
    first = api.Job("old-finished")
    first.finish("done")
    running = api.Job("running")
    newest = api.Job("newest")
    assert first.id in api.JOBS
    assert running.id in api.JOBS
    assert newest.id in api.JOBS
    # 新任务到来且达到上限时，优先淘汰最旧的已结束任务。
    extra = api.Job("extra-running")
    assert first.id not in api.JOBS
    assert running.id in api.JOBS and extra.id in api.JOBS


def test_api_query_helpers_are_repo_backed_and_close_connections(client, monkeypatch):
    """查询端点只经 Repo，且每次请求关闭本次 SQLite 连接。"""
    import vidnote.db.repo as repo_mod
    original_open_repo = repo_mod.open_repo
    c, cfg, real_repo = client

    class TrackingConn:
        def __init__(self, real):
            self.real = real
            self.closed = False
        def close(self):
            self.closed = True
            self.real.close()

    trackers = []
    class WrappedRepo:
        def __init__(self, real): self.real = real
        def bloggers(self): return self.real.bloggers()
        def status_stats(self, sec_uid): return self.real.status_stats(sec_uid)
        def video_count(self, sec_uid): return self.real.video_count(sec_uid)
        def summary_count(self, sec_uid): return self.real.summary_count(sec_uid)
        def videos_with_summary(self, sec_uid, *, limit=50, offset=0):
            return self.real.videos_with_summary(sec_uid, limit=limit, offset=offset)
        def latest_learn(self, sec_uid): return self.real.latest_learn(sec_uid)

    def fake_open_repo(path):
        conn, repo = original_open_repo(path)
        tracker = TrackingConn(conn)
        trackers.append(tracker)
        return tracker, WrappedRepo(repo)

    monkeypatch.setattr(repo_mod, "open_repo", fake_open_repo)
    assert c.get("/api/bloggers").status_code == 200
    assert c.get("/api/bloggers/sec-test/status").status_code == 200
    assert c.get("/api/bloggers/sec-test/videos").status_code == 200
    assert c.get("/api/bloggers/sec-test/learn").status_code == 404
    assert trackers and all(t.closed for t in trackers)
