"""tests/test_retro.py —— vidnote retro 体检报告：证据聚合 + 建议工单规则。"""

import json
import time

import pytest

from vidnote.config import load_config
from vidnote.db.repo import Repo
from vidnote.db.schema import connect
from vidnote.models import Transcript, VideoMeta


@pytest.fixture
def cfg(tmp_path):
    return load_config(root=tmp_path)


def _seed(repo):
    repo.upsert_videos([
        VideoMeta.from_raw({"aweme_id": f"a{i}", "desc": f"视频{i}", "duration": 60},
                           sec_uid="sec-test") for i in range(5)])
    for i in range(5):
        repo.set_transcript(Transcript(aweme_id=f"a{i}", source="asr",
                                       full_text=f"口播{i}"))


def test_build_retro_full_report(cfg, tmp_path):
    """错误/降级/用量/体积四类证据进报告；P1 工单指向 retry-errors。"""
    import vidnote.retro as rt

    cfg.paths.data.mkdir(parents=True, exist_ok=True)
    repo = Repo(connect(cfg.paths.db))
    _seed(repo)
    # 2 条 caption error + 1 条 degraded
    repo.update_task("a0", "caption", "error", "detail 自愈链耗尽: 403")
    repo.update_task("a1", "asr", "error", "ffmpeg 超时（>844s）")
    repo.set_summary("a2", type("S", (), {
        "theme": "（降级）", "content_type": "degraded", "one_liner": "x",
        "key_points": "[]", "entities": "[]", "hook_analysis": ""})(),
        "m", status="degraded")
    # 假用量流水（窗口内）
    cfg.paths.cache.mkdir(parents=True, exist_ok=True)
    import time as _t
    row = {"ts": int(time.time()), "model": "deepseek-flash", "purpose": "video",
           "prompt_tokens": 10000, "cache_hit_tokens": 8000, "completion_tokens": 1000}
    (cfg.paths.cache / "llm_usage.jsonl").write_text(
        json.dumps(row) + "\n", encoding="utf-8")
    # media 残留 wav
    cfg.paths.media.mkdir(parents=True, exist_ok=True)
    (cfg.paths.media / "a0.wav").write_bytes(b"x" * 2048)

    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    path = rt.build_retro(cfg, days=7, console=silent)

    md = path.read_text("utf-8")
    assert "retro-" in path.name and path.exists()
    assert "P1" in md and "2 条 error" in md and "retry-errors" in md
    assert "P2" in md and "1 条 degraded" in md
    assert "P3" in md and "wav" in md
    assert "| video | 1 | 10000 | 1000 |" in md       # 用量按 purpose 分列
    assert "detail 自愈链耗尽" in md                  # error 明细表
    assert "| caption | error | 1 |" in md           # 工序状态表
    assert "| structured | 0 |" in md and "| degraded | 1 |" in md


def test_build_retro_no_anomaly(cfg, tmp_path):
    """干净库 → 无待办工单，不误报。"""
    import vidnote.retro as rt

    cfg.paths.data.mkdir(parents=True, exist_ok=True)
    repo = Repo(connect(cfg.paths.db))
    _seed(repo)

    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    path = rt.build_retro(cfg, days=7, console=silent)
    md = path.read_text("utf-8")
    assert "本周期无异常信号" in md
    assert "P1" not in md and "P3" not in md


def test_build_retro_survives_corrupt_usage_line(cfg, tmp_path):
    """usage 流水单行坏（半截 JSON）→ 跳过该行不炸报告。"""
    import vidnote.retro as rt

    cfg.paths.data.mkdir(parents=True, exist_ok=True)
    repo = Repo(connect(cfg.paths.db))
    _seed(repo)
    cfg.paths.cache.mkdir(parents=True, exist_ok=True)
    (cfg.paths.cache / "llm_usage.jsonl").write_text(
        json.dumps({"ts": int(time.time()), "purpose": "video", "prompt_tokens": 100,
                    "completion_tokens": 10, "model": "m"}) + "\n{'bad'\n",
        encoding="utf-8")

    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    path = rt.build_retro(cfg, days=7, console=silent)
    assert "| video | 1 |" in path.read_text("utf-8")
