"""tests/test_parse_post.py —— T2.1：解析纯函数 × fixtures 回放（零网络）。

验收：pytest 全过（含"坏单条跳过"用例）；全程不触网。
字段迁移时的修复顺序：先修 fixture，再看纯函数（技术方案 1 章约定）。
"""

import json
from pathlib import Path

import pytest

from vidnote.models import parse_detail, parse_post_page

FIX = Path(__file__).parent / "fixtures"


def _load(name: str) -> dict:
    return json.loads((FIX / name).read_text("utf-8"))


@pytest.fixture(scope="module")
def post_pages() -> dict:
    return _load("aweme_post_page.json")


def test_page1_parses_and_has_more(post_pages):
    metas, has_more = parse_post_page(post_pages["page1"])
    assert has_more is True
    assert [m.aweme_id for m in metas] == ["7430010000000000001", "7430010000000000002"]
    top = metas[0]
    assert top.raw.get("is_top") == 1              # 置顶标记保留在 raw（T2.3 status 依赖；实测字段 is_top）
    assert top.duration == 47                       # ms → s 归一
    assert top.hashtags == ["美食教程", "拌面"]
    assert top.stats["digg_count"] == 42000


def test_page2_gallery_and_bad_items_skipped(post_pages):
    metas, has_more = parse_post_page(post_pages["page2"])
    assert has_more is False
    # 3 进 1 出：图集保留，两条坏单条（缺 id / 空对象）跳过而非整页失败
    assert [m.aweme_id for m in metas] == ["7430010000000000003"]
    assert metas[0].is_gallery
    assert metas[0].stats["play_count"] == 300000


def test_detail_parses_and_keeps_lowbr_caption():
    entry = _load("aweme_detail.json")
    meta = parse_detail(entry)
    assert meta is not None
    assert meta.aweme_id == "7430010000000000002"
    assert meta.duration == 62
    video = entry["aweme_detail"]["video"]
    lowbr = video["play_addr_lowbr"]["url_list"][0]
    assert "ratio=540p" in lowbr                    # fixture 自证：低码率地址存在
    assert meta.raw["video"]["play_addr_lowbr"]["url_list"][0] == lowbr
    caps = video["cla_info"]["caption_infos"]
    assert [c["lang"] for c in caps] == ["en", "zh"]  # zh 条目在（T3.1 pick 优先级测试用）


def test_detail_tolerates_missing_caption():
    entry = _load("cla_info_empty.json")
    meta = parse_detail(entry)
    assert meta is not None
    assert meta.aweme_id == "7430010000000000001"
    assert not entry["aweme_detail"]["video"]["cla_info"].get("caption_infos")


def test_detail_accepts_bare_aweme_dict():
    # parse_detail 也接受裸 aweme dict（fresh_detail 重取后可直接丢进来）
    meta = parse_detail({"aweme_id": "999", "desc": "裸 dict", "video": {"duration": 1500}})
    assert meta is not None and meta.aweme_id == "999" and meta.duration == 1


def test_caption_fixture_shape():
    """caption.json 结构自检：events → Segment 公式与实现文档 B.10 一致（T3.1 前防结构漂移）。"""
    j = _load("caption.json")
    segs = [
        (e["tStartMs"] / 1000, (e["tStartMs"] + e["dDurationMs"]) / 1000,
         "".join(s["utf8"] for s in e.get("segs", [])))
        for e in j["events"]
    ]
    assert segs[0][2] == "今天教大家三步搞定葱油拌面"
    assert all(e >= s for s, e, _ in segs)
    assert segs[-1][1] == 9.5
