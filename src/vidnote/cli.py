"""vidnote CLI（T1.1 仅骨架：doctor 可用；其余命令随各任务逐个点亮）。"""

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

_REPO_ROOT = Path(__file__).resolve().parents[2]  # src/vidnote/cli.py → 仓库根（源码运行时）
_FFMPEG_DIRS = [
    str(_REPO_ROOT / "tools" / "bin"),  # 仓库内兜底位；pip 装包时路径不存在，走 PATH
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
    from vidnote import __version__

    console.print(f"vidnote {__version__}")


@app.command()
def doctor() -> None:
    """环境自检：Python / ffmpeg / Chrome / 磁盘 / 数据库（T1.1 验收命令）。"""
    from vidnote.config import load_config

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
        from vidnote.db.repo import open_repo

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
    from vidnote.browser.session import ensure_login
    from vidnote.config import load_config

    if not ensure_login(load_config()):
        raise typer.Exit(code=1)


@app.command()
def stealth_check(times: int = typer.Option(10, "--times", help="冷启动轮数；G1 验收=10")) -> None:
    """反指纹冷启动 N 连测：6 项痕迹自检 + 风控信号探测。"""
    from vidnote.browser.stealth import run_cold_start_probe

    results = run_cold_start_probe(times=times)
    passed = sum(1 for r in results if r["pass"])
    console.print(f"[bold]冷启动连测：{passed}/{len(results)} 轮通过[/bold]")
    if passed != len(results):
        raise typer.Exit(code=1)


@app.command()
def discover(target: str, max_videos: int = typer.Option(100, "--max", help="最多采集条数")) -> None:
    """采集博主主页：滚动全部视频元数据，边滚边落库（T2.2）。"""
    from vidnote.browser.post_list import open_profile_and_collect
    from vidnote.browser.profile import resolve_target
    from vidnote.browser.session import close_session, open_session
    from vidnote.config import load_config
    from vidnote.db.repo import open_repo
    from vidnote.pipeline.lock import SingleInstanceLock

    cfg = load_config()
    sec_uid = resolve_target(target)
    lock = SingleInstanceLock(cfg.paths.root / ".vidnote.lock")
    if not lock.acquire():
        console.print("[red]另一个 vidnote 浏览器任务正在运行（.vidnote.lock）[/red]")
        raise typer.Exit(code=1)
    ctx = None
    try:
        ctx = open_session(cfg)
        profile, metas = open_profile_and_collect(ctx, sec_uid, cfg, max_videos, console)
        _conn, repo = open_repo(cfg.paths.db)
        if profile:
            repo.upsert_blogger(profile)
        count = repo.video_count(sec_uid)
        console.print(f"[green]✓ 采集完成：本次 {len(metas)} 条，库内共 {count} 条[/green]")
        if profile and profile.aweme_count:
            diff = profile.aweme_count - count
            threshold = max(5, int(profile.aweme_count * 0.1))
            ok = diff <= threshold
            color, mark = ("green", "✓") if ok else ("red", "✗")
            console.print(
                f"[{color}]{mark} 对账：作品数 {profile.aweme_count} vs 采集 {count}"
                f"，差 {diff}（阈值 {threshold}）[/{color}]"
            )
    finally:
        try:
            if ctx is not None:
                close_session(ctx)
        finally:
            lock.release()


@app.command()
def status(target: str) -> None:
    """对账：采集数 vs 博主作品数 + 各工序状态统计（T2.3）。"""
    import json as _json

    from vidnote.browser.profile import resolve_target
    from vidnote.config import load_config
    from vidnote.db.repo import open_repo

    cfg = load_config()
    sec_uid = resolve_target(target)
    _conn, repo = open_repo(cfg.paths.db)
    b = repo.blogger(sec_uid)
    count = repo.video_count(sec_uid)

    table = Table(title=f"vidnote status · {(b or {}).get('nickname') or sec_uid[:20]}…")
    table.add_column("项")
    table.add_column("值")
    if b:
        table.add_row("博主", f"{b['nickname']}（粉丝 {b['follower_count']}）")
        table.add_row("作品数(接口)", str(b["aweme_count"]))
        diff = (b["aweme_count"] or 0) - count
        threshold = max(5, int((b["aweme_count"] or 0) * 0.1))
        ok = diff <= threshold
        table.add_row("对账", f"采集 {count} / 差 {diff}（阈值 {threshold}）"
                              f"{'✓' if ok else '✗ ≤ 重跑可增量补齐' if not ok else ''}")
    table.add_row("库内采集数", str(count))

    for step, by_status in repo.status_stats(sec_uid).items():
        table.add_row(f"工序 {step}", ", ".join(f"{k}={v}" for k, v in by_status.items()))

    pins = sum(
        1 for v in repo.all_videos(sec_uid)
        if v.get("raw_post") and _json.loads(v["raw_post"]).get("is_top") == 1
    )
    table.add_row("置顶(pin)", f"{pins} 条（is_top=1，实测字段；随 raw 落库）")
    console.print(table)


@app.command()
def extract(
    target: str,
    steps: str = typer.Option("captions", help="逗号分隔：captions,asr,ocr（asr/ocr 在 T4/T5 点亮）"),
    limit: int = typer.Option(0, "--limit", help="只处理前 N 条（0=全部）"),
    subtitle_only: bool = typer.Option(True, "--subtitle-only", help="零下载档（当前唯一模式；T4 后可选下载）"),
    keep_video: bool = typer.Option(False, "--keep-video", help="保留 mp4 调试档（T4 点亮）"),
    parallel: bool = typer.Option(False, "--parallel", help="并行流水线（T8.1）：读流与 ASR/OCR 计算重叠"),
) -> None:
    """提取内容：字幕线全链路（detail→cla_info→SRT→落库）（T3.2）。"""
    from vidnote.browser.profile import resolve_target
    from vidnote.config import load_config
    from vidnote.db.repo import open_repo
    from vidnote.pipeline.state import run_extract
    from vidnote.report.render import render_skeleton

    cfg = load_config()
    sec_uid = resolve_target(target)
    step_list = tuple(s.strip() for s in steps.split(",") if s.strip())
    unsupported = [s for s in step_list if s not in ("captions", "asr", "ocr")]
    if unsupported:
        console.print(f"[yellow]步骤 {unsupported} 不认识，已忽略[/yellow]")

    if parallel:
        from vidnote.pipeline.parallel import run_extract_parallel

        stats = run_extract_parallel(cfg, sec_uid, steps=step_list, limit=limit,
                                     console=console)
    else:
        stats = run_extract(cfg, sec_uid, steps=step_list, limit=limit,
                            console=console)

    # 骨架预览：抽 3 条已完成的看数据流（正式报告在 T7.1）
    _conn, repo = open_repo(cfg.paths.db)
    samples: list[str] = []
    for v in repo.all_videos(sec_uid):
        t = repo.get_transcript(v["aweme_id"])
        if t:
            from vidnote.report.render import render_video_line

            samples.append(render_video_line(v, t))
        if len(samples) >= 3:
            break
    console.print(render_skeleton(stats, samples))


@app.command()
def summarize(
    target: str,
    video_limit: int = typer.Option(0, "--video-limit", help="只摘要前 N 条（0=全部有 transcript 的）"),
    fresh_caps: bool = typer.Option(False, "--fresh-caps", help="强制重探 LLM 能力档位（忽略 7 天缓存）"),
) -> None:
    """逐条 LLM 摘要（T6.2）：structured/degraded/refused 三态全落库。需要 VIDNOTE_LLM_KEY。"""
    from vidnote.browser.profile import resolve_target
    from vidnote.config import load_config
    from vidnote.nlp.client import probe_and_cache
    from vidnote.nlp.summarize import run_summarize

    cfg = load_config()
    sec_uid = resolve_target(target)
    if fresh_caps:
        probe_and_cache(cfg, force=True)
    stats = run_summarize(cfg, sec_uid, video_limit=video_limit, console=console)
    total = stats["structured"] + stats["degraded"] + stats["refused"]
    console.print(
        f"[bold]summarize 完成[/bold] structured={stats['structured']} "
        f"degraded={stats['degraded']} refused={stats['refused']} "
        f"无转写={stats['no_transcript']}（共 {total} 条）")


@app.command()
def usage() -> None:
    """LLM 用量记账（P9/P13）：token 汇总 + 成本估算（读 data/cache/llm_usage.jsonl）。"""
    from vidnote.config import load_config
    from vidnote.nlp.client import usage_summary

    s = usage_summary(load_config())
    if not s["rows"]:
        console.print("[yellow]暂无用量记录（跑过 summarize 后会有）[/yellow]")
        return
    for r in s["rows"]:
        console.print(f"  {r['model']} / {r['purpose']}: {r['calls']} 次 "
                      f"in={r['prompt_tokens']}（命中 {r['cache_hit_tokens']}）"
                      f" out={r['completion_tokens']} ≈¥{r['cost_yuan']}")
    console.print(f"[bold]合计 {s['total_calls']} 次 / "
                  f"in={s['total_prompt']}（缓存命中 {s['total_cache_hit']}）"
                  f" out={s['total_completion']} tokens / "
                  f"估算 ≈¥{s['total_cost_yuan']}[/bold]")


@app.command()
def learn(target: str) -> None:
    """合成创作者经验学习手册（学习者视角）：从转写中归纳跨行业经验并保留来源。

    需要 VIDNOTE_LLM_KEY。map 与半程合并落缓存，重跑零成本。
    """
    from vidnote.browser.profile import resolve_target
    from vidnote.config import load_config
    from vidnote.nlp.learn import build_manual

    cfg = load_config()
    sec_uid = resolve_target(target)
    build_manual(cfg, sec_uid, console=console)


@app.command()
def run(
    target: str,
    max: int = typer.Option(100, "--max", help="discover 采集上限"),
    limit: int = typer.Option(0, "--limit", help="extract/summarize 处理条数（0=全部）"),
    skip_ocr: bool = typer.Option(False, "--skip-ocr", help="跳过 OCR 通道"),
) -> None:
    """一条龙（T7.2）：discover → extract → summarize。

    无 VIDNOTE_LLM_KEY 时自动止步于 extract（前两步不需要 key）。
    """
    import os

    from vidnote.browser.profile import resolve_target
    from vidnote.config import load_config
    from vidnote.pipeline.state import run_extract

    cfg = load_config()
    sec_uid = resolve_target(target)

    from vidnote.cli import discover as discover_cmd

    discover_cmd(target, max_videos=max)
    steps = ("captions", "asr") if skip_ocr else ("captions", "asr", "ocr")
    run_extract(cfg, sec_uid, steps=steps, limit=limit, console=console)

    if not os.environ.get("VIDNOTE_LLM_KEY"):
        console.print("[yellow]VIDNOTE_LLM_KEY 未设置——止步于 extract；"
                      "设置后运行 vidnote summarize 补完[/yellow]")
        return
    from vidnote.nlp.summarize import run_summarize

    run_summarize(cfg, sec_uid, video_limit=limit, console=console)


@app.command()
def serve(port: int = typer.Option(8000, "--port", help="HTTP 端口")) -> None:
    """启动本地 UI 服务（T9.1）：FastAPI + 浏览器打开 http://127.0.0.1:{port}。"""
    import uvicorn

    from vidnote.api import create_app

    console.print(f"[bold]vidnote serve → http://127.0.0.1:{port}[/bold]")
    uvicorn.run(create_app(), host="127.0.0.1", port=port)


@app.command()
def retry(target: str, step: str = typer.Option("", "--step", help="只重置指定 step")) -> None:
    """重置 error 状态为待处理（T7.2），下次 extract 自动重跑。"""
    from vidnote.browser.profile import resolve_target
    from vidnote.config import load_config
    from vidnote.db.repo import open_repo

    cfg = load_config()
    sec_uid = resolve_target(target)
    _conn, repo = open_repo(cfg.paths.db)
    n = repo.retry_errors(sec_uid, step or None)
    console.print(f"[bold]已重置 {n} 条 error 记录[/bold]（重跑 vidnote extract 即续）")


@app.command()
def clean(what: str = typer.Argument("media", help="media | cache | all"),
          yes: bool = typer.Option(False, "--yes", help="免确认")) -> None:
    """清理产物（T7.2）：media=wav/帧, cache=detail/模型缓存。不动数据库。

    记账账本 llm_usage.jsonl 永不清理（删了用量/成本统计就没了）。
    """
    import shutil
    from vidnote.config import load_config

    cfg = load_config()
    targets = {"media": [cfg.paths.media], "cache": [cfg.paths.cache],
               "all": [cfg.paths.media, cfg.paths.cache]}
    if what not in targets:
        console.print(f"[red]未知目标 {what}（可选 media/cache/all）[/red]")
        raise typer.Exit(1)
    if not yes:
        console.print(f"[yellow]将删除：{targets[what]}——加 --yes 确认[/yellow]")
        raise typer.Exit(0)
    for d in targets[what]:
        keep = ("llm_usage.jsonl",) if d == cfg.paths.cache else ()
        _clean_dir(d, keep)
        console.print(f"[green]已清理 {d}[/green]")


def _clean_dir(d: Path, keep: tuple[str, ...] = ()) -> None:
    """清空目录内容（keep 中的文件名保留）；目录不存在等价 no-op。

    比 rmtree 更稳：cache 目录里混着不该删的账本文件。
    """
    if not d.exists():
        return
    for item in d.iterdir():
        if item.name in keep:
            continue
        if item.is_dir():
            shutil.rmtree(item, ignore_errors=True)
        else:
            item.unlink(missing_ok=True)


@app.command()
def probe() -> None:
    """依赖活体体检：net/拦截/契约/ASR/OCR/LLM 逐层冒烟——坏了知道坏在哪层。"""
    from vidnote.config import load_config
    from vidnote.probe import run_probe

    out = run_probe(load_config(), console=console)
    if out["any_fail"]:
        raise typer.Exit(1)


@app.command()
def retro(days: int = typer.Option(7, help="LLM 用量统计窗口（天）")) -> None:
    """体检报告：聚合错误/降级/成本/体积 → docs/迭代简报/（AI 飞轮工单来源）。"""
    from vidnote.config import load_config
    from vidnote.retro import build_retro

    build_retro(load_config(), days=days, console=console)


@app.command("eval")
def eval_cmd(size: int = typer.Option(15, help="金标准集规模")) -> None:
    """金标准回归：改提示词/模型后跑——structured 率不劣化才许提交（真实 LLM 调用）。"""
    from vidnote.config import load_config
    from vidnote.evals import run_eval

    out = run_eval(load_config(), size=size, console=console)
    d = out.get("delta_structured_rate")
    if d is not None and d < 0:
        console.print("[red]structured 率劣化——提交前先修[/red]")
        raise typer.Exit(1)


@app.command()
def points(
    target: str,
    limit: int = typer.Option(0, "--limit", help="只提取前 N 条（0=全部有转写的）"),
) -> None:
    """逐条提取知识条目到 knowledge_points（实现文档 K.2）：增量幂等，缓存免重烧。需要 VIDNOTE_LLM_KEY。"""
    from vidnote.browser.profile import resolve_target
    from vidnote.config import load_config
    from vidnote.nlp.learn import run_points

    cfg = load_config()
    sec_uid = resolve_target(target)
    stats = run_points(cfg, sec_uid, limit=limit, console=console)
    console.print(
        f"[bold]points 完成[/bold] structured={stats['structured']} empty={stats['empty']} "
        f"refused={stats['refused']} degraded={stats['degraded']} skipped={stats['skipped']}")


@app.command()
def kb(target: str) -> None:
    """条目库版手册（T-K2.2）：增量提取→动态目录→章节回填→归并→纯函数渲染。需要 VIDNOTE_LLM_KEY。"""
    from vidnote.browser.profile import resolve_target
    from vidnote.config import load_config
    from vidnote.nlp.learn import build_kb_manual

    cfg = load_config()
    sec_uid = resolve_target(target)
    build_kb_manual(cfg, sec_uid, console=console)


@app.command("eval-golden")
def eval_golden_cmd(
    target: str,
    init: bool = typer.Option(False, "--init", help="生成人工标注模板（已存在需 --force）"),
    force: bool = typer.Option(False, "--force", help="覆盖已存在的模板"),
    size: int = typer.Option(20, "--size", help="模板抽样视频数"),
) -> None:
    """知识条目金标准（P13）：--init 生成标注模板；人工标注 keywords 后运行比对——召回 <80% 退出码 1。"""
    from vidnote.browser.profile import resolve_target
    from vidnote.config import load_config
    from vidnote.evals import init_golden_template, run_golden_eval

    cfg = load_config()
    sec_uid = resolve_target(target)
    if init:
        path = init_golden_template(cfg, sec_uid, size=size,
                                    console=console, force=force)
        console.print(f"人工登记 items[].points.keywords 后重跑："
                      f"[bold]vidnote eval-golden {target[:24]}…[/bold]（去掉 --init）")
        return
    out = run_golden_eval(cfg, sec_uid, console=console)
    if not out["pass"]:
        raise typer.Exit(1)


@app.command("migrate-pg")
def migrate_pg(
    pg_url: str = typer.Option(..., "--pg-url", help="目标 PostgreSQL 连接串"),
    email: str = typer.Option(..., "--email", help="导入归属的用户邮箱"),
    workspace: str = typer.Option("默认工作区", "--workspace", help="目标 workspace 名称"),
    sqlite_path: Path | None = typer.Option(None, "--sqlite", help="源 SQLite 路径（默认 data/vidnote.db）"),
    backup_path: Path | None = typer.Option(None, "--backup", help="迁移前先做只读备份的目标路径"),
) -> None:
    """只读读取本地 SQLite 并幂等导入 PostgreSQL 单用户 workspace（T1.4）。"""
    from vidnote.adapters.db import make_postgres_engine, migrate_sqlite_to_postgres
    from vidnote.config import load_config

    cfg = load_config()
    src = sqlite_path or cfg.paths.db
    engine = make_postgres_engine(pg_url)
    try:
        report = migrate_sqlite_to_postgres(
            src,
            engine,
            owner_email=email,
            workspace_name=workspace,
            backup_path=backup_path,
        )
    finally:
        engine.dispose()
    console.print(
        f"[green]✓ 迁移完成[/green] workspace={report.workspace_id} "
        f"bloggers={report.bloggers} videos={report.videos} "
        f"transcripts={report.transcripts} ocr={report.ocr_frames} "
        f"points={report.knowledge_points} sources={report.knowledge_point_sources}"
    )


def _rows_table(rows: list[tuple[bool, str, str]], cfg) -> Table:
    table = Table(title=f"vidnote doctor · root={cfg.paths.root}")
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
