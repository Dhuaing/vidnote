"""单实例锁（T8.2）：浏览器 profile 独占 + 数据库单写，防双进程互踩。

约定：锁文件 {root}/.dva.lock，内容 = pid + 取得时间戳。
- 持有中（文件存在且 <12h）→ acquire 失败（False）；
- 陈旧锁（≥12h，前次进程大概率已死/挂起残留）→ 直接接管；
- release 幂等（文件不存在不报错）。
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

log = logging.getLogger("dva.lock")

_STALE_SEC = 12 * 3600


class SingleInstanceLock:
    def __init__(self, path: Path):
        self.path = Path(path)

    def acquire(self) -> bool:
        """尝试取得锁；失败返回 False（不阻塞不等待——用户自己决定要不要 --force）。"""
        if self.path.exists():
            if not self._stale():
                return False
            log.warning("陈旧锁（≥12h）接管: %s", self.path)
            self.path.unlink(missing_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:  # 竞态窗口被别人抢先 → 认输
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "ts": int(time.time())}, f)
        return True

    def release(self) -> None:
        self.path.unlink(missing_ok=True)

    def held(self) -> bool:
        """锁是否被活进程持有（只查不取——API 层 409 用）。"""
        return self.path.exists() and not self._stale()

    def _stale(self) -> bool:
        try:
            data = json.loads(self.path.read_text("utf-8"))
            return time.time() - int(data.get("ts") or 0) >= _STALE_SEC
        except (ValueError, OSError):
            return True  # 锁文件损坏 = 陈旧
