"""tests/test_report.py —— T7.1：map-reduce 编排 + render 本地统计表注入（mock LLM）。"""

import json
from pathlib import Path

import pytest

from dva.config import load_config
from dva.db.repo import Repo
from dva.db.schema import connect
from dva.models import Transcript, VideoMeta
from dva.report.render import render, render_stats_table

MAP_JSON = {"theme_dist": "教程为主", "patterns": "口播+代码"}
REDUCE_JSON = {"markdown": "# 报告\n\n正文"}


@pytest.fixture
def cfg(tmp_path):
    return load_config(root=tmp_path)


class FakeMsg:
    def __init__(self, content):
        self.content = content


class FakeChoice:
    def __init__(self, content):
        self.message = FakeMsg(content)
        self.finish_reason = "stop"


class FakeResp:
    def __init__(self, content):
        self.choices = [FakeChoice(content)]


class FakeCompletions:
    """按请求内容路由：SYS_MAP 请求 → map JSON；SYS_REDUCE 请求 → reduce JSON。"""

    def __init__(self):
        self.calls = []

    def create(self, **kw):
        self.calls.append(kw)
        sys_text = kw["messages"][0]["content"]
        if "账号分析师" in sys_text:
            return FakeResp(json.dumps(MAP_JSON, ensure_ascii=False))
        if "诊断顾问" in sys_text:
            return FakeResp(json.dumps(REDUCE_JSON, ensure_ascii=False))
        return FakeResp('{"ok": true}')  # probe 探针


def _seed(repo):
    repo.upsert_videos([
        VideoMeta.from_raw({"aweme_id": f"a{i}", "desc": f"视频{i}", "duration": 60},
                           sec_uid="sec-test")
        for i in range(3)])
    for i in range(3):
        repo.set_transcript(Transcript(aweme_id=f"a{i}", source="asr", full_text=f"文本{i}"))
    repo.set_summary("a0", type("S", (), {
        "theme": "美食", "content_type": "教程", "one_liner": "x",
        "key_points": "[]", "entities": "[]", "hook_analysis": ""})(), "m",
        status="structured")


def test_render_stats_table_injection():
    stats = {"video_total": 10, "summary_total": 8, "avg_digg": 120, "max_digg": 999,
             "total_play": 5000, "avg_duration": 90,
             "theme_dist": [{"theme": "美食", "n": 4, "avg_digg": 100}],
             "post_hours": [{"hour": 20, "n": 3}],
             "top20": [{"desc": "葱油拌面", "digg_count": 999, "comment_count": 10,
                        "share_count": 2, "collect_count": 5}]}
    out = render_stats_table(stats)
    assert "本地生成" in out and "| 主题 | 条数 | 占比 |" in out
    assert "40%" in out                                  # 4/10
    assert "葱油拌面" in out and "999" in out


def test_render_dual_write(cfg, tmp_path):
    stats = {"video_total": 1, "summary_total": 0}
    p = render("# 报告", stats, tmp_path / "reports")
    assert p.name == "latest.md"
    assert p.read_text("utf-8").startswith("# 报告")
    assert "账号统计" in p.read_text("utf-8")


def test_build_report_end_to_end(cfg, monkeypatch, tmp_path):
    """map-reduce 全链路（mock LLM）：报告落盘 + save_report 记录。"""
    import dva.nlp.report as rp

    repo = Repo(connect(tmp_path / "t.db"))
    _seed(repo)
    fake = FakeCompletions()
    monkeypatch.setenv("DVA_LLM_KEY", "test-key")
    monkeypatch.setattr("openai.OpenAI", lambda **kw: type(
        "O", (), {"chat": type("C", (), {"completions": fake})()})())

    monkeypatch.setattr(rp, "_open_repo", lambda path: (None, repo))

    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    path = rp.build_report(cfg, "sec-test", console=silent)
    md = path.read_text("utf-8")
    assert md.startswith("# 报告")                       # 模型 markdown
    assert "账号统计" in md                              # 本地统计表已注入
    assert "视频1" in md                                 # top20 表有数据
    row = repo.conn.execute("SELECT report_md FROM blogger_reports").fetchone()
    assert "报告" in row["report_md"]
    # probe 探针 1 + map 恰 1 批（3 条 < batch 30）+ reduce 1 = 3 次
    assert len(fake.calls) == 3


