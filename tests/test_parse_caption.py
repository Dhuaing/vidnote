"""tests/test_parse_caption.py —— T3.1：字幕线纯解析 × fixtures 回放（零网络）。"""

import json
from pathlib import Path

from vidnote.extract.captions import (
    merge_full,
    parse_caption_json,
    pick_caption,
    write_srt,
)
from vidnote.models import Segment

FIX = Path(__file__).parent / "fixtures"


def _load(name: str) -> dict:
    return json.loads((FIX / name).read_text("utf-8"))


def test_pick_prefers_zh():
    detail = _load("aweme_detail.json")["aweme_detail"]
    pick = pick_caption(detail)
    assert pick is not None
    assert pick["lang"] == "zh"                      # en 在前也要选 zh（B.10 优先级）
    assert pick["Url"].endswith("lang=zh")


def test_pick_empty_cla_info_returns_none():
    detail = _load("cla_info_empty.json")["aweme_detail"]
    assert pick_caption(detail) is None
    assert pick_caption({}) is None                  # 裸空 dict 不炸


def test_parse_caption_json_events():
    segs = parse_caption_json(_load("caption.json"))
    assert len(segs) == 4
    assert segs[0].text == "今天教大家三步搞定葱油拌面"
    assert segs[0].start == 0.0 and segs[0].end == 1.8
    assert segs[-1].end == 9.5
    assert all(s.end >= s.start for s in segs)


def test_parse_caption_json_empty():
    assert parse_caption_json({}) == []
    assert parse_caption_json({"events": [{"tStartMs": 0, "dDurationMs": 100}]}) == []  # 空 segs 跳过


def test_merge_full_folds_stutters():
    segs = [Segment(start=0, end=1, text="这个就是就是就是就是非常好")]
    full, warned = merge_full(segs)
    assert full == "这个就是就是非常好"                # 4 连"就是" → 2 连（折叠一次）
    assert warned is True

    segs2 = [Segment(start=0, end=1, text="三步搞定葱油拌面")]
    full2, warned2 = merge_full(segs2)
    assert full2 == "三步搞定葱油拌面"                # 正常文本不动
    assert warned2 is False


def test_write_srt_format(tmp_path):
    segs = [
        Segment(start=0.0, end=1.8, text="今天教大家三步搞定葱油拌面"),
        Segment(start=1.8, end=4.0, text="第一步，烧一锅水"),
    ]
    p = write_srt(tmp_path / "sub" / "a.srt", segs)
    content = p.read_text("utf-8")
    assert content.splitlines()[0] == "1"
    assert "00:00:00,000 --> 00:00:01,800" in content
    assert "00:00:01,800 --> 00:00:04,000" in content
    assert "第一步，烧一锅水" in content
