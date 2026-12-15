"""tests/test_points.py —— 知识条目数据层（实现文档 K.1）：quote 分诊/幂等/守卫/搜索。"""

import pytest

from vidnote.config import load_config
from vidnote.db.repo import Repo
from vidnote.db.schema import connect
from vidnote.models import PointDraft
from vidnote.nlp.points import locate_quote, verify_quote


@pytest.fixture
def repo(tmp_path):
    return Repo(connect(tmp_path / "t.db"))


SEGS = [
    {"start": 3.0, "end": 6.2, "text": "腻子没干透你就刷漆，后期必裂。"},
    {"start": 30.5, "end": 35.0, "text": "零点八兆帕，保三十分钟"},
]


# ---- 纯函数（nlp/points）-------------------------------------------------

def test_verify_quote_tolerates_case_width_and_spaces():
    assert verify_quote("ABC　ｄｅｆ", "x abc DEF y")          # 全角/大小写/空白
    assert verify_quote("零点八兆帕保三十分钟", "先打压，零点八兆帕，保三十分钟")


def test_verify_quote_rejects_empty_and_overlong():
    assert verify_quote("", "abc") is False
    assert verify_quote("x" * 61, "x" * 100) is False
    assert verify_quote("不存在", "腻子没干透") is False


def test_locate_quote_hits_first_matching_segment():
    assert locate_quote("腻子没干透你就刷漆", SEGS) == 3.0
    assert locate_quote("零点八兆帕保三十分钟", SEGS) == 30.5   # 空白差异归一化命中


def test_locate_quote_miss_or_empty_returns_none():
    assert locate_quote("不存在的句子", SEGS) is None
    assert locate_quote("", SEGS) is None
    assert locate_quote("腻子没干透", []) is None


def test_locate_quote_spans_multiple_segments():
    """实测教训：30 字引句常跨多个 ASR 段（段粒度 2~4s）→ 拼接全文后定位。"""
    segs = [
        {"start": 0.0, "end": 4.0, "text": "先说结论，现在大概是转了一个月左右"},
        {"start": 4.0, "end": 8.5, "text": "腻子没干透你就刷漆"},
        {"start": 8.5, "end": 12.0, "text": "后期必裂，返工成本翻倍"},
    ]
    assert locate_quote("腻子没干透你就刷漆后期必裂", segs) == 4.0   # 起始所在段
    assert locate_quote("先说结论现在大概", segs) == 0.0


# ---- repo.add_points 分诊--------------------------------------------------

def _drafts():
    return [
        PointDraft(category="B", content="开裂→腻子未干→干透再刷→无裂",
                   quote="腻子没干透你就刷漆"),
        PointDraft(category="A", content="打压 0.8MPa 保 30min", quote="编造的引句"),
        PointDraft(category="A", content="图集无音轨的经验", quote=""),   # 视频级
    ]


def test_add_points_triage_and_timestamp_backfill(repo):
    n_active, n_unverified = repo.add_points(
        "sec", "a1", "V1", _drafts(),
        "他说：腻子没干透你就刷漆，后期必裂。", SEGS, "m")
    assert (n_active, n_unverified) == (2, 1)
    rows = repo.points_for_video("a1")
    hit = next(r for r in rows if r["quote"] == "腻子没干透你就刷漆")
    assert hit["status"] == "active" and hit["source_t"] == 3.0
    assert hit["source_label"] == "V1" and hit["chapter"] is None
    assert next(r for r in rows if r["quote"] == "编造的引句")["status"] == "unverified"
    assert next(r for r in rows if r["quote"] == "")["status"] == "active"  # 视频级合法


def test_add_points_truncates_at_eight(repo):
    pts = [PointDraft(category="C", content=f"条目{i}") for i in range(10)]
    n_active, _ = repo.add_points("sec", "a1", "V1", pts, "", [], "m")
    assert n_active == 8 and len(repo.points_for_video("a1")) == 8


def test_has_points_idempotent_gate(repo):
    assert repo.has_points("a1") is False
    repo.add_points("sec", "a1", "V1", _drafts(), "腻子没干透你就刷漆", SEGS, "m")
    assert repo.has_points("a1") is True   # unverified 也算已提取（增量不重跑）


def test_set_point_status_guard(repo):
    repo.add_points("sec", "a1", "V1", _drafts(), "腻子没干透你就刷漆", SEGS, "m")
    pid = repo.points_for_video("a1")[0]["id"]
    repo.set_point_status(pid, "dropped")
    assert repo.points_for_video("a1")[0]["status"] == "dropped"
    with pytest.raises(ValueError):
        repo.set_point_status(pid, "merged")      # merged 只归归并流程
    with pytest.raises(ValueError):
        repo.set_point_status(99999, "active")    # 不存在的条目


def test_points_for_filters_by_status(repo):
    repo.add_points("sec", "a1", "V1", _drafts(), "腻子没干透你就刷漆", SEGS, "m")
    assert len(repo.points_for("sec")) == 2            # 默认只取 active
    assert len(repo.points_for("sec", status=None)) == 3


def test_search_points_escapes_and_filters(repo):
    drafts = _drafts() + [PointDraft(category="C", content="效率涨了50%", quote=""),
                          PointDraft(category="C", content="涨了50倍的经验", quote="")]
    repo.add_points("sec", "a1", "V1", drafts, "腻子没干透你就刷漆", SEGS, "m")
    assert repo.search_points("sec", "") == []                       # 空 kw 不检索
    hits = repo.search_points("sec", "50%")
    assert [r["content"] for r in hits] == ["效率涨了50%"]           # % 已转义=字面
    assert repo.search_points("sec", "不存在的关键词") == []
    repo.set_point_status(repo.points_for_video("a1")[0]["id"], "dropped")
    assert all(r["id"] != repo.points_for_video("a1")[0]["id"]
               for r in repo.search_points("sec", "打压"))           # dropped 不出


def test_purge_points_scoped(repo):
    repo.add_points("sec", "a1", "V1", _drafts(), "腻子没干透你就刷漆", SEGS, "m")
    assert repo.purge_points("sec", "a2") == 0
    assert repo.purge_points("sec", "a1") == 3
    assert repo.has_points("a1") is False


def test_points_stats_two_dimensions(repo):
    repo.add_points("sec", "a1", "V1", _drafts(), "腻子没干透你就刷漆", SEGS, "m")
    st = repo.points_stats("sec")
    assert st["by_status"] == {"active": 2, "unverified": 1}
    assert st["by_category"] == {"A": 2, "B": 1}
