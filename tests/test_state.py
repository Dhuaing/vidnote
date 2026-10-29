"""tests/test_state.py —— T3.2/T4.3：extract_one 幂等 + 双通道 + 自愈（实现文档 B.18）。

monkeypatch get_detail / fetch_caption_json → 零网络。
"""

import json
from pathlib import Path

import pytest

import dva.pipeline.state as state
from dva.config import load_config
from dva.db.repo import Repo
from dva.db.schema import connect
from dva.models import VideoMeta

FIX = Path(__file__).parent / "fixtures"
AID = "7430010000000000002"  # aweme_detail.json 里的主角（含 zh 字幕）


@pytest.fixture
def repo(tmp_path):
    r = Repo(connect(tmp_path / "t.db"))
    r.upsert_videos([VideoMeta.from_raw({"aweme_id": AID, "desc": "x"})])
    return r


@pytest.fixture
def cfg(tmp_path):
    return load_config(root=tmp_path)


def test_extract_one_idempotent(repo, cfg, tmp_path, monkeypatch):
    detail = json.loads((FIX / "aweme_detail.json").read_text("utf-8"))["aweme_detail"]
    caption = json.loads((FIX / "caption.json").read_text("utf-8"))
    calls = {"detail": 0, "fetch": 0}

    def fake_detail(ctx, aid, *a, **k):
        calls["detail"] += 1
        return detail

    def fake_fetch(ctx, url):
        calls["fetch"] += 1
        return caption

    monkeypatch.setattr(state, "get_detail", fake_detail)
    monkeypatch.setattr("dva.extract.captions.fetch_caption_json", fake_fetch)

    r1 = state.extract_one(AID, cfg, ("captions",), repo, ctx=None)
    assert r1 == "done"
    t = repo.get_transcript(AID)
    assert t["source"] == "caption"
    assert "三步搞定葱油拌面" in t["full_text"]
    assert Path(t["srt_path"]).exists()             # SRT 落盘（cache/srt）

    r2 = state.extract_one(AID, cfg, ("captions",), repo, ctx=None)  # 幂等：不触网不重写
    assert r2 == "done"
    assert calls == {"detail": 1, "fetch": 1}
    assert repo.pending([AID], "caption") == set()


def test_extract_one_no_caption_is_empty(repo, cfg, monkeypatch):
    empty_detail = json.loads((FIX / "cla_info_empty.json").read_text("utf-8"))["aweme_detail"]
    monkeypatch.setattr(state, "get_detail", lambda ctx, aid, *a, **k: empty_detail)

    aid2 = "7430010000000000001"
    repo.upsert_videos([VideoMeta.from_raw({"aweme_id": aid2})])
    r = state.extract_one(aid2, cfg, ("captions",), repo, ctx=None)
    assert r == "empty"                              # 无字幕 → empty 终态（T4 ASR 兜底）
    assert repo.get_transcript(aid2) is None


def test_extract_one_no_detail_is_error(repo, cfg, monkeypatch):
    from dva.browser.aweme_detail import SelfHealExhausted

    aid3 = "7770000000000000001"
    repo.upsert_videos([VideoMeta.from_raw({"aweme_id": aid3})])  # pending 以 videos 表为基准

    def exhausted(ctx, aid, *a, **k):
        raise SelfHealExhausted("detail 两次未拦截到（manual 兜底）")

    monkeypatch.setattr(state, "get_detail", exhausted)
    r = state.extract_one(aid3, cfg, ("captions",), repo, ctx=None)
    assert r == "error"                              # 自愈链耗尽 → error（不吞）


def test_extract_one_asr_fills_after_caption_empty(repo, cfg, monkeypatch):
    """caption empty → asr 段兜底产出（双通道衔接）。"""
    from dva.models import Segment, Transcript

    aid4 = "7770000000000000002"
    repo.upsert_videos([VideoMeta.from_raw(
        {"aweme_id": aid4, "desc": "口播测试", "duration": 98})])
    empty_detail = json.loads((FIX / "cla_info_empty.json").read_text("utf-8"))["aweme_detail"]
    monkeypatch.setattr(state, "get_detail", lambda ctx, aid, *a, **k: empty_detail)
    fake_t = Transcript(aweme_id=aid4, source="asr", full_text="转写结果",
                        segments=[Segment(start=0, end=1, text="转写结果")])
    monkeypatch.setattr(state, "read_stream", lambda *a, **k: None)
    monkeypatch.setattr(state, "asr_transcribe", lambda wav, hint, cfg: fake_t)

    row = {"duration": 98, "desc": "口播测试"}
    r1 = state.extract_one(aid4, cfg, ("captions", "asr"), repo, ctx=None, video_row=row)
    assert r1 == "done"
    got = repo.get_transcript(aid4)
    assert got["source"] == "asr" and got["full_text"] == "转写结果"

    r2 = state.extract_one(aid4, cfg, ("captions", "asr"), repo, ctx=None, video_row=row)
    assert r2 == "done"                              # 幂等：ASR 段已完成


def test_extract_one_asr_skips_when_caption_hit(repo, cfg, monkeypatch):
    """字幕命中的视频，ASR 段直接 done（不触网不转写）。"""
    detail = json.loads((FIX / "aweme_detail.json").read_text("utf-8"))["aweme_detail"]
    caption = json.loads((FIX / "caption.json").read_text("utf-8"))
    monkeypatch.setattr(state, "get_detail", lambda ctx, x, *a, **k: detail)
    monkeypatch.setattr("dva.extract.captions.fetch_caption_json", lambda ctx, url: caption)

    def _boom(*a, **k):  # ASR 被调用即失败
        raise AssertionError("ASR 不应被调用")

    monkeypatch.setattr(state, "asr_transcribe", _boom)

    r = state.extract_one(AID, cfg, ("captions", "asr"), repo, ctx=None,
                          video_row={"duration": 62, "desc": "x"})
    assert r == "done"
    assert repo.get_transcript(AID)["source"] == "caption"
