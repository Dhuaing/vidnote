"""tests/test_api_kb.py —— T-K3.1 知识库端点：/kb 结构 / search 校验 / status 白名单。"""

import pytest

from vidnote.config import load_config
from vidnote.db.repo import Repo
from vidnote.db.schema import connect
from vidnote.models import PointDraft, VideoMeta
from vidnote.api import create_app

PLAN = {"title": "装修避坑实战手册", "chapters": [
    {"title": "水电与隐蔽工程", "weight": "重", "points": ["验收"], "videos": "V1~V1"},
]}


@pytest.fixture
def kb_repo(tmp_path):
    cfg = load_config(root=tmp_path)
    r = Repo(connect(cfg.paths.db))
    r.upsert_videos([
        VideoMeta.from_raw({"aweme_id": "a1", "desc": "视频一"}, sec_uid="sec-test"),
        VideoMeta.from_raw({"aweme_id": "a2", "desc": "视频二"}, sec_uid="sec-test")])
    r.add_points("sec-test", "a1", "V1", [
        PointDraft(category="B", content="开裂条目", quote=""),
        PointDraft(category="A", content="打压条目", quote=""),
    ], "", [], "m")
    r.add_points("sec-test", "a2", "V2", [
        PointDraft(category="C", content="未归入任何章的条目", quote=""),
    ], "", [], "m")
    # 模拟 build_kb_manual 的 _assign_chapters 回填（a1 → 水电章；a2 未覆盖）
    r.conn.execute("UPDATE knowledge_points SET chapter='水电与隐蔽工程' "
                   "WHERE aweme_id='a1'")
    r.conn.commit()
    return r, cfg


@pytest.fixture
def client(kb_repo, tmp_path, monkeypatch):
    repo, cfg = kb_repo
    import vidnote.nlp.learn as ln

    monkeypatch.setattr(ln, "load_toc_plan", lambda c, sec: PLAN)
    app = create_app(cfg)
    with __import__("fastapi.testclient", fromlist=["TestClient"]).TestClient(
            app, base_url="http://127.0.0.1") as c:
        yield c, cfg, repo


def test_kb_endpoint_structure(client):
    c, cfg, repo = client
    r = c.get("/api/bloggers/sec-test/kb")
    assert r.status_code == 200
    data = r.json()
    assert data["title"] == "装修避坑实战手册" and data["plan_found"] is True
    assert len(data["chapters"]) == 1
    ch = data["chapters"][0]
    assert ch["title"] == "水电与隐蔽工程" and ch["weight"] == "重"
    assert ch["count"] == 2 and len(ch["points"]) == 2
    cats = {p["category"] for p in ch["points"]}
    assert cats == {"A", "B"}                       # 只有 a1 的两条
    assert [p["content"] for p in data["unclassified"]] == ["未归入任何章的条目"]


def test_kb_endpoint_without_plan(client, monkeypatch):
    c, cfg, repo = client
    import vidnote.nlp.learn as ln

    monkeypatch.setattr(ln, "load_toc_plan", lambda c, sec: None)
    data = c.get("/api/bloggers/sec-test/kb").json()
    assert data["plan_found"] is False
    assert data["title"] == "创作者经验学习手册"
    assert len(data["unclassified"]) == 3           # 全部落未归类


def test_points_search_validation(client):
    c, cfg, repo = client
    assert c.get("/api/bloggers/sec-test/points/search", params={"kw": ""}).status_code == 422
    hits = c.get("/api/bloggers/sec-test/points/search",
                 params={"kw": "开裂"}).json()
    assert len(hits) == 1 and hits[0]["content"] == "开裂条目"


def test_point_status_whitelist_and_guard(client):
    c, cfg, repo = client
    pid = repo.points_for("sec-test")[0]["id"]
    # 白名单外 → 422
    assert c.post(f"/api/points/{pid}/status",
                  json={"status": "merged"}).status_code == 422
    assert c.post(f"/api/points/{pid}/status",
                  json={"status": "删除"}).status_code == 422
    # 合法下架/恢复
    assert c.post(f"/api/points/{pid}/status",
                  json={"status": "dropped"}).json() == {"id": pid, "status": "dropped"}
    assert c.post(f"/api/points/{pid}/status",
                  json={"status": "active"}).json() == {"id": pid, "status": "active"}
    # 不存在的条目 → 404
    assert c.post("/api/points/99999/status",
                  json={"status": "dropped"}).status_code == 404


def test_kb_job_requires_key(client, monkeypatch):
    c, cfg, repo = client
    monkeypatch.setattr("vidnote.browser.profile.resolve_target", lambda t: "sec-test")
    monkeypatch.delenv("VIDNOTE_LLM_KEY", raising=False)
    assert c.post("/api/kb", json={"target": "sec-test"}).status_code == 400
