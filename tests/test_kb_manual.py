"""tests/test_kb_manual.py —— T-K2.1/T-K2.2：归并/目录回填/纯函数渲染/条目库手册全链路（mock LLM）。"""

import json

import pytest

from vidnote.config import load_config
from vidnote.db.repo import Repo
from vidnote.db.schema import connect
from vidnote.models import PointDraft, Segment, Transcript, VideoMeta, VideoSummary

PLAN = {"title": "装修避坑实战手册", "chapters": [
    {"title": "开工前怎么定方案", "weight": "最重", "points": ["方案"], "videos": "V1~V1"},
    {"title": "水电与隐蔽工程", "weight": "重", "points": ["验收"], "videos": "V2~V3"},
]}

MERGE_GROUPS = {"groups": [
    {"content": "墙面开裂：腻子未干透即刷漆 → 每遍干透24h → 无裂",
     "category": "B", "quote": "腻子没干透你就刷漆", "ids": [1, 2]},
    {"content": "打压验收 0.8MPa 保 30min", "category": "A", "quote": "",
     "ids": [3, 999]},   # 999 越界 → 整组丢弃
]}


class FakeMsg:
    def __init__(self, content):
        self.content = content
        self.refusal = None


class FakeChoice:
    def __init__(self, content, finish="stop"):
        self.message = FakeMsg(content)
        self.finish_reason = finish


class FakeResp:
    def __init__(self, content, finish="stop"):
        self.choices = [FakeChoice(content, finish)]


class FakeCompletions:
    """按末条 user 内容路由：目录规划(规划一本) → 提取(标题文案) → 归并(实质相同)。"""

    def __init__(self):
        self.calls = []
        self._extract_n = 0

    def create(self, **kwargs):
        self.calls.append(kwargs)
        text = kwargs["messages"][-1]["content"]
        if "规划一本" in text:
            return FakeResp(json.dumps(PLAN))
        if "标题文案" in text:      # USER_POINTS 的提取请求
            self._extract_n += 1
            pts = [{"category": "B", "content": f"开裂问题（视频{self._extract_n}）",
                    "quote": "腻子没干透你就刷漆"}]
            return FakeResp(json.dumps({"points": pts}))
        if "实质相同" in text:
            return FakeResp(json.dumps(MERGE_GROUPS))
        return FakeResp('{"ok": true}')


class FakeOpenAI:
    def __init__(self, completions):
        self.chat = type("C", (), {})()
        self.chat.completions = completions


@pytest.fixture
def cfg(tmp_path):
    return load_config(root=tmp_path)


@pytest.fixture
def repo(tmp_path):
    return Repo(connect(tmp_path / "t.db"))


def _seed(repo, n, with_segments=True):
    repo.upsert_videos([
        VideoMeta.from_raw({"aweme_id": f"a{i}", "desc": f"视频{i}", "duration": 60},
                           sec_uid="sec-test")
        for i in range(n)])
    for i in range(n):
        segs = [Segment(**s) for s in [
            {"start": 3.0, "end": 6.0, "text": "腻子没干透你就刷漆，后期必裂。"}]] \
            if with_segments else []
        repo.set_transcript(Transcript(
            aweme_id=f"a{i}", source="asr",
            full_text="口播：腻子没干透你就刷漆，后期必裂。", segments=segs))
        repo.set_summary(f"a{i}", VideoSummary(
            theme="装修", content_type="教程", one_liner="避坑"), "m",
            status="structured")


def _patch(monkeypatch, repo):
    import vidnote.nlp.learn as ln

    fake = FakeCompletions()
    monkeypatch.setenv("VIDNOTE_LLM_KEY", "test-key")
    monkeypatch.setattr("openai.OpenAI", lambda **kw: FakeOpenAI(fake))
    monkeypatch.setattr(ln, "_sleep", lambda s: None)
    monkeypatch.setattr("vidnote.nlp.client._sleep", lambda s: None)
    monkeypatch.setattr(ln, "_open_repo", lambda path: (None, repo))
    return fake


def _silent():
    return type("C", (), {"print": lambda self, *a, **k: None})()


# ---- 纯函数 ---------------------------------------------------------------

def test_parse_vrange_variants():
    from vidnote.nlp.learn import _parse_vrange

    label = {"V1": "a", "V2": "b", "V3": "c", "V5": "e"}
    assert _parse_vrange("V1~V3", label) == ["a", "b", "c"]
    assert _parse_vrange("V5", label) == ["e"]
    assert _parse_vrange("V1,V3", label) == ["a", "c"]
    assert _parse_vrange("V4~V9", label) == ["e"]          # 越界部分自动截断到已知
    assert _parse_vrange("", label) == []


