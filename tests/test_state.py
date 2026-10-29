"""tests/test_state.py —— T3.2：extract_one 幂等（实现文档 B.18）。

monkeypatch fresh_detail / fetch_caption_json → 零网络。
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

    def fake_detail(ctx, aid, timeout=20):
        calls["detail"] += 1
        return detail

    def fake_fetch(ctx, url):
        calls["fetch"] += 1
        return caption

    monkeypatch.setattr(state, "fresh_detail", fake_detail)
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
    monkeypatch.setattr(state, "fresh_detail", lambda ctx, aid, timeout=20: empty_detail)

    aid2 = "7430010000000000001"
    repo.upsert_videos([VideoMeta.from_raw({"aweme_id": aid2})])
    r = state.extract_one(aid2, cfg, ("captions",), repo, ctx=None)
    assert r == "empty"                              # 无字幕 → empty 终态（T4 ASR 兜底）
    assert repo.get_transcript(aid2) is None


def test_extract_one_no_detail_is_error(repo, cfg, monkeypatch):
    aid3 = "7770000000000000001"
    repo.upsert_videos([VideoMeta.from_raw({"aweme_id": aid3})])  # pending 以 videos 表为基准
    monkeypatch.setattr(state, "fresh_detail", lambda ctx, aid, timeout=20: None)
    r = state.extract_one(aid3, cfg, ("captions",), repo, ctx=None)
    assert r == "error"                              # detail 拦截不到 → error（不吞）
