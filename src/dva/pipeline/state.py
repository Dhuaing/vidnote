"""工序状态机驱动（实现文档 B.16）：幂等推进 + 三段式提取。

三段约定：caption 命中 → 零网络结束；否则 media→asr（T4 点亮）；ocr 每步独立（T5）。
幂等：task_state 已 done 的 step 直接跳过——重复调用 extract_one 无副作用（test_state）。
"""

from __future__ import annotations

import logging
import time
from random import uniform

from dva.browser.aweme_detail import SelfHealExhausted, get_detail
from dva.extract.asr import transcribe as asr_transcribe
from dva.extract.captions import extract_caption_if_any
from dva.extract.downloader import resolve_stream_urls
from dva.extract.media import read_stream
from dva.models import Step

log = logging.getLogger("dva.state")

_KNOWN_STEPS = ("captions", "asr", "ocr")


def extract_one(aweme_id: str, cfg, steps: tuple[str, ...], repo, ctx,
                video_row: dict | None = None) -> str:
    """单视频逐 step 推进，返回终态（done/empty/error/skipped）。

    captions 段：get_detail（TTL 缓存）→ extract_caption_if_any → set_transcript。
    asr 段：字幕已命中 → done 跳过；否则 read_stream(仅音频) → transcribe；
      读流自愈链耗尽（403）→ force 强刷 detail 换新 URL 重试一次。
    ocr 段：T5 点亮，未实现时显式跳过（不标 done，重跑自然补上）。
    """
    result = "skipped"
    for step in steps:
        if step == "captions":
            if not repo.pending([aweme_id], Step.CAPTION):
                result = "done"  # 幂等：已处理
                continue
            try:
                detail = get_detail(ctx, aweme_id, cfg, repo)
            except SelfHealExhausted as exc:
                repo.update_task(aweme_id, Step.CAPTION, "error", str(exc)[:300])
                return "error"
            t = extract_caption_if_any(ctx, detail, cfg.paths.cache / "srt", aweme_id)
            if t is not None:
                repo.set_transcript(t)
                repo.update_task(aweme_id, Step.CAPTION, "done")
                result = "done"
            else:
                # 字幕动作完成但无产出 → empty（ASR 兜底属于 T4 的 asr step）
                repo.update_task(aweme_id, Step.CAPTION, "empty", "无字幕")
                result = "empty"
        elif step == "asr":
            if not repo.pending([aweme_id], Step.ASR):
                result = "done"
                continue
            if repo.get_transcript(aweme_id):  # 字幕已命中 → ASR 无需
                repo.update_task(aweme_id, Step.ASR, "done", "字幕已命中，跳过 ASR")
                result = "done"
                continue
            row = video_row or {}
            wav = cfg.paths.media / f"{aweme_id}.wav"
            if not wav.exists():
                lowbr, fb = resolve_stream_urls(
                    get_detail(ctx, aweme_id, cfg, repo))
                urls = [u for u in (lowbr, fb) if u]
                if not urls:
                    repo.update_task(aweme_id, Step.ASR, "error", "无可播放地址")
                    return "error"
                try:
                    read_stream(aweme_id, urls, int(row.get("duration") or 0),
                                cfg.paths.media, cfg, ctx=ctx,
                                need_audio=True, need_frames=False)
                except SelfHealExhausted as exc:  # 403 自愈链（T4.3）：强刷 detail 换新 URL 重试一次
                    if "403" not in str(exc) and "Forbidden" not in str(exc):
                        raise
                    log.warning("读流 403 → 强刷 detail 重试一次（aweme=%s）", aweme_id)
                    lowbr, fb = resolve_stream_urls(
                        get_detail(ctx, aweme_id, cfg, repo, force=True))
                    urls = [u for u in (lowbr, fb) if u]
                    if not urls:
                        repo.update_task(aweme_id, Step.ASR, "error", "403 后强刷仍无地址")
                        return "error"
                    read_stream(aweme_id, urls, int(row.get("duration") or 0),
                                cfg.paths.media, cfg, ctx=ctx,
                                need_audio=True, need_frames=False)
            t = asr_transcribe(wav, str(row.get("desc") or ""), cfg)
            t.aweme_id = aweme_id
            repo.set_transcript(t)
            ok = bool(t.full_text)
            repo.update_task(aweme_id, Step.ASR, "done" if ok else "empty",
                             "" if ok else "ASR 空结果")
            result = "done" if ok else "empty"
        elif step == "ocr":
            log.info("step=ocr 尚未点亮（T5），跳过")
        else:
            log.warning("未知 step=%s，忽略", step)
    return result


def run_extract(cfg, sec_uid: str, steps: tuple[str, ...] = ("captions",),
                limit: int = 0, console=None) -> dict:
    """遍历博主全部视频逐条 extract_one（主线程串行，detail_delay 频控）。

    返回 stats 计数（done/empty/error/skipped）。中断无损：已 done 不重跑。
    """
    from dva.browser.session import close_session, open_session
    from dva.db.repo import open_repo

    console = console or _quiet_console()
    _conn, repo = open_repo(cfg.paths.db)
    videos = repo.all_videos(sec_uid)
    batch = videos if limit <= 0 else videos[:limit]

    stats: dict[str, int] = {"done": 0, "empty": 0, "error": 0, "skipped": 0}
    if not batch:
        console.print("[yellow]库内无该博主视频——先跑 dva discover[/yellow]")
        return stats

    console.print(f"[bold]extract 开始：{len(batch)} 条 × steps={steps}[/bold]")
    ctx = open_session(cfg)
    try:
        for i, v in enumerate(batch, 1):
            aid = v["aweme_id"]
            try:
                r = extract_one(aid, cfg, steps, repo, ctx, video_row=v)
            except Exception as exc:  # noqa: BLE001 —— 单条失败不阻断（B.10 容错约定）
                log.exception("extract_one %s 异常", aid)
                repo.update_task(aid, Step.CAPTION, "error", str(exc)[:300])
                r = "error"
            stats[r] = stats.get(r, 0) + 1
            if r != "skipped" or i == len(batch):
                console.print(f"  [{i}/{len(batch)}] {aid} → {r}")
            if i < len(batch):
                time.sleep(uniform(*cfg.detail_delay))
    finally:
        close_session(ctx)
    return stats


def _quiet_console():
    from rich.console import Console

    return Console()
