"""tests/test_llm_probe.py —— T6.1/T6.2：能力探测三档 + chat_structured 降级 + prompts 截断 + 摘要落库。

mock openai.OpenAI / LLMClient.o → 零网络、不需要 VIDNOTE_LLM_KEY。
"""

import json
from pathlib import Path

import pytest

import vidnote.nlp.client as client_mod
from vidnote.config import load_config
from vidnote.db.repo import Repo
from vidnote.db.schema import connect
from vidnote.models import OcrFrame, Segment, SummaryDegraded, Transcript, VideoMeta, VideoSummary
from vidnote.nlp.client import (
    LLMSDKFailed,
    LLMClient,
    extract_json_block,
    probe_and_cache,
)
from vidnote.nlp.prompts import clip_transcript, ocr_residual
from vidnote.nlp.summarize import summarize_video

FIX = Path(__file__).parent / "fixtures"


# ---- fakes ---------------------------------------------------------------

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
    def __init__(self, script):
        self.chat = type("C", (), {})()
        self.chat.completions = FakeCompletions(script)


@pytest.fixture
def cfg(tmp_path):
    return load_config(root=tmp_path)


# ---- extract_json_block --------------------------------------------------

def test_extract_json_block_variants():
    assert extract_json_block('```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json_block('{"a": 1}') == {"a": 1}
    assert extract_json_block('废话 {"a": 1} 废话') == {"a": 1}
    assert extract_json_block("不是 json") is None
    assert extract_json_block("") is None
    assert extract_json_block(None) is None


# ---- probe_and_cache -----------------------------------------------------

def test_probe_prefers_json_schema(cfg, monkeypatch):
    monkeypatch.setenv("VIDNOTE_LLM_KEY", "test-key")
    monkeypatch.setattr(client_mod, "time", type("T", (), {"time": staticmethod(lambda: 0)}))
    fake = FakeOpenAI([FakeResp('{"ok": true}')])
    monkeypatch.setattr("openai.OpenAI", lambda **kw: fake)
    assert probe_and_cache(cfg) == "json_schema"
    assert json.loads((cfg.paths.cache / "llm_caps.json").read_text("utf-8"))["mode"] == "json_schema"


def test_probe_falls_to_json_object_then_prompt(cfg, monkeypatch):
    monkeypatch.setenv("VIDNOTE_LLM_KEY", "test-key")
    err = RuntimeError("response_format unsupported")
    monkeypatch.setattr(client_mod, "time", type("T", (), {"time": staticmethod(lambda: 0)}))
    # schema 档抛错、object 档内容不合法、prompt 档成功
    fake = FakeOpenAI([err, FakeResp('{"ok": "yes"}'), FakeResp('{"ok": true}')])
    monkeypatch.setattr("openai.OpenAI", lambda **kw: fake)
    assert probe_and_cache(cfg) == "prompt_fallback"


def test_probe_cache_hit(cfg, monkeypatch):
    (cfg.paths.cache).mkdir(parents=True, exist_ok=True)
    (cfg.paths.cache / "llm_caps.json").write_text(
        json.dumps({"mode": "json_object", "ts": 2 ** 40}), encoding="utf-8")

    def _boom(**kw):  # 不应触网
        raise AssertionError("缓存命中不应探测")

    monkeypatch.setattr("openai.OpenAI", _boom)
    assert probe_and_cache(cfg) == "json_object"


def test_probe_all_fail_raises(cfg, monkeypatch):
    monkeypatch.setenv("VIDNOTE_LLM_KEY", "test-key")
    monkeypatch.setattr(client_mod, "time", type("T", (), {"time": staticmethod(lambda: 0)}))
    fake = FakeOpenAI([RuntimeError("x")] * 3)
    monkeypatch.setattr("openai.OpenAI", lambda **kw: fake)
    with pytest.raises(LLMSDKFailed):
        probe_and_cache(cfg)


# ---- chat_structured -----------------------------------------------------

def _client_with(script, mode="json_object", cfg=None):
    c = LLMClient.__new__(LLMClient)  # 跳过 __init__（不触 probe/key）
    c.o = FakeOpenAI(script)
    c.mode = mode
    c.cfg = cfg or type("C", (), {"llm_model": "test-model"})()
    return c


def test_chat_structured_success(cfg, monkeypatch):
    monkeypatch.setattr(client_mod, "_sleep", lambda s: None)
    c = _client_with([FakeResp('```json\n{"theme": "AI"}\n```')])
    data, mode = c.chat_structured([{"role": "user", "content": "x"}], None)
    assert data == {"theme": "AI"} and mode == "json_object"
    assert c.o.chat.completions.calls[0]["temperature"] == 0.2


def test_chat_structured_retries_then_ok(cfg, monkeypatch):
    monkeypatch.setattr(client_mod, "_sleep", lambda s: None)
    c = _client_with([RuntimeError("rate limited"), RuntimeError("again"),
                      FakeResp('{"ok": 1}')])
    data, mode = c.chat_structured([{"role": "user", "content": "x"}], None)
    assert data == {"ok": 1} and len(c.o.chat.completions.calls) == 3


def test_chat_structured_exhausted_raises(cfg, monkeypatch):
    monkeypatch.setattr(client_mod, "_sleep", lambda s: None)
    c = _client_with([RuntimeError("x")] * 3)
    with pytest.raises(LLMSDKFailed):
        c.chat_structured([{"role": "user", "content": "x"}], None)


def test_chat_structured_refused(cfg, monkeypatch):
    monkeypatch.setattr(client_mod, "_sleep", lambda s: None)
    c = _client_with([FakeResp("", finish="content_filter")])
    data, mode = c.chat_structured([{"role": "user", "content": "x"}], None)
    assert data is None and mode == "refused"      # 拒答：合法终态不重试


# ---- prompts 截断 ----------------------------------------------------------

def test_clip_transcript_keeps_head_and_tail():
    text = "A" * 1500 + "B" * 1500
    out = clip_transcript(text)
    assert len(out) < len(text)
    assert out.startswith("A") and out.endswith("B")     # 钩子与 CTA 必保
    assert "[...中间省略" in out
    assert clip_transcript("短文本") == "短文本"


def test_ocr_residual_truncates():
    ocrs = [OcrFrame(t=i * 2.0, text=f"画面文字{i:03d}" * 5, conf=0.9) for i in range(40)]
    out = ocr_residual(ocrs)
    assert "[...其余 10 条省略...]" in out
    assert out.count("[t=") == 11                       # 500 字截断先于 30 条上限生效
    assert ocr_residual([]) == ""
    short = ocr_residual([OcrFrame(t=0.0, text="短文本", conf=0.9)])
    assert short == "[t=0.0s] 短文本"


# ---- summarize_video 三态 --------------------------------------------------

def _meta():
    return {"aweme_id": "a1", "description": "标题", "hashtags": ["AI", "编程"]}


def _transcript():
    return {"full_text": "今天讲 AI 监督员的做法", "segments": [
        {"start": 0, "end": 1, "text": "今天讲 AI 监督员的做法"}]}


def test_summarize_video_structured(cfg):
    c = _client_with([FakeResp(json.dumps({
        "theme": "AI 编程", "content_type": "教程", "one_liner": "用监督 Agent 修正跑偏",
        "key_points": ["监督员模式"], "entities": ["GPT"], "hook_analysis": "GPT 不稳定"}))])
    status, obj = summarize_video(c, _meta(), _transcript(), [], cfg)
    assert status == "structured"
    assert isinstance(obj, VideoSummary) and obj.theme == "AI 编程"


def test_summarize_video_refused(cfg):
    c = _client_with([FakeResp("", finish="content_filter")])
    status, obj = summarize_video(c, _meta(), _transcript(), [], cfg)
    assert status == "refused" and isinstance(obj, SummaryDegraded)


def test_summarize_video_garbage_raises_after_retries(cfg, monkeypatch):
    """JSON 解析失败 → chat_structured 重试 3 次后抛 LLMSDKFailed
    （WIP 新语义；run_summarize 层捕获后转 degraded + 熔断计数，见
    test_run_summarize_degraded_save_no_nameerror）。"""
    from vidnote.nlp.client import LLMSDKFailed

    monkeypatch.setattr("vidnote.nlp.client._sleep", lambda s: None)
    c = _client_with([FakeResp("模型说了一堆但没给 JSON")] * 3)
    with pytest.raises(LLMSDKFailed):
        summarize_video(c, _meta(), _transcript(), [], cfg)


def test_run_summarize_degraded_save_no_nameerror(cfg, monkeypatch, tmp_path):
    """回归：LLM 调用异常 → 降级落库路径（_save 曾漏导入 clip_transcript 直接 NameError）。"""
    import vidnote.nlp.summarize as sz

    repo = Repo(connect(tmp_path / "t.db"))
    repo.upsert_videos([VideoMeta.from_raw(
        {"aweme_id": "a1", "desc": "标题"}, sec_uid="sec-test")])
    repo.set_transcript(Transcript(aweme_id="a1", source="asr", full_text="口播全文"))

    calls = {"n": 0}

    def create(**kw):
        text = kw["messages"][0]["content"]
        if "语音全文" not in text:          # probe 探针正常应答，只让摘要调用炸
            return type("R", (), {"choices": [type("C2", (), {
                "message": type("M", (), {"content": '{"ok": true}'})(),
                "finish_reason": "stop"})]})()
        raise RuntimeError("连接被重置")

    monkeypatch.setenv("VIDNOTE_LLM_KEY", "test-key")
    monkeypatch.setattr("openai.OpenAI", lambda **kw: type(
        "O", (), {"chat": type("C", (), {"completions": type(
            "P", (), {"create": staticmethod(create)})()})()})())
    monkeypatch.setattr(sz, "_open_repo", lambda p: (None, repo))
    monkeypatch.setattr(sz, "_sleep", lambda s: None)
    monkeypatch.setattr("vidnote.nlp.client._sleep", lambda s: None)

    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    r = sz.run_summarize(cfg, "sec-test", console=silent)
    assert r["degraded"] == 1
    assert repo.summary_status("a1") == "degraded"


def test_run_summarize_persists_and_idempotent(cfg, monkeypatch, tmp_path):
    """run_summarize：structured 落库 + 二次运行幂等（不再触 LLM）。"""
    import vidnote.nlp.summarize as sz

    repo = Repo(connect(tmp_path / "t.db"))
    repo.upsert_videos([VideoMeta.from_raw(
        {"aweme_id": "a1", "desc": "标题"}, sec_uid="sec-test")])
    repo.set_transcript(Transcript(aweme_id="a1", source="asr",
                                   full_text="今天讲 AI 监督员的做法"))

    good = {"theme": "美食", "content_type": "教程", "one_liner": "葱油拌面",
            "key_points": ["三步"], "entities": [], "hook_analysis": "三步搞定"}
    fake_openai = FakeOpenAI([FakeResp('{"ok": true}'),   # 第 1 响应：probe 探针
                              FakeResp(json.dumps(good))])  # 第 2 响应：真正的摘要调用
    monkeypatch.setenv("VIDNOTE_LLM_KEY", "test-key")
    monkeypatch.setattr("openai.OpenAI", lambda **kw: fake_openai)
    monkeypatch.setattr(sz, "_open_repo", lambda p: (None, repo))
    monkeypatch.setattr(sz, "_sleep", lambda s: None)
    monkeypatch.setattr("vidnote.nlp.client._sleep", lambda s: None)

    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    r1 = sz.run_summarize(cfg, "sec-test", console=silent)
    assert r1["structured"] == 1
    assert repo.summary_status("a1") == "structured"
    provenance = repo.conn.execute(
        "SELECT model, prompt_version, input_fingerprint, schema_version "
        "FROM summaries WHERE aweme_id='a1'").fetchone()
    assert provenance["model"] == cfg.llm_model
    assert provenance["prompt_version"] != "legacy"
    assert provenance["input_fingerprint"] != "legacy"
    assert provenance["schema_version"] == sz.SUMMARY_SCHEMA_VERSION

    r2 = sz.run_summarize(cfg, "sec-test", console=silent)  # 幂等
    assert r2["structured"] == 1
    # probe 用 temperature=0，摘要用 0.2 —— 以此区分
    summarize_calls = [c for c in fake_openai.chat.completions.calls
                       if c["temperature"] == 0.2]
    assert len(summarize_calls) == 1                         # 第二次未触 LLM


def test_run_summarize_breaker_trips(cfg, monkeypatch, tmp_path):
    """回归：连续 5 条 LLMSDKFailed → 熔断中止本轮（LLM 宕机时不再白烧重试）。"""
    import vidnote.nlp.summarize as sz
    from vidnote.nlp.client import LLMSDKFailed

    repo = Repo(connect(tmp_path / "t.db"))
    repo.upsert_videos([VideoMeta.from_raw(
        {"aweme_id": f"a{i}", "desc": "标题"}, sec_uid="sec-test") for i in range(7)])
    for i in range(7):
        repo.set_transcript(Transcript(aweme_id=f"a{i}", source="asr", full_text="口播全文"))

    calls = {"n": 0}

    def boom(*a, **k):
        calls["n"] += 1
        raise LLMSDKFailed("重试耗尽")

    monkeypatch.setenv("VIDNOTE_LLM_KEY", "test-key")
    monkeypatch.setattr("openai.OpenAI",
                        lambda **kw: FakeOpenAI([FakeResp('{"ok": true}')]))  # 探针应答
    monkeypatch.setattr(sz, "summarize_video", boom)
    monkeypatch.setattr(sz, "_open_repo", lambda p: (None, repo))
    monkeypatch.setattr(sz, "_sleep", lambda s: None)
    monkeypatch.setattr("vidnote.nlp.client._sleep", lambda s: None)

    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    r = sz.run_summarize(cfg, "sec-test", console=silent)
    assert calls["n"] == sz._BREAKER_TRIP          # 第 6、7 条不再触 LLM
    assert r["degraded"] == sz._BREAKER_TRIP
    assert not repo.summary_status("a5")           # 熔断点之后的条目未动（重跑续传）


def test_run_summarize_breaker_resets_on_success(cfg, monkeypatch, tmp_path):
    """间歇性失败（炸→好→炸→好）不熔断：有响应即服务存活，计数归零。"""
    import vidnote.nlp.summarize as sz
    from vidnote.models import VideoSummary
    from vidnote.nlp.client import LLMSDKFailed

    repo = Repo(connect(tmp_path / "t.db"))
    repo.upsert_videos([VideoMeta.from_raw(
        {"aweme_id": f"a{i}", "desc": "标题"}, sec_uid="sec-test") for i in range(4)])
    for i in range(4):
        repo.set_transcript(Transcript(aweme_id=f"a{i}", source="asr", full_text="口播全文"))

    good = VideoSummary(theme="t", content_type="c", one_liner="o",
                        key_points=["k"], entities=[], hook_analysis="h")
    seq = [LLMSDKFailed("x"), ("structured", good),
           LLMSDKFailed("x"), ("structured", good)]
    monkeypatch.setenv("VIDNOTE_LLM_KEY", "test-key")
    monkeypatch.setattr("openai.OpenAI",
                        lambda **kw: FakeOpenAI([FakeResp('{"ok": true}')]))  # 探针应答
    monkeypatch.setattr(sz, "summarize_video", lambda *a, **k: seq.pop(0))
    monkeypatch.setattr(sz, "_open_repo", lambda p: (None, repo))
    monkeypatch.setattr(sz, "_sleep", lambda s: None)
    monkeypatch.setattr("vidnote.nlp.client._sleep", lambda s: None)

    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    r = sz.run_summarize(cfg, "sec-test", console=silent)
    assert r["structured"] == 2 and r["degraded"] == 2  # 4 条全部处理，未熔断


# ---- 用量记账（P9/P13）-----------------------------------------------------

class _Usage:
    def __init__(self, p, c):
        self.prompt_tokens = p
        self.completion_tokens = c


def test_usage_recorded_and_summarized(cfg, monkeypatch):
    """成功调用记账 JSONL（含缓存命中字段）；usage_summary 聚合 + 成本估算。"""
    from vidnote.nlp import client as cl

    monkeypatch.setattr(cl, "_is_peak", lambda ts: True)   # 钉死时段，成本可断言
    resp = FakeResp('{"theme": "x"}')
    resp.usage = _Usage(100, 50)
    c = _client_with([resp], cfg=cfg)
    data, mode = c.chat_structured([{"role": "user", "content": "x"}], None)
    assert data == {"theme": "x"}

    path = cfg.paths.cache / "llm_usage.jsonl"
    assert path.exists()
    row = json.loads(path.read_text("utf-8").splitlines()[0])
    assert row["prompt_tokens"] == 100 and row["completion_tokens"] == 50
    assert row["cache_hit_tokens"] == 0     # 兼容端无该字段 → 0（保守全按未命中）
    assert row["purpose"] == "video"        # 默认用途标记

    s = cl.usage_summary(cfg)
    assert s["total_calls"] == 1 and s["total_prompt"] == 100
    # 高峰全未命中：100/1e6*2 + 50/1e6*8 = 0.0006
    assert s["total_cost_yuan"] == 0.0006


def test_usage_cache_hit_and_offpeak_pricing(cfg):
    """三档计价：命中 0.02 + 未命中 1 + 输出 4（空闲半价）；高峰翻倍。"""
    import json as _json

    from vidnote.nlp import client as cl

    path = cfg.paths.cache / "llm_usage.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    # 周六 12:00 北京时间 = 空闲时段（2026-10-31）；1M 输入其中 0.8M 命中 + 1M 输出
    saturday = 1793332814
    # 周五 10:00 北京时间 = 高峰（2026-10-30）
    friday_peak = 1793325600
    path.write_text(
        _json.dumps({"ts": saturday, "model": "m", "purpose": "video",
                     "prompt_tokens": 1_000_000, "cache_hit_tokens": 800_000,
                     "completion_tokens": 1_000_000}) + "\n" +
        _json.dumps({"ts": friday_peak, "model": "m", "purpose": "map",
                     "prompt_tokens": 1_000_000, "cache_hit_tokens": 0,
                     "completion_tokens": 0}) + "\n",
        encoding="utf-8")
    s = cl.usage_summary(cfg)
    # 空闲：0.8*0.02 + 0.2*1 + 1*4 = 4.216；高峰：1*2 = 2.0
    by_purpose = {r["purpose"]: r["cost_yuan"] for r in s["rows"]}
    assert by_purpose["video"] == 4.216
    assert by_purpose["map"] == 2.0
    assert s["total_cache_hit"] == 800_000
    assert s["total_cost_yuan"] == 6.216


def test_usage_flat_price_override(cfg):
    """config 覆盖 price_in/price_out → 平价不分档（旧行为兼容）。"""
    from dataclasses import replace

    from vidnote.nlp import client as cl

    cfg2 = replace(cfg, llm_price_in=2.0, llm_price_out=8.0)
    path = cfg.paths.cache / "llm_usage.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "ts": 1793332814, "model": "m", "purpose": "video",
        "prompt_tokens": 100, "cache_hit_tokens": 90,
        "completion_tokens": 50}), encoding="utf-8")
    s = cl.usage_summary(cfg2)
    # 平价：命中同价 100/1e6*2 + 50/1e6*8 = 0.0006
    assert s["total_cost_yuan"] == 0.0006


