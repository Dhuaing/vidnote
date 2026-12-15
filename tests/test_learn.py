"""tests/test_learn.py —— vidnote learn：转写→手册合成全链路（mock LLM）+ 落库。"""

import json
from pathlib import Path

import pytest

from vidnote.config import load_config
from vidnote.db.repo import Repo
from vidnote.db.schema import connect
from vidnote.models import Transcript, VideoMeta

MAP_JSON = {"markdown": "A 设计经验：单表 CRUD 起步 (V1)"}
HALF_TXT = "半程合并材料。" * 60          # ≥200 字（_merge 短输出保护）
FINAL_MD = ("# 《AI 编程一线实战手册》\n\n第一章 AI 编程怎么设计\n\n"
            "先拿到真实表结构，用任意能连数据库的语言写接口做增删改查；"
            "先跑通单表 CRUD，再逐表串联成业务闭环。保留全部数字与来源。\n\n" * 4)


@pytest.fixture
def cfg(tmp_path):
    return load_config(root=tmp_path)


class FakeMsg:
    def __init__(self, content):
        self.content = content


class FakeChoice:
    def __init__(self, content, finish="stop"):
        self.message = FakeMsg(content)
        self.finish_reason = finish


class FakeResp:
    def __init__(self, content, finish="stop"):
        self.choices = [FakeChoice(content, finish)]


class FakeCompletions:
    """按请求内容路由：map 提取 → JSON；半程合并 → JSON；终稿/续写 → 纯文本。"""

    def __init__(self, final_finish="stop", final_md=None):
        self.calls = []
        self.final_finish = final_finish
        self.final_md = final_md or FINAL_MD

    def create(self, **kw):
        self.calls.append(kw)
        text = kw["messages"][-1]["content"]   # map 含 system 前置消息 → 按末条 user 路由
        if "提取三类材料" in text:
            return FakeResp(json.dumps(MAP_JSON, ensure_ascii=False))
        if "来源编号超出范围" in text:                # 修复轮：返回已清理的干净稿
            return FakeResp(FINAL_MD)
        if "合成一本" in text or "续写" in text:      # 终稿/续写（终稿含"第一轮合并"字样，先判）
            return FakeResp(self.final_md, self.final_finish)
        if "第一轮合并" in text:
            return FakeResp(json.dumps({"markdown": HALF_TXT}, ensure_ascii=False))
        return FakeResp('{"ok": true}')  # probe 探针


def _seed(repo, n=3):
    repo.upsert_videos([
        VideoMeta.from_raw({"aweme_id": f"a{i}", "desc": f"视频{i}", "duration": 60},
                           sec_uid="sec-test")
        for i in range(n)])
    for i in range(n):
        repo.set_transcript(Transcript(aweme_id=f"a{i}", source="asr",
                                       full_text=f"口播转写内容{i}"))
        repo.set_summary(f"a{i}", type("S", (), {
            "theme": "AI编程", "content_type": "教程", "one_liner": "x",
            "key_points": "[]", "entities": "[]", "hook_analysis": ""})(),
            "m", status="structured")


def test_build_manual_end_to_end(cfg, monkeypatch, tmp_path):
    """map → 终稿：落盘 + save_learn 记录（3 条 = 1 批，跳过半程合并）。"""
    import vidnote.nlp.learn as ln

    repo = Repo(connect(tmp_path / "t.db"))
    _seed(repo)
    fake = FakeCompletions()
    monkeypatch.setenv("VIDNOTE_LLM_KEY", "test-key")
    monkeypatch.setattr("openai.OpenAI", lambda **kw: type(
        "O", (), {"chat": type("C", (), {"completions": fake})()})())
    monkeypatch.setattr(ln, "_open_repo", lambda path: (None, repo))

    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    path = ln.build_manual(cfg, "sec-test", console=silent)

    assert path.name == ln.MANUAL_NAME
    md = path.read_text("utf-8")
    assert md.startswith("# 《AI 编程一线实战手册》")
    row = repo.conn.execute(
        "SELECT manual_md, video_total FROM learn_manuals").fetchone()
    assert "实战手册" in row["manual_md"] and row["video_total"] == 3
    # map 1 + 终稿 1 = 2 次（build_manual 显式传 mode，不触发 probe；≤2 批无半程）
    assert len(fake.calls) == 2
    # 默认 model_learn=deepseek-flash：learn 调用走 model_learn
    assert all(c["model"] == "deepseek-flash" for c in fake.calls)