def test_learning_slice_uses_repository_port_without_sqlite(tmp_path):
    """Source loading, chapter assignment and merge orchestration need no DB connection."""
    from vidnote.nlp.learn import _assign_chapters, _load_rows, merge_points

    class PortOnlyRepo:
        def __init__(self):
            self.rows = [
                {"aweme_id": "a1", "description": "one"},
                {"aweme_id": "a2", "description": "two"},
            ]
            self.points = [
                {"id": 1, "aweme_id": "a1", "chapter": "章一", "category": "B",
                 "source_label": "V1", "content": "经验一", "quote": "原句一",
                 "difficulty": "入门", "status": "active", "merged_at": None},
                {"id": 2, "aweme_id": "a2", "chapter": "章一", "category": "B",
                 "source_label": "V2", "content": "经验二", "quote": "原句二",
                 "difficulty": "入门", "status": "active", "merged_at": None},
            ]
            self.commits = 0

        def learn_source_rows(self, sec_uid):
            return self.rows

        def set_chapter_for_videos(self, sec_uid, aweme_ids, chapter):
            for point in self.points:
                if point["aweme_id"] in aweme_ids:
                    point["chapter"] = chapter
            return len(aweme_ids)

        def mark_unclassified(self, sec_uid, covered):
            return 0

        def commit(self):
            self.commits += 1

        def points_for(self, sec_uid, status="active"):
            return [p.copy() for p in self.points if p["status"] == status]

        def merge_point_group(self, sec_uid, member_ids, **fields):
            for point in self.points:
                if point["id"] in member_ids:
                    point["status"] = "merged"
                    point["merged_at"] = "merged"
            self.points.append({"id": 3, **fields, "status": "active", "merged_at": "merged"})

    class FakeClient:
        cfg = type("C", (), {"llm_model": "m", "llm_base_url": "u"})()
        mode = "json_object"

        def chat_structured(self, *args, **kwargs):
            return {"groups": [{"ids": [1, 2], "content": "合并经验", "category": "B"}]}, "json_object"

    repo = PortOnlyRepo()
    assert not hasattr(repo, "conn")
    assert _load_rows(repo, "sec") == repo.rows
    plan = {"chapters": [{"title": "章一", "videos": "V1~V2"}]}
    _assign_chapters(repo, "sec", plan, repo.rows)
    assert repo.commits == 1

    cfg = load_config(root=tmp_path)
    stats = merge_points(FakeClient(), repo, "sec", cfg, console=_silent())
    assert stats["new"] == 1 and stats["merged"] == 2
    assert repo.commits == 2
    assert next(p for p in repo.points if p["id"] == 3)["source_label"] == "V1,V2"


def test_load_toc_plan_normalizes_chapter_titles(tmp_path):
    """回归：API 侧读取缓存必须与 plan_toc 同规则归一化章名——否则 /kb 章节计数
    与 DB chapter（归一化值）对不上，全部显示 0（T-K3.2 走查实测）。"""
    from vidnote.nlp.learn import load_toc_plan

    cfg = load_config(root=pathlib_tmp())
    cache = cfg.paths.cache / "learn"
    cache.mkdir(parents=True, exist_ok=True)
    sec = "sec-test-abcdef"
    (cache / f"kb_toc_{sec[:24]}_r3.json").write_text(json.dumps({
        "title": "手册", "chapters": [
            {"title": "第一章：认知重塑", "weight": "最重", "points": [], "videos": "V1~V3"},
        ]}), encoding="utf-8")
    plan = load_toc_plan(cfg, sec)
    assert plan["chapters"][0]["title"] == "认知重塑"    # 前缀已剥离


def test_render_manual_grouping_and_fallback(repo):
    from vidnote.nlp.learn import render_manual

    pts = [
        {"id": 1, "chapter": "水电与隐蔽工程", "category": "B",
         "content": "开裂条目", "source_label": "V3"},
        {"id": 2, "chapter": "水电与隐蔽工程", "category": "A",
         "content": "打压条目", "source_label": "V2"},
        {"id": 3, "chapter": None, "category": "C",
         "content": "没归类的条目", "source_label": "V1"},
    ]
    md = render_manual(pts, PLAN, title=PLAN["title"])
    assert "# 《装修避坑实战手册》" in md
    assert "## 第二章 水电与隐蔽工程【重】" in md
    assert md.index("打压条目") < md.index("开裂条目")       # 章内 A→B
    assert "## 未归类" in md and "没归类的条目" in md

    # plan=None → category 三节兜底
    md2 = render_manual(pts, None)
    assert "## 方法与设计经验" in md2 and "## 问题与解法" in md2


