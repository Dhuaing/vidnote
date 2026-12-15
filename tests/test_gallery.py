"""tests/test_gallery.py —— T5.3 图集通道：gallery_images 纯函数 + download/OCR + state 分流。

mock ctx.request / ocr 引擎 → 零网络零模型。
"""

import json
from pathlib import Path

import pytest

from vidnote.config import load_config
from vidnote.db.repo import Repo
from vidnote.db.schema import connect
from vidnote.extract.gallery import download_gallery, gallery_images
from vidnote.models import Step, VideoMeta

DETAIL = {
    "images": [
        {"url_list": ["https://p.douyinpic.com/a.jpg", "https://cdn/x/a.webp"]},
        {"url_list": []},                       # 无可用 URL → 跳过
        {"url_list": ["https://p.douyinpic.com/c.jpg"]},
    ],
}


# ---- gallery_images（纯函数）--------------------------------------------

def test_gallery_images_takes_first_url():
    assert gallery_images(DETAIL) == ["https://p.douyinpic.com/a.jpg",
                                      "https://p.douyinpic.com/c.jpg"]


def test_gallery_images_empty():
    assert gallery_images({}) == []
    assert gallery_images({"images": [{}]}) == []
    assert gallery_images(None) == []


# ---- download_gallery（mock ctx.request）---------------------------------

class FakeResp:
    def __init__(self, status=200, body=b""):
        self.status = status
        self._body = body

    def body(self):
        return self._body


class FakeRequest:
    """按 URL 尾字符返回：好图/坏图/网络炸。"""

    def __init__(self, script):
        self.script = script  # url尾 → bytes 或 Exception
        self.calls = []

    def get(self, url, headers=None):
        self.calls.append(url)
        for tail, val in self.script.items():
            if url.endswith(tail):
                if isinstance(val, Exception):
                    raise val
                return FakeResp(body=val)
        return FakeResp(status=404)


def _ctx(req):
    return type("Ctx", (), {"request": req})()


def test_download_gallery_happy_and_skip(tmp_path):
    req = FakeRequest({"a.jpg": b"x" * 2000, "c.jpg": b"y" * 2000})
    paths = download_gallery(_ctx(req), DETAIL, tmp_path, "aid1")
    assert [p.name for p in paths] == ["g_000.jpg", "g_001.jpg"]  # 空URL图跳过（序号取可用URL序）
    assert paths[0].read_bytes() == b"x" * 2000
    assert req.calls[0].startswith("https://p.douyinpic.com/a.jpg")


def test_download_gallery_all_fail_returns_empty(tmp_path):
    req = FakeRequest({"a.jpg": RuntimeError("net"), "c.jpg": b""})  # 炸 + 太小判坏
    assert download_gallery(_ctx(req), DETAIL, tmp_path, "aid2") == []


# ---- run_gallery_ocr（mock 引擎）------------------------------------------

def test_run_gallery_ocr_filters_low_conf(tmp_path, monkeypatch):
    import vidnote.extract.ocr_frames as of
    import vidnote.extract.gallery as g

    monkeypatch.setattr(of, "_recognize",
                        lambda p, cfg: [("高清文字", 0.98), ("糊的", 0.3)])
    p1 = tmp_path / "g_000.jpg"
    p1.write_bytes(b"x" * 10)
    frames = g.run_gallery_ocr([p1], load_config(root=tmp_path))
    assert len(frames) == 1
    assert frames[0].text == "高清文字" and frames[0].conf == 0.98 and frames[0].t == 0.0


# ---- state 分流（asr 跳过 / ocr 走图集通道）--------------------------------

@pytest.fixture
def repo(tmp_path):
    r = Repo(connect(tmp_path / "t.db"))
    r.upsert_videos([VideoMeta.from_raw({"aweme_id": "g1", "desc": "图集帖",
                                         "aweme_type": 68}, sec_uid="sec-b")])
    return r


def _cfg(tmp_path):
    return load_config(root=tmp_path)


def test_state_asr_skips_gallery(repo, tmp_path):
    from vidnote.pipeline.state import extract_one

    class Ctx:
        request = None  # 图集分流不应触任何请求

    r = extract_one("g1", _cfg(tmp_path), ("asr",), repo, Ctx(),
                    video_row={"aweme_type": 68, "duration": 0, "desc": "图集帖"})
    assert r == "done"
    row = repo.conn.execute(
        "SELECT status, error FROM task_state WHERE aweme_id='g1' AND step='asr'"
    ).fetchone()
    assert row["status"] == "done" and "无音轨" in row["error"]


def test_state_ocr_gallery_pipeline(repo, tmp_path, monkeypatch):
    """ocr 段图集分流：get_detail → download → ocr → set_ocr 全链（mock）。"""
    import vidnote.extract.ocr_frames as of
    import vidnote.pipeline.state as state

    monkeypatch.setenv("VIDNOTE_LLM_KEY", "test-key")  # 无关，只是防 require 报错
    monkeypatch.setattr(state, "get_detail", lambda ctx, aid, cfg, r, force=False: DETAIL)
    monkeypatch.setattr(of, "_recognize", lambda p, cfg: [("图中文字", 0.95)])

    class Req:
        def get(self, url, headers=None):
            return FakeResp(body=b"img" * 500)

    r = state.extract_one("g1", _cfg(tmp_path), ("ocr",), repo, _ctx(Req()),
                          video_row={"aweme_type": 68, "duration": 0, "desc": "图集帖"})
    assert r == "done"
    ocrs = repo.get_ocr("g1")
    assert len(ocrs) == 2 and all(o.text == "图中文字" for o in ocrs)  # 两张图各一条
    assert [o.t for o in ocrs] == [0.0, 1.0]                           # t=图片序号
    row = repo.conn.execute(
        "SELECT status FROM task_state WHERE aweme_id='g1' AND step='ocr'"
    ).fetchone()
    assert row["status"] == "done"