class FlakyMapCompletions(FakeCompletions):
    """map 第 1 批 3 次重试全炸（LLMSDKFailed），其余批与 reduce 正常。"""

    def __init__(self):
        super().__init__()
        self.map_calls = 0

    def create(self, **kw):
        if "账号分析师" in kw["messages"][0]["content"]:
            self.map_calls += 1
            if self.map_calls <= 3:  # 第 1 批：3 次退避重试全失败
                raise RuntimeError("连接被重置")
            return FakeResp(json.dumps(MAP_JSON, ensure_ascii=False))
        return super().create(**kw)


class DeadMapCompletions(FakeCompletions):
    """map 全批炸（LLM 宕机模拟）。"""

    def create(self, **kw):
        if "账号分析师" in kw["messages"][0]["content"]:
            raise RuntimeError("连接被重置")
        return super().create(**kw)


def test_build_report_survives_one_failed_batch(cfg, monkeypatch, tmp_path):
    """回归：单 map 批重试耗尽 → 占位落项，报告带缺口生成（不再炸全报告）。"""
    import dataclasses

    import dva.nlp.report as rp
    from dva.nlp import client as cl

    repo = Repo(connect(tmp_path / "t.db"))
    _seed(repo)
    # 凑 6 条 structured（batch=2 → 3 批）：失败 1/3 批可容忍，>1/3 才中止
    repo.upsert_videos([VideoMeta.from_raw(
        {"aweme_id": f"b{i}", "desc": f"视频b{i}", "duration": 60},
        sec_uid="sec-test") for i in range(5)])
    for i in range(5):
        repo.set_summary(f"b{i}", type("S", (), {
            "theme": "美食", "content_type": "教程", "one_liner": "x",
            "key_points": "[]", "entities": "[]", "hook_analysis": ""})(),
            "m", status="structured")
    fake = FlakyMapCompletions()
    monkeypatch.setenv("DVA_LLM_KEY", "test-key")
    monkeypatch.setattr("openai.OpenAI", lambda **kw: type(
        "O", (), {"chat": type("C", (), {"completions": fake})()})())
    monkeypatch.setattr(rp, "_open_repo", lambda path: (None, repo))
    monkeypatch.setattr(cl, "_sleep", lambda s: None)

    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    path = rp.build_report(dataclasses.replace(cfg, llm_batch=2), "sec-test",
                           console=silent)
    assert path.exists()
    # 失败批的占位说明进入了 reduce 输入
    reduce_call = next(c for c in fake.calls if "诊断顾问" in c["messages"][0]["content"])
    assert "本批归纳失败" in reduce_call["messages"][1]["content"]
    assert fake.map_calls == 5  # 第 1 批 3 次重试 + 第 2、3 批各 1 次成功


def test_build_report_aborts_when_all_batches_fail(cfg, monkeypatch, tmp_path):
    """全部 map 批失败 → 明确中止（不产出全缺口报告）。"""
    import dataclasses

    import dva.nlp.report as rp
    from dva.nlp import client as cl

    repo = Repo(connect(tmp_path / "t.db"))
    _seed(repo)
    fake = DeadMapCompletions()
    monkeypatch.setenv("DVA_LLM_KEY", "test-key")
    monkeypatch.setattr("openai.OpenAI", lambda **kw: type(
        "O", (), {"chat": type("C", (), {"completions": fake})()})())
    monkeypatch.setattr(rp, "_open_repo", lambda path: (None, repo))
    monkeypatch.setattr(cl, "_sleep", lambda s: None)

    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    with pytest.raises(RuntimeError, match="中止报告生成"):
        rp.build_report(dataclasses.replace(cfg, llm_batch=1), "sec-test",
                        console=silent)
