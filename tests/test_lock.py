"""tests/test_lock.py —— T8.2 单实例锁：取得/互斥/陈旧接管/释放幂等。"""

import json
import time

from vidnote.pipeline.lock import SingleInstanceLock


def test_acquire_and_mutex(tmp_path):
    lock = SingleInstanceLock(tmp_path / ".vidnote.lock")
    assert lock.acquire() is True
    assert lock.acquire() is False            # 同一实例重复获取 → 互斥
    assert SingleInstanceLock(tmp_path / ".vidnote.lock").acquire() is False  # 同进程另一实例
    lock.release()
    assert (tmp_path / ".vidnote.lock").exists()  # 稳定锁文件保留，不能 unlink
    assert not lock.held()
    assert lock.acquire() is True             # 释放后可再取
    lock.release()
    lock.release()                            # 重复释放幂等


def test_release_idempotent(tmp_path):
    lock = SingleInstanceLock(tmp_path / ".vidnote.lock")
    lock.release()                            # 不存在不报错
    assert not (tmp_path / ".vidnote.lock").exists()


def test_stale_lock_taken_over(tmp_path, monkeypatch):
    p = tmp_path / ".vidnote.lock"
    p.write_text(json.dumps({"pid": 999999, "ts": int(time.time()) - 13 * 3600}),
                 encoding="utf-8")
    lock = SingleInstanceLock(p)
    assert lock.acquire() is True             # 陈旧锁直接接管
    # Windows 字节锁会阻止其他句柄读取已锁区间，必须先释放再断言内容。
    lock.release()
    assert json.loads(p.read_text("utf-8"))["pid"] != 999999


def test_dead_pid_lock_is_stale(tmp_path):
    """记录 PID 已死的锁 = 陈旧：held() 为 False，acquire 直接接管（Windows 死进程实测回归）。"""
    lk = SingleInstanceLock(tmp_path / ".vidnote.lock")
    lk.path.write_text(json.dumps({"pid": 0, "ts": int(time.time())}), "utf-8")
    assert not lk.held()
    assert lk.acquire()                       # 死 PID 锁被接管
    assert lk.held()
    lk.release()


def test_corrupt_lock_treated_stale(tmp_path):
    p = tmp_path / ".vidnote.lock"
    p.write_text("不是json", encoding="utf-8")
    assert SingleInstanceLock(p).acquire() is True
