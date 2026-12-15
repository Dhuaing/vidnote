"""tests/test_media.py —— T4.1：读流层纯函数（零网络，不真跑 ffmpeg）。"""

import pytest

from vidnote.extract.downloader import resolve_stream_urls
from vidnote.extract.media import Artifacts, parse_pts, timeout_for


def _detail():
    import json
    from pathlib import Path

    return json.loads(
        (Path(__file__).parent / "fixtures" / "aweme_detail.json").read_text("utf-8")
    )["aweme_detail"]


def test_resolve_lowbr_first():
    lowbr, fallback = resolve_stream_urls(_detail())
    assert lowbr and "ratio=540p" in lowbr          # 低码率优先（P4 预测）
    assert fallback and "ratio=1080p" in fallback


def test_resolve_without_lowbr():
    d = {"video": {"play_addr": {"url_list": ["https://x/1080p"]}}}
    lowbr, fallback = resolve_stream_urls(d)
    assert lowbr is None and fallback == "https://x/1080p"


def test_resolve_empty():
    assert resolve_stream_urls({}) == (None, None)
    assert resolve_stream_urls({"video": {}}) == (None, None)


def test_timeout_formula():
    assert timeout_for(0) == 60
    assert timeout_for(98) == 844                   # 98*8+60
    assert timeout_for(600) == 4860


def test_parse_pts():
    err = (
        "[Parsed_showinfo_1 @ xxx] n:   0 pts:100 pts_time:1.25\n"
        "[Parsed_showinfo_1 @ xxx] n:   1 pts:200 pts_time:3.75\n"
        "frame= 12 fps=0.0 q=-0.0\n"
    )
    assert parse_pts(err) == [1.25, 3.75]
    assert parse_pts("no showinfo here") == []


def test_artifacts_validate_rejects_missing():
    art = Artifacts(wav=None, frames=[])
    from vidnote.extract.media import MediaError, _validate

    with pytest.raises(MediaError):
        _validate(art)  # 零产物


def test_reset_frames_dir_clears_stale_frames(tmp_path):
    """回归：抽帧前清残留——上次部分失败的旧帧不能混入本次 glob 计数。"""
    from vidnote.extract.media import _reset_frames_dir

    frames_dir = tmp_path / "a1_frames"
    frames_dir.mkdir()
    stale = frames_dir / "f_0006.jpg"
    stale.write_bytes(b"old")
    keep = frames_dir / "other.txt"  # 非 f_*.jpg 不动
    keep.write_text("x", encoding="utf-8")

    _reset_frames_dir(frames_dir)    # 已存在的目录：只清帧

    assert not stale.exists()
    assert keep.exists()
    assert frames_dir.exists()       # 目录保留

    _reset_frames_dir(frames_dir)    # 再次调用（目录已在）等价 mkdir(exist_ok=True)
