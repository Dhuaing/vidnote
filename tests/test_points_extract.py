"""tests/test_points_extract.py —— T-K1.2 条目提取：三态/缓存/增量幂等/熔断（mock LLM）。"""

import json

import pytest

from vidnote.config import load_config
from vidnote.db.repo import Repo
from vidnote.db.schema import connect
from vidnote.models import Segment, Transcript, VideoMeta, VideoSummary

POINTS_JSON = {"points": [
    {"category": "B", "content": "开裂→腻子未干→干透再刷→无裂",
     "quote": "腻子没干透你就刷漆"},
    {"category": "A", "content": "打压验收 0.8MPa",
     "quote": "零点八兆帕，保三十分钟"},
]}

SEGS = [
    {"start": 3.0, "end": 6.2, "text": "腻子没干透你就刷漆，后期必裂。"},
    {"start": 30.5, "end": 35.0, "text": "零点八兆帕，保三十分钟"},
]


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
    """按序返回响应；异常也按序抛。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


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


def _seed(repo, n, with_segments=False):
    repo.upsert_videos([
        VideoMeta.from_raw({"aweme_id": f"a{i}", "desc": f"视频{i}", "duration": 60},
                           sec_uid="sec-test")
        for i in range(n)])
    for i in range(n):
        segs = [Segment(**s) for s in SEGS] if with_segments else []
        repo.set_transcript(Transcript(
            aweme_id=f"a{i}", source="asr",
            full_text="口播：腻子没干透你就刷漆，后期必裂。零点八兆帕保三十分钟。",
            segments=segs))
        repo.set_summary(f"a{i}", VideoSummary(
            theme="装修", content_type="教程", one_liner="避坑"), "m",
            status="structured")


def _patch_llm(monkeypatch, fake, repo):
    monkeypatch.setenv("VIDNOTE_LLM_KEY", "test-key")
    monkeypatch.setattr("openai.OpenAI", lambda **kw: FakeOpenAI(fake))
    monkeypatch.setattr("vidnote.nlp.learn._sleep", lambda s: None)
    monkeypatch.setattr("vidnote.nlp.client._sleep", lambda s: None)   # chat 重试退避
    monkeypatch.setattr("vidnote.nlp.learn._open_repo", lambda path: (None, repo))


def _silent():
    return type("C", (), {"print": lambda self, *a, **k: None})()


def test_run_points_structured_with_timestamp_backfill(cfg, repo, monkeypatch):
    from vidnote.nlp.learn import run_points

    _seed(repo, 1, with_segments=True)
    fake = FakeCompletions([FakeResp(json.dumps(POINTS_JSON))])
    _patch_llm(monkeypatch, fake, repo)

    stats = run_points(cfg, "sec-test", console=_silent())

    assert stats["structured"] == 1
    rows = repo.points_for("sec-test")
    assert len(rows) == 2
    by_quote = {r["quote"]: r for r in rows}
    assert by_quote["腻子没干透你就刷漆"]["source_t"] == 3.0    # quote → segments 定位回填
    assert by_quote["腻子没干透你就刷漆"]["source_label"] == "V1"
    assert by_quote["零点八兆帕，保三十分钟"]["source_t"] == 30.5
    assert rows[0]["model"] == "deepseek-flash"                 # model_learn 默认
    assert len(fake.calls) == 1


def test_run_points_incremental_p7(cfg, repo, monkeypatch):
    """P7 增量语义：重跑调用数 = 新视频数；既有条目全跳过。"""
    from vidnote.nlp.learn import run_points

    _seed(repo, 3)
    fake = FakeCompletions([FakeResp(json.dumps(POINTS_JSON))] * 4)
    _patch_llm(monkeypatch, fake, repo)

    stats = run_points(cfg, "sec-test", console=_silent())
    assert stats["structured"] == 3 and stats["skipped"] == 0
    assert len(fake.calls) == 3

    stats = run_points(cfg, "sec-test", console=_silent())
    assert stats["skipped"] == 3 and stats["structured"] == 0
    assert len(fake.calls) == 3                  # 0 新调用

    # 博主更新：新增 1 条视频 → 只调 1 次
    _seed(repo, 4)
    stats = run_points(cfg, "sec-test", console=_silent())
    assert stats["skipped"] == 3 and stats["structured"] == 1
    assert len(fake.calls) == 4


def test_run_points_empty_cached_no_recall(cfg, repo, monkeypatch):
    """无干货视频：empty 也是合法终态并写缓存——重跑 0 调用（不反复空烧）。"""
    from vidnote.nlp.learn import run_points

    _seed(repo, 1)
    fake = FakeCompletions([FakeResp(json.dumps({"points": []})), FakeResp(
        json.dumps({"points": []}))])
    _patch_llm(monkeypatch, fake, repo)

    stats = run_points(cfg, "sec-test", console=_silent())
    assert stats["empty"] == 1 and len(repo.points_for("sec-test")) == 0

    stats = run_points(cfg, "sec-test", console=_silent())
    assert stats["empty"] == 1                   # 走缓存
    assert len(fake.calls) == 1                  # 0 新调用


def test_run_points_refused_not_cached(cfg, repo, monkeypatch):
    from vidnote.nlp.learn import run_points

    _seed(repo, 1)
    fake = FakeCompletions([FakeResp("", finish="content_filter")] * 2)
    _patch_llm(monkeypatch, fake, repo)

    stats = run_points(cfg, "sec-test", console=_silent())
    assert stats["refused"] == 1 and len(repo.points_for("sec-test")) == 0
    # refused 不写缓存 → 重跑会重试（本用例只验证首跑语义）


def test_run_points_degraded_breaker(cfg, repo, monkeypatch):
    """连续 5 条 degraded → 熔断中止本轮；degraded 不缓存，重跑续传。"""
    from vidnote.nlp.learn import run_points

    _seed(repo, 6)
    fake = FakeCompletions([RuntimeError("LLM 不可用")] * 30)
    _patch_llm(monkeypatch, fake, repo)

    stats = run_points(cfg, "sec-test", console=_silent())
    assert stats["degraded"] == 5                # 第 6 条未跑（熔断）
    assert len(fake.calls) == 15                 # 每条重试 3 次 × 5 条


def test_extract_invalid_entries_dropped(cfg, repo, monkeypatch):
    """单条非法（category 越界）丢弃不影响其余——B.10 容错约定。"""
    from vidnote.nlp.learn import run_points

    _seed(repo, 1)
    bad = {"points": [
        {"category": "X", "content": "非法分类"},
        {"category": "A", "content": "合法条目", "quote": "腻子没干透你就刷漆"},
    ]}
    fake = FakeCompletions([FakeResp(json.dumps(bad))])
    _patch_llm(monkeypatch, fake, repo)

    stats = run_points(cfg, "sec-test", console=_silent())
    assert stats["structured"] == 1
    rows = repo.points_for("sec-test")
    assert len(rows) == 1 and rows[0]["category"] == "A"
