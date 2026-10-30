"""tests/test_lock.py —— T8.2 单实例锁：取得/互斥/陈旧接管/释放幂等。"""

import json
import time

from dva.pipeline.lock import SingleInstanceLock


def test_acquire_and_mutex(tmp_path):
    lock = SingleInstanceLock(tmp_path / ".dva.lock")
    assert lock.acquire() is True
    assert lock.acquire() is False            # 持有中 → 互斥
    lock.release()
    assert lock.acquire() is True             # 释放后可再取
    lock.release()


def test_release_idempotent(tmp_path):
    lock = SingleInstanceLock(tmp_path / ".dva.lock")
    lock.release()                            # 不存在不报错
    assert not (tmp_path / ".dva.lock").exists()


def test_stale_lock_taken_over(tmp_path, monkeypatch):
    p = tmp_path / ".dva.lock"
    p.write_text(json.dumps({"pid": 999999, "ts": int(time.time()) - 13 * 3600}),
                 encoding="utf-8")
    lock = SingleInstanceLock(p)
    assert lock.acquire() is True             # 陈旧锁直接接管
    assert json.loads(p.read_text("utf-8"))["pid"] != 999999


def test_dead_pid_lock_is_stale(tmp_path):
    """记录 PID 已死的锁 = 陈旧：held() 为 False，acquire 直接接管（Windows 死进程实测回归）。"""
    lk = SingleInstanceLock(tmp_path / ".dva.lock")
    lk.path.write_text(json.dumps({"pid": 0, "ts": int(time.time())}), "utf-8")
    assert not lk.held()
    assert lk.acquire()                       # 死 PID 锁被接管
    assert lk.held()
    lk.release()


def test_corrupt_lock_treated_stale(tmp_path):
    p = tmp_path / ".dva.lock"
    p.write_text("不是json", encoding="utf-8")
    assert SingleInstanceLock(p).acquire() is True
