"""tests/test_probe.py —— 依赖活体体检：契约纯函数（真 fixture）+ 编排（全 mock）。"""

import json
from pathlib import Path

import pytest

from vidnote.config import load_config
from vidnote.db.repo import Repo
from vidnote.db.schema import connect
from vidnote.models import VideoMeta

FIX = Path(__file__).parent / "fixtures"


@pytest.fixture
def cfg(tmp_path):
    return load_config(root=tmp_path)


def test_contract_ok_with_real_fixture():
    """回归：真实脱敏 fixture 的契约仍成立（字段没漂移）。"""
    from vidnote.probe import _OK, _probe_contract

    detail = json.loads((FIX / "aweme_detail.json").read_text("utf-8"))["aweme_detail"]
    status, msg = _probe_contract(detail)
    assert status == _OK
    assert "播放地址齐整" in msg


def test_contract_detects_drift():
    """字段漂移三类：解析抛错 / 缺 aweme_id / 缺播放地址——全部 fail 不静默。"""
    from vidnote.probe import _FAIL, _probe_contract

    status, msg = _probe_contract({"aweme_detail": {"something": "else"}})
    assert status == _FAIL

    status, msg = _probe_contract({"aweme_detail": {"aweme_id": ""}})
    assert status == _FAIL and "aweme_id" in msg

    detail = json.loads((FIX / "aweme_detail.json").read_text("utf-8"))["aweme_detail"]
    broken = json.loads(json.dumps(detail))
    for key in ("play_addr", "play_addr_lowbr"):   # 结构漂移：全部地址源清空
        broken["video"][key]["url_list"] = []
    status, msg = _probe_contract(broken)
    assert status == _FAIL and "播放地址" in msg


def test_run_probe_orchestration(cfg, tmp_path, monkeypatch):
    """编排：全层 ok → any_fail=False 落盘；单层 fail → any_fail=True。"""
    import vidnote.probe as pb

    cfg.paths.data.mkdir(parents=True, exist_ok=True)
    repo = Repo(connect(cfg.paths.db))
    repo.upsert_videos([VideoMeta.from_raw(
        {"aweme_id": "a1", "desc": "x", "duration": 60}, sec_uid="sec-test")])
    monkeypatch.setattr(pb, "_open_repo", lambda p: repo)
    monkeypatch.setattr("vidnote.browser.session.open_session", lambda c: object())
    monkeypatch.setattr("vidnote.browser.session.close_session", lambda c: None)
    for layer in ("_probe_net", "_probe_intercept", "_probe_asr",
                  "_probe_ocr", "_probe_llm"):
        monkeypatch.setattr(pb, layer, lambda *a, **k: (pb._OK, "mock"))
    # contract 层拿到真实 fixture
    detail = json.loads((FIX / "aweme_detail.json").read_text("utf-8"))["aweme_detail"]
    monkeypatch.setattr(pb, "_probe_contract", lambda d: (pb._OK, "mock"))
    monkeypatch.setattr("vidnote.browser.aweme_detail.fresh_detail", lambda ctx, aid: detail)

    out = pb.run_probe(cfg, console=None)
    assert out["any_fail"] is False
    assert set(out["layers"]) == {"net", "intercept", "contract",
                                  "asr", "ocr", "llm"}
    saved = json.loads((cfg.paths.data / "probe-latest.json").read_text("utf-8"))
    assert saved["layers"]["contract"]["status"] == "ok"

    # ASR 层挂 → any_fail=True（模拟 faster-whisper 断版本）
    monkeypatch.setattr(pb, "_probe_asr", lambda cfg: (_FAIL, "av 兼容炸了"))
    out2 = pb.run_probe(cfg, console=None)
    assert out2["any_fail"] is True
    assert out2["layers"]["asr"]["status"] == "fail"


def test_run_probe_browser_dead_downstream_skip(cfg, tmp_path, monkeypatch):
    """浏览器打不开 → net fail，intercept/contract 显式 skip（不许静默绿灯）。"""
    import vidnote.probe as pb

    cfg.paths.data.mkdir(parents=True, exist_ok=True)
    repo = Repo(connect(cfg.paths.db))
    repo.upsert_videos([VideoMeta.from_raw(
        {"aweme_id": "a1", "desc": "x", "duration": 60}, sec_uid="sec-test")])
    monkeypatch.setattr(pb, "_open_repo", lambda p: repo)

    def dead_session(cfg):
        raise RuntimeError("Chrome 启动失败")

    monkeypatch.setattr("vidnote.browser.session.open_session", dead_session)
    monkeypatch.setattr(pb, "_probe_asr", lambda cfg: (pb._OK, "mock"))
    monkeypatch.setattr(pb, "_probe_ocr", lambda cfg: (pb._OK, "mock"))
    monkeypatch.setattr(pb, "_probe_llm", lambda cfg: (pb._OK, "mock"))

    out = pb.run_probe(cfg, console=None)
    assert out["layers"]["net"]["status"] == "fail"
    assert out["layers"]["intercept"]["status"] == "skip"
    assert out["layers"]["contract"]["status"] == "skip"
    assert out["any_fail"] is True


def test_retro_includes_probe_section(cfg, tmp_path, monkeypatch):
    """retro 读 probe-latest.json：失败层进 P0 工单 + 依赖体检小节。"""
    import vidnote.retro as rt

    cfg.paths.data.mkdir(parents=True, exist_ok=True)
    repo = Repo(connect(cfg.paths.db))
    repo.upsert_videos([VideoMeta.from_raw(
        {"aweme_id": "a1", "desc": "x", "duration": 60}, sec_uid="sec-test")])
    (cfg.paths.data / "probe-latest.json").write_text(json.dumps({
        "ts": 1762220000, "any_fail": True,
        "layers": {"asr": {"status": "fail", "msg": "av 兼容炸了", "s": 1.0},
                   "ocr": {"status": "ok", "msg": "mock", "s": 0.5}}}),
        encoding="utf-8")

    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    path = rt.build_retro(cfg, days=7, console=silent)
    md = path.read_text("utf-8")
    assert "P0" in md and "asr" in md and "依赖体检" in md
    assert "❌ **asr**" in md and "✅ **ocr**" in md
