"""tests/test_evals.py —— vidnote eval 金标准回归：选样规则 + 只测不落库 + 轮间对比。"""

import json

import pytest

from vidnote.config import load_config
from vidnote.db.repo import Repo
from vidnote.db.schema import connect
from vidnote.models import Transcript, VideoMeta, VideoSummary

GOOD = VideoSummary(theme="美食", content_type="教程", one_liner="葱油拌面",
                    key_points=["三步"], entities=[], hook_analysis="先炸葱")


@pytest.fixture
def cfg(tmp_path):
    return load_config(root=tmp_path)


def _seed(repo):
    repo.upsert_videos([
        VideoMeta.from_raw({"aweme_id": f"a{i}", "desc": f"视频{i}", "duration": 60,
                            "digg_count": 100 - i}, sec_uid="sec-test")
        for i in range(6)])
    for i in range(6):
        repo.set_transcript(Transcript(aweme_id=f"a{i}", source="asr",
                                       full_text=f"口播{i}"))
        repo.set_summary(f"a{i}", type("S", (), {
            "theme": "t", "content_type": "c", "one_liner": "x",
            "key_points": "[]", "entities": "[]", "hook_analysis": ""})(),
            "m", status="degraded" if i == 0 else "structured")


@pytest.fixture
def eval_env(cfg, tmp_path, monkeypatch):
    """mock LLMClient（不 probe）与 summarize_video（按 aid 脚本应答），零成本零网络。"""
    import vidnote.evals as ev

    cfg.paths.data.mkdir(parents=True, exist_ok=True)
    repo = Repo(connect(cfg.paths.db))
    _seed(repo)
    monkeypatch.setattr(ev, "_open_repo", lambda p: (None, repo))
    monkeypatch.setattr(ev, "LLMClient", lambda cfg: None)

    script = {"a0": ("degraded", None)}  # 难样本依旧难
    script["structured_ids"] = {f"a{i}" for i in range(1, 6)}

    def fake_summarize(client, meta, transcript, ocrs, cfg):
        aid = meta["aweme_id"]
        return ("degraded", None) if aid in script else ("structured", GOOD)

    monkeypatch.setattr(ev, "summarize_video", fake_summarize)
    return ev, repo


def test_pick_golden_hard_first(cfg, tmp_path):
    """金标准选样：degraded 优先入选，赞高 structured 补足。"""
    from vidnote.db.repo import Repo as R
    from vidnote.db.schema import connect
    from vidnote.evals import pick_golden

    repo = R(connect(tmp_path / "t.db"))
    _seed(repo)
    picks = pick_golden(repo, size=4)
    assert picks[0]["status"] == "degraded"          # 难样本排最前
    assert len(picks) == 4
    assert all(p["status"] in ("degraded", "structured") for p in picks)


def test_run_eval_no_db_write_and_delta(eval_env, cfg, monkeypatch):
    """回归：eval 不改 summaries 表（只测不落库）；第二轮出 delta 对比。"""
    ev, repo = eval_env

    before = repo.conn.execute(
        "SELECT aweme_id, status FROM summaries ORDER BY aweme_id").fetchall()
    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    out1 = ev.run_eval(cfg, size=4, console=silent)
    after = repo.conn.execute(
        "SELECT aweme_id, status FROM summaries ORDER BY aweme_id").fetchall()
    assert before == after                            # 库没被写

    assert out1["delta_structured_rate"] is None      # 首轮无对比
    latest = cfg.paths.data / "evals" / "latest.json"
    saved = json.loads(latest.read_text("utf-8"))
    assert saved["stats"]["degraded"] == 1            # a0 难样本计入

    # 第二轮：难样本修复 → structured 率升（delta > 0）
    monkeypatch.setattr(ev, "summarize_video", lambda *a, **k: ("structured", GOOD))
    out2 = ev.run_eval(cfg, size=4, console=silent)
    assert out2["delta_structured_rate"] > 0
    # 第三轮：难样本复现 → structured 率降（delta < 0）
    monkeypatch.setattr(ev, "summarize_video",
                        lambda *a, **k: ("degraded", None))
    out3 = ev.run_eval(cfg, size=4, console=silent)
    assert out3["delta_structured_rate"] < 0


def test_run_eval_requires_samples(cfg, tmp_path, monkeypatch):
    """库内无 transcript+summaries → 明确报错。"""
    import vidnote.evals as ev

    cfg.paths.data.mkdir(parents=True, exist_ok=True)
    repo = Repo(connect(cfg.paths.db))
    monkeypatch.setattr(ev, "_open_repo", lambda p: (None, repo))
    with pytest.raises(RuntimeError, match="无可评测样本"):
        ev.run_eval(cfg, size=4, console=None)
