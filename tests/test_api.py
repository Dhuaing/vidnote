"""tests/test_api.py —— T9.1 FastAPI 层：job 生命周期 + 查询端点（全 mock）。"""

import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from dva.config import load_config
from dva.db.repo import Repo
from dva.db.schema import connect
from dva.models import Transcript, VideoMeta
from dva.api import JOBS, create_app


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
    import dva.pipeline.state as state

    monkeypatch.setattr("dva.browser.profile.resolve_target",
                        lambda t: "sec-test")
    monkeypatch.setattr("dva.browser.session.open_session", lambda cfg: object())
    monkeypatch.setattr("dva.browser.session.close_session", lambda ctx: None)

    def fake_extract(cfg_, sec_uid, steps=(), limit=0, console=None):
        console.print("进度行1")
        return {"done": 2}

    monkeypatch.setattr(state, "run_extract", fake_extract)

    r = c.post("/api/extract", json={"target": "sec-test", "steps": "asr"})
    assert r.status_code == 200
    s = _wait_job(c, r.json()["job_id"])
    assert s["status"] == "done" and s["result"] == {"done": 2}
    assert "进度行1" in "\n".join(s["lines"])


def test_extract_parallel_flag_routes(client, monkeypatch, tmp_path):
    c, cfg, repo = client
    import dva.pipeline.parallel as par
    import dva.pipeline.state as state

    monkeypatch.setattr("dva.browser.profile.resolve_target", lambda t: "sec-test")
    monkeypatch.setattr("dva.browser.session.open_session", lambda cfg: object())
    monkeypatch.setattr("dva.browser.session.close_session", lambda ctx: None)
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
    (tmp_path / ".dva.lock").write_text(
        json.dumps({"pid": os.getpid(), "ts": int(time.time())}), encoding="utf-8")
    monkeypatch.setattr("dva.browser.profile.resolve_target", lambda t: "sec-test")
    r = c.post("/api/extract", json={"target": "x"})
    assert r.status_code == 409


def test_summarize_requires_key(client, monkeypatch):
    c, cfg, repo = client
    monkeypatch.setattr("dva.browser.profile.resolve_target", lambda t: "sec-test")
    monkeypatch.delenv("DVA_LLM_KEY", raising=False)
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