def test_learn_model_learn_empty_inherits_global(cfg, monkeypatch, tmp_path):
    """model_learn 留空 = 跟随全局 model（单后端场景，如全硅基流动）。"""
    import dataclasses

    import vidnote.nlp.learn as ln

    cfg = dataclasses.replace(cfg, llm_model="Qwen/Qwen2.5-7B-Instruct",
                              llm_model_learn="")
    repo = Repo(connect(tmp_path / "t.db"))
    _seed(repo)
    fake = FakeCompletions()
    monkeypatch.setenv("VIDNOTE_LLM_KEY", "test-key")
    monkeypatch.delenv("VIDNOTE_LLM_KEY_LEARN", raising=False)
    monkeypatch.setattr("openai.OpenAI", lambda **kw: type(
        "O", (), {"chat": type("C", (), {"completions": fake})()})())
    monkeypatch.setattr(ln, "_open_repo", lambda path: (None, repo))

    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    ln.build_manual(cfg, "sec-test", console=silent)

    assert len(fake.calls) == 2
    assert all(c["model"] == "Qwen/Qwen2.5-7B-Instruct" for c in fake.calls)


def test_learn_reduce_usage_and_db_use_learn_model(cfg, monkeypatch, tmp_path):
    """全局模型与 Learn 模型不同时，Map/Reduce/落库统一使用 Learn 配置。"""
    import dataclasses
    import vidnote.nlp.learn as ln

    cfg = dataclasses.replace(
        cfg,
        llm_model="Qwen/Qwen2.5-7B-Instruct",
        llm_base_url="https://global.example/v1",
        llm_model_learn="deepseek-ai/DeepSeek-V4.1-Flash",
        llm_base_url_learn="https://learn.example/v1",
    )
    repo = Repo(connect(tmp_path / "t.db"))
    _seed(repo)
    fake = FakeCompletions()
    clients = []

    def fake_openai(**kwargs):
        clients.append(kwargs)
        return type("O", (), {"chat": type("C", (), {"completions": fake})()})()

    usage_records = []
    monkeypatch.setenv("VIDNOTE_LLM_KEY_LEARN", "learn-key")
    monkeypatch.setattr("openai.OpenAI", fake_openai)
    monkeypatch.setattr("vidnote.nlp.client._record_usage",
                        lambda cfg_, model, usage, purpose, *extra, **kwargs:
                        usage_records.append((cfg_.llm_model, model, purpose)))
    monkeypatch.setattr(ln, "_open_repo", lambda path: (None, repo))
    silent = type("C", (), {"print": lambda self, *a, **k: None})()

    ln.build_manual(cfg, "sec-test", console=silent)

    assert clients and clients[0]["base_url"] == "https://learn.example/v1"
    assert all(call["model"] == "deepseek-ai/DeepSeek-V4.1-Flash"
               for call in fake.calls)
    saved = repo.conn.execute(
        "SELECT model FROM learn_manuals WHERE sec_uid='sec-test'").fetchone()
    assert saved["model"] == "deepseek-ai/DeepSeek-V4.1-Flash"
    assert usage_records and all(
        cfg_model == model == "deepseek-ai/DeepSeek-V4.1-Flash"
        for cfg_model, model, _purpose in usage_records)


def test_map_cache_invalidates_when_transcript_changes(cfg, monkeypatch, tmp_path):
    """相同视频数量但转写内容改变，必须重新生成 Map。"""
    import vidnote.nlp.learn as ln

    repo = Repo(connect(tmp_path / "t.db"))
    _seed(repo)
    fake = FakeCompletions()
    monkeypatch.setenv("VIDNOTE_LLM_KEY", "test-key")
    monkeypatch.setattr("openai.OpenAI", lambda **kw: type(
        "O", (), {"chat": type("C", (), {"completions": fake})()})())
    monkeypatch.setattr(ln, "_open_repo", lambda path: (None, repo))
    silent = type("C", (), {"print": lambda self, *a, **k: None})()

    ln.build_manual(cfg, "sec-test", console=silent)
    first_calls = len(fake.calls)
    repo.set_transcript(Transcript(aweme_id="a0", source="asr",
                                   full_text="转写内容发生了变化"))
    ln.build_manual(cfg, "sec-test", console=silent)
    assert len(fake.calls) == first_calls + 2  # 新 Map + 新终稿


def test_build_manual_continues_on_truncation(cfg, monkeypatch, tmp_path):
    """终稿 finish_reason=length → 自动续写拼接。"""
    import vidnote.nlp.learn as ln

    repo = Repo(connect(tmp_path / "t.db"))
    _seed(repo)
    fake = FakeCompletions(final_finish="length")
    monkeypatch.setenv("VIDNOTE_LLM_KEY", "test-key")
    monkeypatch.setattr("openai.OpenAI", lambda **kw: type(
        "O", (), {"chat": type("C", (), {"completions": fake})()})())
    monkeypatch.setattr(ln, "_open_repo", lambda path: (None, repo))

    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    path = ln.build_manual(cfg, "sec-test", console=silent)
    # probe 1 + map 1 + 终稿 1 + 续写 1 = 4 次
    assert len(fake.calls) == 4
    assert path.read_text("utf-8").startswith("# 《AI 编程一线实战手册》")


def test_build_manual_requires_transcript(cfg, tmp_path):
    """无转写 → 报错而非空手册。"""
    import vidnote.nlp.learn as ln

    repo = Repo(connect(tmp_path / "t.db"))
    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    with pytest.raises(RuntimeError, match="先跑 vidnote extract"):
        ln.build_manual(cfg, "sec-test", console=silent)


