"""单视频详情获取（实现文档 B.8）：打开视频页拦截 aweme/detail 响应。

T4.3 的 403 自愈链（fresh_detail TTL + 重试一次 + manual 兜底）在此基础上补全。
"""

from __future__ import annotations

import logging
import re
import threading
import time

log = logging.getLogger("dva.detail")

DETAIL_RE = re.compile(r"/aweme/v1/web/aweme/detail/")


def fresh_detail(ctx, aweme_id: str, timeout: float = 20) -> dict | None:
    """goto /video/{aweme_id} → 拦截 detail 响应 → aweme_detail dict（拿不到返回 None）。

    ⚠ playwright sync API 事件只在 playwright 调用挂起期间派发——
    等待必须用 page.wait_for_timeout 轮询，threading.Event.wait 会冻结事件循环。
    """
    from dva.browser.stealth import open_stealth_page

    page = open_stealth_page(ctx)
    holder: dict = {}
    evt = threading.Event()

    def on_response(resp) -> None:
        if not DETAIL_RE.search(resp.url):
            return
        try:
            entry = resp.json()
            if entry.get("status_code") == 0 and entry.get("aweme_detail"):
                holder.update(entry)
                evt.set()
        except Exception:  # noqa: BLE001 —— 非目标/坏响应忽略
            log.debug("detail 响应解析失败 %s", resp.url, exc_info=True)

    page.on("response", on_response)
    try:
        page.goto(f"https://www.douyin.com/video/{aweme_id}",
                  wait_until="domcontentloaded", timeout=30_000)
        deadline = time.time() + timeout
        while not evt.is_set() and time.time() < deadline:
            page.wait_for_timeout(300)  # 挂起期间事件被派发 → handler 执行
        return holder.get("aweme_detail")
    finally:
        try:
            page.close()
        except Exception:  # noqa: BLE001
            pass
