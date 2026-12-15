"""博主主页滚动采集（实现文档 B.7）：拦截 + 滚动 + 边滚边落库 + 风控暂停。

- 拦截页面自己发出的 `/aweme/v1/web/aweme/post/` 响应（不逆向签名）；
- handler 是 sync 回调：风控信号直接抛 RiskControlEvent，外层截图 + 等待人工解除；
- 边滚边落库（崩溃无损），重跑即增量续采；
- 对账边界：collected ≤ aweme_count 恒成立（私密/待审作品列表不返回），差值不是失败。
"""

from __future__ import annotations

import logging
import re
import threading
import time
from random import randint

from rich.console import Console

from vidnote.browser.stealth import looks_blocked, open_stealth_page
from vidnote.models import BlogMeta, VideoMeta, parse_post_page, parse_profile

log = logging.getLogger("vidnote.post_list")

AWEME_POST_RE = re.compile(r"/aweme/v1/web/aweme/post/")
PROFILE_RE = re.compile(r"/aweme/v1/web/user/profile/other/")


def _wait_evt(page, evt: threading.Event, timeout: float) -> bool:
    """等事件且不冻结 playwright 事件循环（threading.Event.wait 会停摆派发，禁止）。"""
    deadline = time.time() + timeout
    while not evt.is_set() and time.time() < deadline:
        page.wait_for_timeout(300)
    return evt.is_set()


class RiskControlEvent(RuntimeError):
    """拦截到风控信号（HTTP 非 200 / API status_code 非 0）。"""


def _wait_human_clear(page, console: Console, max_wait: int = 180) -> bool:
    """等待人工解除滑块/验证码（最多 max_wait 秒），解除返回 True。"""
    console.print("[yellow]请在浏览器窗口完成人工验证（滑块/扫码），我这边轮询等待…[/yellow]")
    deadline = time.time() + max_wait
    while time.time() < deadline:
        blocked, _reason = looks_blocked(page)
        if not blocked:
            return True
        time.sleep(5)
    return False


def open_profile_and_collect(
    ctx, sec_uid: str, cfg, max_videos: int = 100, console: Console | None = None,
) -> tuple[BlogMeta | None, list[VideoMeta]]:
    """打开主页 → 滚动到底 → (博主信息, 视频列表)。

    已收数据逐响应落库；中断（风控/超时/达到上限）都不丢已收数据。
    """
    console = console or Console()

    from vidnote.db.repo import open_repo

    _conn, repo = open_repo(cfg.paths.db)

    page = open_stealth_page(ctx)
    collected: dict[str, VideoMeta] = {}
    stop = threading.Event()
    profile_holder: dict = {}
    profile_evt = threading.Event()

    def on_response(resp) -> None:
        url = resp.url
        if PROFILE_RE.search(url):
            try:
                entry = resp.json()
                if entry.get("status_code") == 0:
                    profile_holder.update(entry)
                    profile_evt.set()
            except Exception:  # noqa: BLE001 —— profile 拿不到只影响对账，不致命
                log.debug("profile 响应解析失败", exc_info=True)
            return
        if not AWEME_POST_RE.search(url):
            return
        if resp.status != 200:
            raise RiskControlEvent(f"post HTTP {resp.status}")
        entry = resp.json()
        if entry.get("status_code") != 0:
            raise RiskControlEvent(f"post API status_code={entry.get('status_code')}")
        metas, has_more = parse_post_page(entry)
        for m in metas:
            m.sec_uid = sec_uid
            collected[m.aweme_id] = m
        repo.upsert_videos(metas)  # 边滚边落库（崩溃无损）
        if not has_more or len(collected) >= max_videos:
            stop.set()

    page.on("response", on_response)
    console.print(f"[bold]打开主页：…/user/{sec_uid[:20]}…（最多采 {max_videos} 条）[/bold]")
    page.goto(f"https://www.douyin.com/user/{sec_uid}",
              wait_until="domcontentloaded", timeout=45_000)
    _wait_evt(page, profile_evt, 20)

    # 网页版主页可能默认落在"精选"流（滚动=切视频而非加载作品列表）——尝试点开"作品"tab
    try:
        page.get_by_text("作品", exact=False).first.click(timeout=4000)
        console.print("  已点击「作品」tab")
        page.wait_for_timeout(1500)
    except Exception:  # noqa: BLE001 —— 已在作品视图则跳过
        log.debug("点击作品 tab 失败（可能已在作品视图）", exc_info=True)

    deadline = time.time() + cfg.max_collect_seconds
    stale_rounds, last_count = 0, 0
    from vidnote.adaptive import AdaptiveDelay

    delay = AdaptiveDelay(cfg.scroll_delay)  # 自适应频控：风控退避，顺利回落
    try:
        while not stop.is_set() and time.time() < deadline:
            try:
                # wheel 事件派发在鼠标当前位置：(0,0) 落在侧边栏/头部，滚不动列表容器
                # —— 先移到内容区中央再滚（实测 symptom：永远只收到首屏 21 条）
                page.mouse.move(randint(400, 900), randint(300, 600))
                page.mouse.wheel(0, randint(600, 1400))
                time.sleep(delay.sample())
            except RiskControlEvent as exc:
                delay.on_failure()
                console.print(f"[red]✗ 风控信号：{exc}[/red]")
                shot = cfg.paths.data / f"risk_{int(time.time())}.png"
                try:
                    page.screenshot(path=str(shot))
                    console.print(f"  已截图：{shot}")
                except Exception:  # noqa: BLE001
                    pass
                if _wait_human_clear(page, console):
                    console.print("  [green]风控解除，继续采集[/green]")
                    continue
                console.print("  [red]等待超时——终止本轮（已收数据已落库，可增量续跑）[/red]")
                break

            if len(collected) == last_count:
                stale_rounds += 1
                if stale_rounds >= 3:
                    console.print("[yellow]连续 3 轮滚动无新增（到底或被拦），停止滚动[/yellow]")
                    break
            else:
                stale_rounds, last_count = 0, len(collected)
                delay.on_success()  # 有新增 = 顺利信号
                console.print(f"  已捕获 [bold]{len(collected)}[/bold] 条…")
    finally:
        try:
            diag_shot = cfg.paths.data / "diag_profile_end.png"
            page.screenshot(path=str(diag_shot))  # 诊断：滚动结束时页面停在什么状态
            console.print(f"  [dim]诊断截图：{diag_shot}[/dim]")
            page.close()
        except Exception:  # noqa: BLE001
            pass

    profile = parse_profile(profile_holder)
    if profile:
        console.print(
            f"[green]博主：{profile.nickname}（作品数 {profile.aweme_count}，"
            f"粉丝 {profile.follower_count}）[/green]"
        )
    else:
        console.print("[yellow]未拦截到 profile 响应（对账将以库内计数为准）[/yellow]")
    return profile, list(collected.values())
