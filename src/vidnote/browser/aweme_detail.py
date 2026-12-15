"""单视频详情获取（实现文档 B.8）：打开视频页拦截 aweme/detail 响应。

三层（自下而上）：
- fresh_detail：浏览器拦截，单次获取（无缓存语义）；
- get_detail：TTL 缓存入口（cache/detail/{id}.json + 2h 盖章），失败重试一次，
  再失败抛 SelfHealExhausted（manual 兜底 = 明确报错提示人工处理）；
- should_refresh：TTL 判断（now - detail_fetched_at > 7200）。

⚠ playwright sync API 事件只在 playwright 调用挂起期间派发——
等待必须用 page.wait_for_timeout 轮询，threading.Event.wait 会冻结事件循环。
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path

log = logging.getLogger("vidnote.detail")

DETAIL_RE = re.compile(r"/aweme/v1/web/aweme/detail/")

DETAIL_TTL = 7200  # 2h（B.8）


class SelfHealExhausted(RuntimeError):
    """detail 获取自愈链耗尽（重试后仍失败）。"""


def fresh_detail(ctx, aweme_id: str, timeout: float = 20) -> dict | None:
    """goto /video/{aweme_id} → 拦截 detail 响应 → aweme_detail dict（拿不到返回 None）。"""
    from vidnote.browser.stealth import open_stealth_page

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


def should_refresh(repo, aweme_id: str, ttl: int = DETAIL_TTL) -> bool:
    """B.8：detail_fetched_at 超过 TTL（默认 2h）→ 需要刷新。"""
    return time.time() - repo.detail_fetched_at(aweme_id) > ttl


def get_detail(ctx, aweme_id: str, cfg, repo, force: bool = False) -> dict:
    """detail 获取唯一入口（B.8 自愈链）：TTL 缓存 → 浏览器 → 重试一次 → 抛错。

    - TTL 内且有缓存文件 → 直接返回（零浏览器零网络）；
    - force=True（如 403 刷 URL）无视 TTL 强制重取；
    - manual 兜底：两次失败抛 SelfHealExhausted，提示人工介入。
    """
    cache: Path = cfg.paths.cache / "detail" / f"{aweme_id}.json"
    if not force and cache.exists() and not should_refresh(repo, aweme_id):
        try:
            return json.loads(cache.read_text("utf-8"))
        except Exception:  # noqa: BLE001 —— 缓存损坏按无缓存处理
            log.warning("detail 缓存损坏，重取: %s", cache)

    detail = None
    for attempt in (1, 2):  # 重试恰好一次
        detail = fresh_detail(ctx, aweme_id)
        if detail:
            break
        log.warning("detail 第 %d 次未拦截到（aweme=%s）", attempt, aweme_id)

    if not detail:
        raise SelfHealExhausted(
            f"detail 两次未拦截到（aweme={aweme_id}）——"
            "manual 兜底：确认视频可公开访问/登录态有效后重跑，"
            f"或删除缓存 {cache} 后重试")
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(detail, ensure_ascii=False), encoding="utf-8")
    repo.set_detail_fetched(aweme_id, int(time.time()))
    return detail
