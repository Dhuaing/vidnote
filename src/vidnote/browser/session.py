"""浏览器会话管理（实现文档 B.5：真实 Chrome + 持久 profile + 扫码登录）。

- channel="chrome"：用系统真实 Chrome（指纹最接近真人），不用 playwright 自带 chromium；
- launch_persistent_context：登录态落在 data/browser_profile，重启复用；
- stealth_backend="patchright" 时切换 patchright 内核（T1.2b 触发式备用）。
"""

from __future__ import annotations

import logging
import time
from typing import Any

from rich.console import Console

log = logging.getLogger("vidnote.session")

_DOUYIN = "https://www.douyin.com/"
_PW: Any = None  # 模块级驱动句柄；close_session 时 stop，防 node 驱动进程残留


def _sync_playwright(backend: str):
    """按配置选内核：stealth=playwright，patchright=patchright（API 同构）。"""
    if backend == "patchright":
        try:
            from patchright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError(
                'stealth_backend="patchright" 但 patchright 未安装：pip install patchright'
            ) from exc
        return sync_playwright
    from playwright.sync_api import sync_playwright

    return sync_playwright


def open_session(cfg, headless: bool = False):
    """冷启动：真实 Chrome + 持久 profile → BrowserContext（headful 默认）。"""
    global _PW
    backend = cfg.stealth_backend
    _PW = _sync_playwright(backend)().start()

    profile = cfg.paths.profile
    profile.mkdir(parents=True, exist_ok=True)

    launch_kwargs: dict[str, Any] = dict(
        user_data_dir=str(profile),
        channel="chrome",
        headless=headless,
        locale="zh-CN",  # 浏览器语言与抖音场景一致（navigator.languages + Accept-Language）
        no_viewport=True,  # 跟随真实窗口尺寸（配合 --start-maximized），指纹更自然
        args=[
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
            "--start-maximized",
        ],
    )
    ctx = _PW.chromium.launch_persistent_context(**launch_kwargs)

    from vidnote.browser.stealth import apply_stealth

    apply_stealth(ctx, backend)
    return ctx


def close_session(ctx) -> None:
    """关会话 + 停驱动（幂等，可安全重复调用）。"""
    global _PW
    try:
        ctx.close()
    except Exception:  # noqa: BLE001
        log.debug("ctx.close 异常（忽略）", exc_info=True)
    finally:
        if _PW is not None:
            try:
                _PW.stop()
            except Exception:  # noqa: BLE001
                log.debug("playwright stop 异常（忽略）", exc_info=True)
            _PW = None


def has_session_cookie(ctx) -> bool:
    """登录判据：douyin.com 域下存在非空 sessionid cookie。"""
    for c in ctx.cookies(_DOUYIN):
        if c.get("name") == "sessionid" and c.get("value"):
            return True
    return False


def verify_login(ctx) -> bool:
    """打开抖音首页并检查登录态（重启后会话复用验证用）。"""
    from vidnote.browser.stealth import open_stealth_page

    page = open_stealth_page(ctx)
    try:
        page.goto(_DOUYIN, wait_until="domcontentloaded", timeout=30_000)
        page.wait_for_timeout(1500)
        return has_session_cookie(ctx)
    finally:
        page.close()


def ensure_login(cfg, wait_seconds: int = 240) -> bool:
    """headful 打开抖音 → 未登录则等待手机扫码（登录态持久化进 profile）。

    成功返回 True；超时返回 False（不抛异常，CLI 侧给退出码）。
    """
    console = Console()
    ctx = open_session(cfg)

    from vidnote.browser.stealth import looks_blocked, open_stealth_page

    page = open_stealth_page(ctx)
    try:
        page.goto(_DOUYIN, wait_until="domcontentloaded", timeout=30_000)
        page.wait_for_timeout(2000)

        if has_session_cookie(ctx):
            console.print("[green]✓ 已有登录态，无需扫码[/green]")
            return True

        # 尝试点开登录面板（二维码）；失败不阻塞——用户可手动点
        try:
            page.get_by_text("登录", exact=True).first.click(timeout=3000)
            page.wait_for_timeout(1200)
            try:
                page.get_by_text("扫码登录", exact=True).first.click(timeout=2000)
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001
            pass

        console.print("[bold yellow]请在弹出的浏览器窗口用抖音 App 扫码登录（小号）…[/bold yellow]")
        deadline = time.time() + wait_seconds
        while time.time() < deadline:
            if has_session_cookie(ctx):
                console.print("[green]✓ 扫码成功，登录态已持久化[/green]")
                return True
            blocked, reason = looks_blocked(page)
            if blocked:
                console.print(f"[red]出现风控拦截：{reason}——请人工完成后重试[/red]")
            time.sleep(3)

        console.print("[red]✗ 等待超时，未检测到登录态[/red]")
        return False
    finally:
        try:
            page.close()
        except Exception:  # noqa: BLE001
            pass
        close_session(ctx)
