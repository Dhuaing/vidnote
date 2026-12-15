"""tests/test_detail.py —— T4.3：get_detail TTL 缓存 + 重试一次 + manual 兜底。"""

import json
from pathlib import Path

import pytest

import vidnote.browser.aweme_detail as ad
from vidnote.browser.aweme_detail import SelfHealExhausted, get_detail, should_refresh
from vidnote.config import load_config
from vidnote.db.repo import Repo
from vidnote.db.schema import connect
from vidnote.models import VideoMeta

FIX = Path(__file__).parent / "fixtures"
AID = "7430010000000000002"
DETAIL = {"video": {"play_addr": {"url_list": ["https://x/a"]}}, "desc": "d"}


@pytest.fixture
def env(tmp_path):
    r = Repo(connect(tmp_path / "t.db"))
    r.upsert_videos([VideoMeta.from_raw({"aweme_id": AID})])
    cfg = load_config(root=tmp_path)
    calls = {"n": 0}

    def _set(detail, fail_times=0):
        def fake(ctx, aid, timeout=20):
            calls["n"] += 1
            return detail if calls["n"] > fail_times else None
        ad.fresh_detail = fake

    return r, cfg, calls, _set


def test_should_refresh_ttl(env):
    repo, cfg, calls, _ = env
    assert should_refresh(repo, AID) is True           # 从未盖章 → True
    import time

    repo.set_detail_fetched(AID, int(time.time()))
    assert should_refresh(repo, AID) is False          # 刚盖章 → False
    repo.set_detail_fetched(AID, int(time.time()) - 7201)
    assert should_refresh(repo, AID) is True           # 超 2h → True


def test_get_detail_cache_hit_within_ttl(env, monkeypatch):
    repo, cfg, calls, set_mock = env
    monkeypatch.setattr(ad, "fresh_detail", lambda *a, **k: DETAIL)

    d1 = get_detail(None, AID, cfg, repo)              # 首取：浏览器 → 落盘+盖章
    assert d1["desc"] == "d"
    assert (cfg.paths.cache / "detail" / f"{AID}.json").exists()
    assert repo.detail_fetched_at(AID) > 0

    set_mock(None)  # fresh_detail 再被调即炸（用哨兵模拟）
    monkeypatch.setattr(ad, "fresh_detail",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应触网")))
    d2 = get_detail(None, AID, cfg, repo)              # TTL 内 → 纯缓存
    assert d2["desc"] == "d"


def test_get_detail_expired_refetches(env, monkeypatch):
    repo, cfg, calls, _ = env
    monkeypatch.setattr(ad, "fresh_detail", lambda *a, **k: DETAIL)
    get_detail(None, AID, cfg, repo)
    repo.set_detail_fetched(AID, 0)                    # 模拟过期
    d = get_detail(None, AID, cfg, repo)
    assert d["desc"] == "d"                            # 过期 → 重新浏览器取


def test_get_detail_force_ignores_ttl(env, monkeypatch):
    repo, cfg, calls, _ = env
    monkeypatch.setattr(ad, "fresh_detail", lambda *a, **k: DETAIL)
    get_detail(None, AID, cfg, repo)
    calls2 = {"n": 0}

    def counting(ctx, aid, timeout=20):
        calls2["n"] += 1
        return DETAIL

    monkeypatch.setattr(ad, "fresh_detail", counting)
    get_detail(None, AID, cfg, repo, force=True)       # force → 无视 TTL 必触网
    assert calls2["n"] == 1


def test_get_detail_retry_once_then_raise(env, monkeypatch):
    repo, cfg, calls, _ = env
    monkeypatch.setattr(ad, "fresh_detail", lambda *a, **k: None)  # 一直失败
    with pytest.raises(SelfHealExhausted, match="manual 兜底"):
        get_detail(None, AID, cfg, repo)
    assert (cfg.paths.cache / "detail" / f"{AID}.json").exists() is False


def test_get_detail_first_fail_then_success(env, monkeypatch):
    """第一次失败、第二次成功 → 自愈成功（重试一次语义）。"""
    repo, cfg, calls, _ = env
    state = {"n": 0}

    def flaky(ctx, aid, timeout=20):
        state["n"] += 1
        return DETAIL if state["n"] >= 2 else None

    monkeypatch.setattr(ad, "fresh_detail", flaky)
    d = get_detail(None, AID, cfg, repo)
    assert d["desc"] == "d" and state["n"] == 2
