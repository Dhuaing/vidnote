"""tests/test_state.py —— T3.2/T4.3：extract_one 幂等 + 双通道 + 自愈（实现文档 B.18）。

monkeypatch get_detail / fetch_caption_json → 零网络。
"""

import json
from pathlib import Path

import pytest

import vidnote.pipeline.state as state
from vidnote.config import load_config
from vidnote.db.repo import Repo
from vidnote.db.schema import connect
from vidnote.models import VideoMeta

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
    monkeypatch.setattr("vidnote.extract.captions.fetch_caption_json", fake_fetch)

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
    from vidnote.browser.aweme_detail import SelfHealExhausted

    aid3 = "7770000000000000001"
    repo.upsert_videos([VideoMeta.from_raw({"aweme_id": aid3})])  # pending 以 videos 表为基准

    def exhausted(ctx, aid, *a, **k):
        raise SelfHealExhausted("detail 两次未拦截到（manual 兜底）")

    monkeypatch.setattr(state, "get_detail", exhausted)
    r = state.extract_one(aid3, cfg, ("captions",), repo, ctx=None)
    assert r == "error"                              # 自愈链耗尽 → error（不吞）


def test_extract_one_asr_fills_after_caption_empty(repo, cfg, monkeypatch):
    """caption empty → asr 段兜底产出（双通道衔接）。"""
    from vidnote.models import Segment, Transcript

    aid4 = "7770000000000000002"
    repo.upsert_videos([VideoMeta.from_raw(
        {"aweme_id": aid4, "desc": "口播测试", "duration": 98})])
    empty_detail = json.loads((FIX / "cla_info_empty.json").read_text("utf-8"))["aweme_detail"]
    monkeypatch.setattr(state, "get_detail", lambda ctx, aid, *a, **k: empty_detail)
    fake_t = Transcript(aweme_id=aid4, source="asr", full_text="转写结果",
                        segments=[Segment(start=0, end=1, text="转写结果")])
    from vidnote.extract.media import Artifacts

    monkeypatch.setattr(state, "_read_with_selfheal",
                        lambda *a, **k: Artifacts())            # wav 路径由 asr_transcribe mock 消化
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
    monkeypatch.setattr("vidnote.extract.captions.fetch_caption_json", lambda ctx, url: caption)

    def _boom(*a, **k):  # ASR 被调用即失败
        raise AssertionError("ASR 不应被调用")

    monkeypatch.setattr(state, "asr_transcribe", _boom)

    r = state.extract_one(AID, cfg, ("captions", "asr"), repo, ctx=None,
                          video_row={"duration": 62, "desc": "x"})
    assert r == "done"
    assert repo.get_transcript(AID)["source"] == "caption"


def test_extract_one_ocr_persists_frames(repo, cfg, tmp_path, monkeypatch):
    """ocr 段：读帧 → ocr_run → set_ocr 落库（mock 读流与识别，零网络零模型）。"""
    from vidnote.extract.media import Artifacts
    from vidnote.models import OcrFrame, Segment, Transcript

    aid5 = "7770000000000000003"
    repo.upsert_videos([VideoMeta.from_raw({"aweme_id": aid5, "duration": 98})])
    repo.set_transcript(Transcript(aweme_id=aid5, source="asr", full_text="口播正文",
                                   segments=[Segment(start=0, end=1, text="口播正文")]))

    frames = [(0.0, tmp_path / "f1.jpg"), (2.0, tmp_path / "f2.jpg")]
    monkeypatch.setattr(state, "_read_with_selfheal",
                        lambda *a, **k: Artifacts(frames=frames))

    def fake_run(got_frames, full_text, segs, cfg):
        assert got_frames == frames and full_text == "口播正文"
        assert len(segs) == 1
        return [OcrFrame(t=0.0, text="画面代码", conf=0.9)]

    monkeypatch.setattr(state, "ocr_run", fake_run)

    r = state.extract_one(aid5, cfg, ("ocr",), repo, ctx=None,
                          video_row={"duration": 98})
    assert r == "done"
    row = repo.conn.execute(
        "SELECT frames FROM ocr_frames WHERE aweme_id=?", (aid5,)).fetchone()
    assert "画面代码" in row["frames"]