def test_usage_free_model_zero_cost(cfg):
    """免费档模型（_FREE_MODELS）成本记 ¥0，不按 DeepSeek 牌价折算（避免虚报）。"""
    import json as _json

    from vidnote.nlp import client as cl

    path = cfg.paths.cache / "llm_usage.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    friday_peak = 1793325600   # 周五 10:00 = 高峰
    path.write_text(
        _json.dumps({"ts": friday_peak, "model": "Qwen/Qwen2.5-7B-Instruct",
                     "purpose": "map", "prompt_tokens": 1_000_000,
                     "cache_hit_tokens": 0, "completion_tokens": 1_000_000}) + "\n" +
        _json.dumps({"ts": friday_peak, "model": "deepseek-flash",
                     "purpose": "map", "prompt_tokens": 1_000_000,
                     "cache_hit_tokens": 0, "completion_tokens": 0}) + "\n",
        encoding="utf-8")
    s = cl.usage_summary(cfg)
    by_model = {r["model"]: r["cost_yuan"] for r in s["rows"]}
    assert by_model["Qwen/Qwen2.5-7B-Instruct"] == 0.0   # 免费：tokens 照记，成本 0
    assert by_model["deepseek-flash"] == 2.0            # 高峰全未命中 1M 输入 = 2.0


