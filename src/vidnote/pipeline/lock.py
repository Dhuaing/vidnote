"""跨平台单实例锁：浏览器 profile 独占 + SQLite 单写。

锁文件 {root}/.vidnote.lock 作为稳定锁载体，真正的互斥由 OS advisory lock 保证：
- POSIX 使用 flock；Windows 使用 msvcrt.locking；
- OS 会在进程退出/崩溃时自动释放锁，不依赖 PID 猜测进程是否仍持锁；
- 文件保留为稳定 inode，不能在 release 时 unlink，否则已打开旧 inode 的等待者
  可能与新建文件上的持有者形成两个互不相见的锁域；
- 对升级前遗留的 PID+时间戳锁文件做兼容判断，陈旧锁可安全接管。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

_STALE_SEC = 12 * 3600
_LOCAL_LOCKS: dict[str, threading.Lock] = {}
_LOCAL_LOCKS_GUARD = threading.Lock()


def _pid_alive(pid: int) -> bool:
    """PID 是否存活（只用于兼容升级前没有 OS 锁的旧锁文件）。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return True
            return code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _lock_fd(fd: int) -> bool:
    """非阻塞取得文件锁；已被其他进程/线程持有时返回 False。"""
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def _read_fd(fd: int) -> bytes:
    """用持有锁的 fd 自身读回内容。

    Windows 的 msvcrt 字节锁会阻止其他句柄读取已锁区间（同进程新句柄也不行），
    因此 legacy 锁兼容判断必须走同一个 fd，而不能重新 open 路径。
    """
    os.lseek(fd, 0, os.SEEK_SET)
    chunks: list[bytes] = []
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _unlock_fd(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


class SingleInstanceLock:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._fd: int | None = None
        key = str(self.path.resolve())
        with _LOCAL_LOCKS_GUARD:
            self._local_lock = _LOCAL_LOCKS.setdefault(key, threading.Lock())

    def _read_data(self, fd: int | None = None) -> dict:
        try:
            if fd is None:
                return json.loads(self.path.read_text("utf-8"))
            return json.loads(_read_fd(fd).decode("utf-8"))
        except (ValueError, OSError, TypeError, UnicodeDecodeError):
            return {}

    @staticmethod
    def _legacy_stale(data: dict) -> bool:
        try:
            if time.time() - int(data.get("ts") or 0) >= _STALE_SEC:
                return True
            return not _pid_alive(int(data.get("pid") or 0))
        except (TypeError, ValueError):
            return True

    def acquire(self) -> bool:
        """非阻塞取得 OS 文件锁；失败返回 False。"""
        if self._fd is not None or not self._local_lock.acquire(blocking=False):
            return False
        flags = os.O_CREAT | os.O_RDWR
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, flags, 0o600)
        except Exception:
            self._local_lock.release()
            raise
        try:
            # Windows byte-range lock 要求文件至少有一个字节。
            if os.fstat(fd).st_size == 0:
                os.write(fd, b" ")
                os.fsync(fd)
            if not _lock_fd(fd):
                os.close(fd)
                self._local_lock.release()
                return False

            data = self._read_data(fd)
            if data and data.get("lock_version") != 2 and not self._legacy_stale(data):
                # 旧版本进程没有 OS 锁：升级期间仍尊重它的 PID+时间戳记录。
                _unlock_fd(fd)
                os.close(fd)
                self._local_lock.release()
                return False

            payload = {"lock_version": 2, "pid": os.getpid(), "ts": int(time.time())}
            raw = json.dumps(payload).encode("utf-8")
            os.lseek(fd, 0, os.SEEK_SET)
            view = memoryview(raw)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.ftruncate(fd, len(raw))
            os.fsync(fd)
            self._fd = fd
            return True
        except Exception:
            try:
                _unlock_fd(fd)
            except OSError:
                pass
            os.close(fd)
            self._local_lock.release()
            raise

    def release(self) -> None:
        """释放 OS 锁；锁文件保留，避免 unlink 引发 inode 竞态。"""
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            _unlock_fd(fd)
        finally:
            os.close(fd)
            self._local_lock.release()

    def held(self) -> bool:
        """检查锁是否被持有，不改变当前锁状态。"""
        if self._fd is not None or self._local_lock.locked():
            return True
        try:
            fd = os.open(self.path, os.O_RDWR)
        except FileNotFoundError:
            return False
        acquired = _lock_fd(fd)
        if not acquired:
            os.close(fd)
            return True
        try:
            data = self._read_data(fd)
            # 升级前的锁没有 OS 锁，按旧 PID+时间戳语义兼容判断。
            return bool(data and data.get("lock_version") != 2
                        and not self._legacy_stale(data))
        finally:
            try:
                _unlock_fd(fd)
            finally:
                os.close(fd)
