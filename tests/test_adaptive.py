"""tests/test_adaptive.py —— 自适应频控：退避帽、回落地板、三处接线。"""

import pytest

import vidnote.adaptive as ad
from vidnote.adaptive import AdaptiveDelay
from vidnote.config import load_config


@pytest.fixture
def cfg(tmp_path):
    return load_config(root=tmp_path)


@pytest.fixture(autouse=True)
def fixed_uniform(monkeypatch):
    """sample() 固定返回区间上沿——断言可确定性。"""
    monkeypatch.setattr(ad, "uniform", lambda lo, hi: hi)


def test_backoff_grows_and_caps():
    """负信号：退避加大，帽 = 基准×4（不会无限放大）。"""
    d = AdaptiveDelay((1.0, 2.0))
    for _ in range(10):
        d.on_failure()
    assert d.low == pytest.approx(4.0)   # 1.0 × 4 帽
    assert d.high == pytest.approx(8.0)  # 2.0 × 4 帽
    assert d.sample() == pytest.approx(8.0)


def test_success_recovers_to_base_floor():
    """连续顺利 8 次后逐步回落，不下穿基准。"""
    d = AdaptiveDelay((1.0, 2.0))
    d.on_failure()
    d.on_failure()
    for _ in range(50):
        d.on_success()
    assert d.low == pytest.approx(1.0)   # 地板 = 基准
    assert d.high == pytest.approx(2.0)


def test_failure_resets_streak():
    """回落中途撞负信号：计数清零，重新攒连续顺利。"""
    d = AdaptiveDelay((1.0, 2.0), recover_streak=3)
    d.on_failure()
    d.on_success()
    d.on_success()
    d.on_failure()                        # 清零
    d.on_success()
    d.on_success()
    assert d.high == pytest.approx(4.5)   # 2×1.5×1.5，未回落
    d.on_success()                        # 第 3 次 → 回落一步
    assert d.high == pytest.approx(3.6)   # 4.5/1.25


def test_invalid_base_rejected():
    with pytest.raises(ValueError):
        AdaptiveDelay((3.0, 1.0))
    with pytest.raises(ValueError):
        AdaptiveDelay((0.0, 1.0))


def test_sample_stays_in_bounds():
    d = AdaptiveDelay((1.0, 2.0))
    monkey_free = d  # sample 用的真 uniform：只验区间
    for _ in range(20):
        v = monkey_free.sample()
        assert d.low <= v <= d.high


def test_run_extract_wires_adaptive_delay(cfg, tmp_path, monkeypatch):
    """接线回归：单条异常 → on_failure（后续延迟加大）；成功 → on_success。"""
    import vidnote.pipeline.state as state
    from vidnote.models import Step, VideoMeta
    from vidnote.pipeline.state import ExtractStepError
    from vidnote.db.repo import Repo
    from vidnote.db.schema import connect

    repo = Repo(connect(tmp_path / "t.db"))
    repo.upsert_videos([
        VideoMeta.from_raw({"aweme_id": f"a{i}", "desc": "x", "duration": 60},
                           sec_uid="sec-test") for i in range(3)])
    monkeypatch.setattr("vidnote.db.repo.open_repo", lambda p: (None, repo))
    monkeypatch.setattr("vidnote.browser.session.open_session", lambda c: None)
    monkeypatch.setattr("vidnote.browser.session.close_session", lambda c: None)
    monkeypatch.setattr("vidnote.pipeline.lock.SingleInstanceLock",
                        lambda p: type("L", (), {"acquire": lambda s: True,
                                                 "release": lambda s: None})())

    seq = [ExtractStepError(Step.ASR, ValueError("崩")), "done", "done"]

    def fake_extract(*a, **k):
        item = seq.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(state, "extract_one", fake_extract)

    sleeps: list[float] = []
    monkeypatch.setattr(state.time, "sleep", lambda s: sleeps.append(s))

    silent = type("C", (), {"print": lambda self, *a, **k: None})()
    state.run_extract(cfg, "sec-test", steps=("asr",), console=silent)
    # 3 条视频 2 次间隔睡眠：第 1 次在异常后（退避 high=3×1.5=4.5），第 2 次成功后（不变）
    assert sleeps[0] == pytest.approx(4.5)   # detail_delay 基准 (1,3) 退避一次
    assert sleeps[1] == pytest.approx(4.5)   # 成功未达 recover_streak，区间不变