def test_extract_one_unexpected_error_carries_step(repo, cfg, monkeypatch):
    """回归：ASR 阶段未预期异常 → ExtractStepError 带 step=ASR。

    历史 bug：run_extract 的 catch-all 一律记 Step.CAPTION——ASR/OCR 崩溃会
    把 caption 状态污染成 error（陈旧 error 记录的成因）。
    """
    from vidnote.extract.media import Artifacts

    aid9 = "7770000000000000009"
    repo.upsert_videos([VideoMeta.from_raw(
        {"aweme_id": aid9, "desc": "x", "duration": 60})])

    monkeypatch.setattr(state, "_read_with_selfheal", lambda *a, **k: Artifacts())

    def boom(wav, hint, cfg):
        raise ValueError("转写引擎崩了")

    monkeypatch.setattr(state, "asr_transcribe", boom)

    with pytest.raises(state.ExtractStepError) as ei:
        state.extract_one(aid9, cfg, ("asr",), repo, ctx=None,
                          video_row={"duration": 60, "desc": "x"})
    assert ei.value.step == state.Step.ASR
    assert isinstance(ei.value.exc, ValueError)
    # caption 状态未被污染
    row = repo.conn.execute(
        "SELECT status FROM task_state WHERE aweme_id=? AND step='caption'",
        (aid9,)).fetchone()
    assert row is None


def test_run_extract_catchall_records_failing_step(repo, cfg, monkeypatch):
    """run_extract catch-all：ASR 阶段崩溃 error 记在 asr step（不再错记 caption）。"""
    from vidnote.models import Step

    repo.upsert_videos([VideoMeta.from_raw(
        {"aweme_id": AID, "desc": "x", "duration": 60}, sec_uid="sec-test")])

    monkeypatch.setattr("vidnote.db.repo.open_repo", lambda p: (None, repo))
    monkeypatch.setattr("vidnote.browser.session.open_session", lambda cfg: None)
    monkeypatch.setattr("vidnote.browser.session.close_session", lambda ctx: None)
    monkeypatch.setattr("vidnote.pipeline.lock.SingleInstanceLock",
                        lambda p: type("L", (), {"acquire": lambda self: True,
                                                 "release": lambda self: None})())

    def boom(*a, **k):
        raise state.ExtractStepError(Step.ASR, ValueError("ASR 崩了"))

    monkeypatch.setattr(state, "extract_one", boom)

    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    stats = state.run_extract(cfg, "sec-test", steps=("asr",), console=silent)
    assert stats == {"done": 0, "empty": 0, "error": 1, "skipped": 0}
    row = repo.conn.execute(
        "SELECT step, status, error FROM task_state WHERE aweme_id=?", (AID,)).fetchone()
    assert row["step"] == "asr" and row["status"] == "error"
    assert "ASR 崩了" in row["error"]


def test_run_extract_releases_lock_when_session_initialization_fails(repo, cfg, monkeypatch):
    """浏览器初始化失败也必须释放已取得的单实例锁。"""
    repo.upsert_videos([VideoMeta.from_raw(
        {"aweme_id": AID, "desc": "x", "duration": 60}, sec_uid="sec-test")])
    monkeypatch.setattr("vidnote.db.repo.open_repo", lambda p: (None, repo))

    def fail_open(_cfg):
        raise RuntimeError("browser startup failed")

    monkeypatch.setattr("vidnote.browser.session.open_session", fail_open)
    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    with pytest.raises(RuntimeError, match="browser startup failed"):
        state.run_extract(cfg, "sec-test", steps=("asr",), console=silent)
    assert not __import__("vidnote.pipeline.lock", fromlist=["SingleInstanceLock"]).SingleInstanceLock(cfg.paths.root / ".vidnote.lock").held()


def test_run_extract_releases_lock_when_session_close_fails(repo, cfg, monkeypatch):
    """浏览器关闭异常也不能阻止 finally 释放锁。"""
    repo.upsert_videos([VideoMeta.from_raw(
        {"aweme_id": AID, "desc": "x", "duration": 60}, sec_uid="sec-test")])
    monkeypatch.setattr("vidnote.db.repo.open_repo", lambda p: (None, repo))
    monkeypatch.setattr("vidnote.browser.session.open_session", lambda _cfg: object())

    def fail_close(_ctx):
        raise RuntimeError("browser close failed")

    monkeypatch.setattr("vidnote.browser.session.close_session", fail_close)
    monkeypatch.setattr(state, "extract_one", lambda *a, **k: "done")
    monkeypatch.setattr(state.time, "sleep", lambda _s: None)
    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    with pytest.raises(RuntimeError, match="browser close failed"):
        state.run_extract(cfg, "sec-test", steps=("asr",), console=silent)
    assert not __import__("vidnote.pipeline.lock", fromlist=["SingleInstanceLock"]).SingleInstanceLock(cfg.paths.root / ".vidnote.lock").held()