# ---- 归并 -----------------------------------------------------------------

def test_merge_points_merges_and_guards(repo):
    from vidnote.nlp.learn import merge_points

    _seed(repo, 2)
    repo.add_points("sec-test", "a0", "V1", [
        PointDraft(category="B", content="开裂：腻子未干就刷漆", quote="腻子没干透你就刷漆"),
        PointDraft(category="B", content="开裂：没干透刷漆必裂", quote="腻子没干透你就刷漆"),
    ], "腻子没干透你就刷漆", [], "m")
    repo.add_points("sec-test", "a1", "V2", [
        PointDraft(category="A", content="打压验收 0.8MPa", quote=""),
    ], "", [], "m")
    cfg = load_config(root=pathlib_tmp())

    class FakeCfgClient:
        cfg = type("C", (), {"llm_model": "m", "llm_base_url": "u",
                             "mode": "json_object"})()
        mode = "json_object"

        def chat_structured(self, msgs, schema, **kw):
            return MERGE_GROUPS, "json_object"

    fake = FakeCfgClient()
    stats = merge_points(fake, repo, "sec-test", cfg, console=_silent())

    assert stats["new"] == 1 and stats["merged"] == 2
    active = repo.points_for("sec-test")
    merged_rows = [r for r in repo.points_for("sec-test", status=None)
                   if r["status"] == "merged"]
    assert len(merged_rows) == 2                              # 组员标 merged 不删
    assert len(active) == 2                                   # 合并条目 + 未合并的 A
    new = next(r for r in active if r["content"].startswith("墙面开裂"))
    assert new["source_label"] == "V1"      # 同视频两条合并 → 去重后单标签
    assert new["category"] == "B" and new["chapter"] is None
    assert new["aweme_id"] == "a0"                            # 锚定第一来源

    # 越界组（id 999）被整组丢弃 → A 条目仍 active
    assert any(r["content"] == "打压验收 0.8MPa" for r in active)


def test_merge_points_cache_hit_no_recall(repo):
    from vidnote.nlp.learn import merge_points

    _seed(repo, 2)
    repo.add_points("sec-test", "a0", "V1", [
        PointDraft(category="B", content="开裂A", quote="腻子没干透你就刷漆"),
        PointDraft(category="B", content="开裂B", quote="腻子没干透你就刷漆"),
    ], "腻子没干透你就刷漆", [], "m")
    cfg = load_config(root=pathlib_tmp())

    calls = {"n": 0}

    class FakeCfgClient:
        cfg = type("C", (), {"llm_model": "m", "llm_base_url": "u",
                             "mode": "json_object"})()
        mode = "json_object"

        def chat_structured(self, msgs, schema, **kw):
            calls["n"] += 1
            return MERGE_GROUPS, "json_object"

    merge_points(FakeCfgClient(), repo, "sec-test", cfg, console=_silent())
    n_after_first = calls["n"]
    stats = merge_points(FakeCfgClient(), repo, "sec-test", cfg, console=_silent())
    assert calls["n"] == n_after_first                        # 缓存命中，0 新调用
    assert stats["merged"] == 0 and len(repo.points_for("sec-test")) == 1


def pathlib_tmp():
    import tempfile

    from pathlib import Path

    return Path(tempfile.mkdtemp())


# ---- 条目库手册全链路 ------------------------------------------------------

def test_build_kb_manual_end_to_end(cfg, repo, monkeypatch):
    """提取→目录→回填→归并→渲染：落盘 + save_learn + 目录/未归类结构正确。"""
    import vidnote.nlp.learn as ln

    _seed(repo, 3)
    fake = _patch(monkeypatch, repo)

    path = ln.build_kb_manual(cfg, "sec-test", console=_silent())

    assert path.exists() and path.name == "装修避坑实战手册.md"
    md = path.read_text("utf-8")
    assert "# 《装修避坑实战手册》" in md
    assert "## 第一章 开工前怎么定方案【最重】" in md
    row = repo.conn.execute(
        "SELECT manual_md, video_total FROM learn_manuals").fetchone()
    assert row["video_total"] == 3 and "避坑实战手册" in row["manual_md"]

    # 全量重跑：提取 0 新调用（has_points 跳过），目录/归并走缓存 → 仅 0 次 LLM
    n_before = len(fake.calls)
    ln.build_kb_manual(cfg, "sec-test", console=_silent())
    assert len(fake.calls) == n_before                        # 全链路增量幂等