def test_build_manual_repair_out_of_range_source(cfg, monkeypatch, tmp_path):
    """终稿含假来源（V99 > 74）→ 自动触发修复轮并落库修订稿。"""
    import vidnote.nlp.learn as ln

    repo = Repo(connect(tmp_path / "t.db"))
    _seed(repo)
    fake = FakeCompletions(final_md=FINAL_MD + "\n泛泛条目 (V99)（个人经验）")
    monkeypatch.setenv("VIDNOTE_LLM_KEY", "test-key")
    monkeypatch.setattr("openai.OpenAI", lambda **kw: type(
        "O", (), {"chat": type("C", (), {"completions": fake})()})())
    monkeypatch.setattr(ln, "_open_repo", lambda path: (None, repo))

    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    path = ln.build_manual(cfg, "sec-test", console=silent)
    # map 1 + 终稿 1 + 修复 1 = 3 次；修复轮返回干净稿，落盘无越界来源
    assert len(fake.calls) == 3
    md = path.read_text("utf-8")
    assert "(V99)" not in md and "实战手册" in md


def test_map_cache_reuse(cfg, monkeypatch, tmp_path):
    """map 结果落缓存：第二次运行 map 不再调用（终稿仍重跑）。"""
    import vidnote.nlp.learn as ln

    repo = Repo(connect(tmp_path / "t.db"))
    _seed(repo)
    fake = FakeCompletions()
    monkeypatch.setenv("VIDNOTE_LLM_KEY", "test-key")
    monkeypatch.setattr("openai.OpenAI", lambda **kw: type(
        "O", (), {"chat": type("C", (), {"completions": fake})()})())
    monkeypatch.setattr(ln, "_open_repo", lambda path: (None, repo))

    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    ln.build_manual(cfg, "sec-test", console=silent)
    n_first = len(fake.calls)
    ln.build_manual(cfg, "sec-test", console=silent)
    # 第二次：map 走缓存不再调用，只有终稿 1 次
    assert len(fake.calls) == n_first + 1
    assert not list((cfg.paths.cache / "learn").glob("*.tmp"))


def test_map_cache_corruption_self_heals(cfg, monkeypatch, tmp_path):
    """回归：map 缓存损坏（半截 JSON）→ 删除重建该批，不再崩全流程。"""
    import vidnote.nlp.learn as ln

    repo = Repo(connect(tmp_path / "t.db"))
    _seed(repo)
    fake = FakeCompletions()
    monkeypatch.setenv("VIDNOTE_LLM_KEY", "test-key")
    monkeypatch.setattr("openai.OpenAI", lambda **kw: type(
        "O", (), {"chat": type("C", (), {"completions": fake})()})())
    monkeypatch.setattr(ln, "_open_repo", lambda path: (None, repo))

    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    ln.build_manual(cfg, "sec-test", console=silent)  # 首跑：落缓存
    cache_files = list((cfg.paths.cache / "learn").glob("learn_map_sec-test_*.json"))
    assert len(cache_files) == 1
    cf = cache_files[0]
    cf.write_text('{"markdown": "半截写入', encoding="utf-8")  # 模拟损坏

    path = ln.build_manual(cfg, "sec-test", console=silent)  # 重跑：应重建而非崩
    assert path.read_text("utf-8").startswith("# 《AI 编程一线实战手册》")
    # 第二次：map 缓存损坏被重建（重新调用 1 次）+ 终稿 1 次
    assert len(fake.calls) == 4


class FlakyFinalCompletions(FakeCompletions):
    """终稿调用前 2 次炸（网络抖动），第 3 次成功——验证 _plain 重试。"""

    def __init__(self):
        super().__init__()
        self.final_calls = 0

    def create(self, **kw):
        text = kw["messages"][0]["content"]
        if "合成一本" in text or "续写" in text:
            self.final_calls += 1
            if self.final_calls <= 2:
                raise RuntimeError("网络抖动")
        return super().create(**kw)


def test_final_call_retries_on_transient_error(cfg, monkeypatch, tmp_path):
    """回归：终稿（最贵调用）网络抖动 → 3 次退避重试后成功，不再一炸全断。"""
    import vidnote.nlp.learn as ln

    repo = Repo(connect(tmp_path / "t.db"))
    _seed(repo)
    fake = FlakyFinalCompletions()
    monkeypatch.setenv("VIDNOTE_LLM_KEY", "test-key")
    monkeypatch.setattr("openai.OpenAI", lambda **kw: type(
        "O", (), {"chat": type("C", (), {"completions": fake})()})())
    monkeypatch.setattr(ln, "_open_repo", lambda path: (None, repo))
    monkeypatch.setattr(ln, "_sleep", lambda s: None)

    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    path = ln.build_manual(cfg, "sec-test", console=silent)
    assert path.read_text("utf-8").startswith("# 《AI 编程一线实战手册》")
    assert fake.final_calls == 3  # 前两次炸 + 第 3 次成功
