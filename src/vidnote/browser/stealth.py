"""反自动化指纹对抗（实现文档 B.4 / 方案设计 3.1 专述）。

三层：
1) `apply_stealth`：playwright-stealth patch（按 page 生效，注册 context 级钩子）；
2) `self_check`：6 项痕迹自检（任何一项不过 = 对抗不足 → 提示切 patchright）；
3) `run_cold_start_probe`：冷启动 N 连测（主线程打开真实 douyin.com，统计 pass 率）。
"""

from __future__ import annotations

import logging
import time

from rich.console import Console

log = logging.getLogger("vidnote.stealth")

_STEALTH_OBJ = None  # playwright-stealth 2.x 单例（Stealth 配置对象可复用）


def _stealth():
    global _STEALTH_OBJ
    if _STEALTH_OBJ is None:
        from playwright_stealth import Stealth

        _STEALTH_OBJ = Stealth()
    return _STEALTH_OBJ


# 页面/URL 出现这些信号 = 浏览器 已被风控（滑块/验证码）
_BLOCKED_SELECTORS = (
    "iframe[src*='captcha']",
    "iframe[src*='verify']",
    "[class*='captcha']",
    "[id*='captcha']",
    "[class*='slider_verify']",
)


class StealthFailed(RuntimeError):
    """自检不通过——对抗不足。补救：config.stealth_backend='patchright' 重启。"""


def apply_stealth(ctx, backend: str = "stealth") -> None:
    """给 context 打痕迹补丁（playwright-stealth 2.x API：context 级 init script 注入）。

    约定：在创建任何页面之前调用（open_session 已保证）——此后所有页面自动带补丁。
    """
    if backend == "patchright":
        log.info("stealth_backend=patchright：内核已在 session.open_session 切换")
        return
    try:
        _stealth().apply_stealth_sync(ctx)
    except ImportError:
        log.warning("playwright-stealth 未安装——痕迹 patch 缺失，自检大概率不通过")
    except Exception as exc:  # noqa: BLE001
        log.warning("stealth patch 失败: %s", exc)


def open_stealth_page(ctx) -> "object":
    """创建页面的统一入口（补丁已在 context 级生效，无需 page 级重复 patch）。"""
    return ctx.new_page()


# 6 项痕迹自检（期望：所有 ok_* = True）
CHECK_JS = """
async () => {
  const out = {};
  // 1 webdriver 抹除（undefined 或 false 都算过）
  out.ok_webdriver = navigator.webdriver !== true;
  // 2 chrome 对象（现代 Chrome 普通页面有 app/csi/loadTimes；runtime 仅扩展上下文有）
  out.ok_chrome_obj = !!(window.chrome && window.chrome.app && window.chrome.csi);
  // 3 permissions 查询不抛 InvalidStateError
  try { await navigator.permissions.query({name: 'notifications'}); out.ok_perms = true; }
  catch (e) { out.ok_perms = false; }
  // 4 plugins 非空
  out.ok_plugins = navigator.plugins.length > 0;
  // 5 平台/UA/语言三者一致性（语言内容不强限 zh，由 session locale 保证）
  out.ok_locale = Array.isArray(navigator.languages) && navigator.languages.length > 0
    && navigator.platform === 'Win32'
    && navigator.userAgent.includes('Windows NT');
  // 6 WebGL vendor 无 headless 标记（SwiftShader/llvmpipe 等）
  try {
    const gl = document.createElement('canvas').getContext('webgl');
    const dbg = gl && gl.getExtension('WEBGL_debug_renderer_info');
    out.ok_webgl = !dbg || !/(SwiftShader|HeadlessChrome|llvmpipe|haste)/i
      .test(String(gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL)));
  } catch (e) { out.ok_webgl = false; }
  return out;
}
"""


def self_check(page) -> dict[str, bool]:
    """在目标域页面执行 6 项痕迹自检。任何 False = patch 不足。"""
    checks: dict[str, bool] = page.evaluate(CHECK_JS)
    return checks


def hard_assert(checks: dict[str, bool], console: Console | None = None) -> None:
    bad = [k for k, ok in checks.items() if not ok]
    if bad:
        if console:
            for k in bad:
                console.print(f"  [red]✗[/red] {k} 未过——痕迹对抗不足")
            console.print("[yellow]建议：data/config.toml 设 [browser] stealth_backend=\"patchright\" 后重试[/yellow]")
        raise StealthFailed(f"自检未过: {bad}")


def looks_blocked(page) -> tuple[bool, str]:
    """风控信号探测（滑块/验证码 DOM 与 URL 特征）。返回 (blocked, reason)。"""
    url = page.url or ""
    if "captcha" in url or "/verify" in url:
        return True, f"url 含风控特征: {url}"
    for sel in _BLOCKED_SELECTORS:
        try:
            if page.locator(sel).first.is_visible():
                return True, f"页面出现风控元素: {sel}"
        except Exception:  # noqa: BLE001 —— locator 查询失败不算被拦
            continue
    return False, ""


def run_cold_start_probe(times: int = 10) -> list[dict]:
    """冷启动 N 连测：开真实浏览器 → douyin.com → 6 项自检 + 风控信号 → 关闭。

    返回每轮 {round, checks, blocked, reason, pass}。人工同步看窗口：滑块即失败。
    """
    from vidnote.browser.session import open_session, close_session
    from vidnote.config import load_config

    cfg = load_config()
    console = Console()
    results: list[dict] = []
    for i in range(1, times + 1):
        console.print(f"[bold]第 {i}/{times} 轮冷启动...[/bold]")
        entry = {"round": i, "checks": {}, "blocked": False, "reason": "", "pass": False}
        try:
            ctx = open_session(cfg)          # 每轮真实冷启动（新 browser 进程）
            page = open_stealth_page(ctx)
            page.goto("https://www.douyin.com/", wait_until="domcontentloaded", timeout=30_000)
            time.sleep(2)                    # 让 JS 稳定
            entry["checks"] = self_check(page)
            hard_assert(entry["checks"])
            entry["blocked"], entry["reason"] = looks_blocked(page)
            if entry["blocked"]:
                raise StealthFailed(f"被风控: {entry['reason']}")
            entry["pass"] = True
            console.print(f"  [green]✓ 本轮通过[/green] 自检 {len(entry['checks'])} 项全绿")
        except Exception as exc:  # noqa: BLE001
            entry["reason"] = str(exc)
            console.print(f"  [red]✗ 本轮失败[/red] {entry['reason'][:120]}")
        finally:
            try:
                close_session(ctx)
            except Exception:  # noqa: BLE001
                pass
        results.append(entry)
    return results
