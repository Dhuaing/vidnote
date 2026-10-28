"""dva CLI（T1.1 仅骨架：doctor 可用；其余命令随各任务逐个点亮）。"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

app = typer.Typer(rich_markup_mode="rich", no_args_is_help=True,
                  help="抖音博主视频内容提取与总结工具")
console = Console()

_FFMPEG_DIRS = [
    "D:/opencode/douyin-video-analyzer/tools/bin",  # 本次安装的兜底位
]
_CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
]


def _find_ffmpeg(cfg) -> str:
    if cfg.ffmpeg_path and Path(cfg.ffmpeg_path).exists():
        return cfg.ffmpeg_path
    found = shutil.which("ffmpeg")
    if found:
        return found
    for d in _FFMPEG_DIRS:
        p = Path(d) / "ffmpeg.exe"
        if p.exists():
            return str(p)
    return ""


def _find_chrome() -> str:
    for c in _CHROME_CANDIDATES:
        if Path(c).exists():
            return c
    return ""


@app.command()
def version() -> None:
    """打印版本号。"""
    from dva import __version__

    console.print(f"dva {__version__}")


@app.command()
def doctor() -> None:
    """环境自检：Python / ffmpeg / Chrome / 磁盘 / 数据库（T1.1 验收命令）。"""
    from dva.config import load_config

    cfg = load_config()
    rows: list[tuple[bool, str, str]] = []

    ok_py = sys.version_info[:2] in {(3, 12), (3, 13), (3, 14)}
    rows.append((ok_py, f"Python {sys.version_info.major}.{sys.version_info.minor}",
                 "" if ok_py else "需要 3.11–3.14（当前版本可能缺二进制 wheel）"))

    ff = _find_ffmpeg(cfg)
    rows.append((bool(ff), f"ffmpeg：{'已找到' if ff else '未找到'}",
                 ff or "可见技术方案 1.2（imageio-ffmpeg 兜底）"))

    chrome = _find_chrome()
    rows.append((bool(chrome), f"Chrome：{'已找到' if chrome else '未找到'}",
                 chrome or "playwright install chromium 兜底可用，但真 Chrome 指纹更稳"))

    free_gb = shutil.disk_usage(cfg.paths.root).free / 2**30
    rows.append((free_gb >= 5, f"磁盘剩余 {free_gb:.1f} GB", "" if free_gb >= 5 else "需 ≥5GB"))

    # 数据库探针（顺带初始化 schema）
    try:
        from dva.db.repo import open_repo

        _, repo = open_repo(cfg.paths.db)
        v = cfg.paths.db.stat().st_size
        rows.append((True, f"SQLite 就绪（{v/1024:.0f} KB）", str(cfg.paths.db)))
    except Exception as exc:  # noqa: BLE001
        rows.append((False, "SQLite 初始化失败", str(exc)))
        console.print(_rows_table(rows, cfg))
        raise typer.Exit(code=1)

    console.print(_rows_table(rows, cfg))
    if not all(r[0] for r in rows):
        raise typer.Exit(code=1)


@app.command()
def login() -> None:
    """打开抖音等待手机扫码登录（登录态持久化到 data/browser_profile）。"""
    from dva.browser.session import ensure_login
    from dva.config import load_config

    if not ensure_login(load_config()):
        raise typer.Exit(code=1)


@app.command()
def stealth_check(times: int = typer.Option(10, "--times", help="冷启动轮数；G1 验收=10")) -> None:
    """反指纹冷启动 N 连测：6 项痕迹自检 + 风控信号探测。"""
    from dva.browser.stealth import run_cold_start_probe

    results = run_cold_start_probe(times=times)
    passed = sum(1 for r in results if r["pass"])
    console.print(f"[bold]冷启动连测：{passed}/{len(results)} 轮通过[/bold]")
    if passed != len(results):
        raise typer.Exit(code=1)


def _rows_table(rows: list[tuple[bool, str, str]], cfg) -> Table:
    table = Table(title=f"dva doctor · root={cfg.paths.root}")
    table.add_column("结果", justify="center")
    table.add_column("检查项")
    table.add_column("补充")
    for ok, item, note in rows:
        mark = "[green]✓[/green]" if ok else "[red]✗[/red]"
        table.add_row(mark, item, note)
    return table


def main() -> None:
    if sys.platform == "win32":
        # GBK 控制台下 rich 渲染 ✓ 尾栏会 UnicodeEncodeError —— 强制 utf-8（技术方案 1.2 Windows 容错）
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass
    app()


if __name__ == "__main__":
    main()
