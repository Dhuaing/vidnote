"""tests/test_models.py —— T1.1：模型解析收口的单元测试（零网络）。"""

from vidnote.models import VideoMeta, parse_post_page


def _aweme(aweme_id="7412", desc="葱油拌面 #美食教程 #拌面", duration_ms=47000):
    return {
        "aweme_id": aweme_id,
        "desc": desc,
        "aweme_type": 0,
        "create_time": 1761638400,
        "video": {"duration": duration_ms},
        "statistics": {"digg_count": 12400, "comment_count": 321,
                       "share_count": 88, "collect_count": 5000, "play_count": 998000},
        "author": {"sec_uid": "MS4wLjABAAAAtest"},
    }


def test_from_raw_basic():
    m = VideoMeta.from_raw(_aweme())
    assert m.aweme_id == "7412"
    # ms 归一为秒
    assert m.duration == 47
    assert m.hashtags == ["美食教程", "拌面"]
    assert m.stats["digg_count"] == 12400


def test_gallery_detection():
    aw = _aweme()
    aw["aweme_type"] = 68
    assert VideoMeta.from_raw(aw).is_gallery
    aw2 = _aweme()
    aw2["images"] = [{"url_list": ["x.jpg"]}]
    assert VideoMeta.from_raw(aw2).is_gallery


def test_parse_post_page_and_tolerance():
    entry = {
        "aweme_list": [_aweme("a1"), _aweme("a2")],
        "has_more": 1,
    }
    metas, has_more = parse_post_page(entry)
    assert has_more is True
    assert {m.aweme_id for m in metas} == {"a1", "a2"}

    # 坏单条：缺 aweme_id → 跳过而非失败
    entry_bad = {"aweme_list": [{"desc": "no id"}, _aweme("a3")], "has_more": 0}
    metas2, more2 = parse_post_page(entry_bad)
    assert more2 is False
    assert [m.aweme_id for m in metas2] == ["a3"]

    # 字段缺失不炸（duration/desc/statistics 全空）
    m3 = VideoMeta.from_raw({"aweme_id": "x"})
    assert m3.duration == 0 and m3.stats["digg_count"] == 0