def test_usage_missing_usage_no_crash(cfg):
    """兼容端不回 usage 字段 → 跳过记账不崩。"""
    c = _client_with([FakeResp('{"ok": 1}')])   # FakeResp 无 usage 属性
    data, mode = c.chat_structured([{"role": "user", "content": "x"}], None)
    assert data == {"ok": 1}
    assert not (cfg.paths.cache / "llm_usage.jsonl").exists()


def test_retry_errors_resets(tmp_path):
    from vidnote.models import Step

    repo = Repo(connect(tmp_path / "t.db"))
    repo.upsert_videos([VideoMeta.from_raw(
        {"aweme_id": "a1", "desc": "x"}, sec_uid="sec-test")])
    repo.update_task("a1", Step.ASR, "error", "boom")
    repo.update_task("a1", Step.CAPTION, "done")
    assert repo.retry_errors("sec-test", step="asr") == 1    # 只重置 asr
    assert repo.pending(["a1"], Step.ASR) == {"a1"}          # 回到 pending
    assert repo.pending(["a1"], Step.CAPTION) == set()       # done 不动


def test_summary_provenance_fingerprint_tracks_prompt_input_and_model(cfg):
    import vidnote.nlp.summarize as sz

    meta = {"aweme_id": "a1", "description": "标题", "hashtags": ["AI"]}
    transcript = {"full_text": "第一版口播"}
    p1, i1 = sz._summary_provenance(meta, transcript, [], cfg)
    p2, i2 = sz._summary_provenance(meta, transcript, [], cfg)
    assert (p1, i1) == (p2, i2)

    changed, changed_input = sz._summary_provenance(
        meta, {"full_text": "第二版口播"}, [], cfg)
    assert changed == p1 and changed_input != i1

    from dataclasses import replace
    changed_model_cfg = replace(cfg, llm_model="another-model")
    same_prompt, changed_model_input = sz._summary_provenance(
        meta, transcript, [], changed_model_cfg)
    assert same_prompt == p1 and changed_model_input != i1
