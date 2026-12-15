"""工序状态机驱动（实现文档 B.16）：幂等推进 + 三段式提取。

三段约定：caption 命中 → 零网络结束；否则 media→asr（T4 点亮）；ocr 每步独立（T5）。
幂等：task_state 已 done 的 step 直接跳过——重复调用 extract_one 无副作用（test_state）。
"""

from __future__ import annotations

import logging
import time

from vidnote.adaptive import AdaptiveDelay
from vidnote.browser.aweme_detail import SelfHealExhausted, get_detail
from vidnote.extract.asr import transcribe as asr_transcribe
from vidnote.extract.captions import extract_caption_if_any
from vidnote.extract.downloader import resolve_stream_urls
from vidnote.extract.media import read_stream
from vidnote.extract.ocr_frames import run as ocr_run
from vidnote.models import Segment, Step

log = logging.getLogger("vidnote.state")

_KNOWN_STEPS = ("captions", "asr", "ocr")
_STEP_OF = {"captions": Step.CAPTION, "asr": Step.ASR, "ocr": Step.OCR}


class ExtractStepError(RuntimeError):
    """extract_one 未预期异常（携带出错时的 step，外层 catch-all 才能记对工序）。

    历史 bug：run_extract 的 catch-all 一律记 Step.CAPTION——ASR/OCR 阶段崩溃
    会把 caption 状态污染成 error（陈旧 error 的成因），重试范围随之失真。
    """

    def __init__(self, step: Step | None, exc: Exception):
        self.step = step
        self.exc = exc
        super().__init__(f"step={step.value if step else '未知'}: {exc}")


def _read_with_selfheal(aweme_id: str, cfg, repo, ctx, row: dict,
                        need_audio: bool, need_frames: bool):
    """读流（T4.3 自愈链）：URL 全败且 403 → force 强刷 detail 换新地址重试一次。

    返回 Artifacts；无可播放地址返回 None。
    """
    lowbr, fb = resolve_stream_urls(get_detail(ctx, aweme_id, cfg, repo))
    urls = [u for u in (lowbr, fb) if u]
    if not urls:
        return None
    kwargs = dict(aweme_id=aweme_id, urls=urls, duration=int(row.get("duration") or 0),
                  out_dir=cfg.paths.media, cfg=cfg, ctx=ctx,
                  need_audio=need_audio, need_frames=need_frames)
    try:
        return read_stream(**kwargs)
    except SelfHealExhausted as exc:
        if "403" not in str(exc) and "Forbidden" not in str(exc):
            raise
        log.warning("读流 403 → 强刷 detail 重试一次（aweme=%s）", aweme_id)
        lowbr, fb = resolve_stream_urls(
            get_detail(ctx, aweme_id, cfg, repo, force=True))
        if not (lowbr or fb):
            return None
        kwargs["urls"] = [u for u in (lowbr, fb) if u]
        return read_stream(**kwargs)


def _gallery_ocr(aweme_id: str, cfg, repo, ctx) -> str:
    """图集 OCR 通道（T5.3）：get_detail → download_gallery → run_gallery_ocr → set_ocr。"""
    from vidnote.extract.gallery import download_gallery, run_gallery_ocr

    try:
        detail = get_detail(ctx, aweme_id, cfg, repo)
    except SelfHealExhausted as exc:
        repo.update_task(aweme_id, Step.OCR, "error", str(exc)[:300])
        return "error"
    paths = download_gallery(ctx, detail, cfg.paths.media, aweme_id)
    if not paths:
        repo.update_task(aweme_id, Step.OCR, "empty", "图集无图可下载")
        return "empty"
    ocr_list = run_gallery_ocr(paths, cfg)
    repo.set_ocr(aweme_id, ocr_list)
    ok = bool(ocr_list)
    repo.update_task(aweme_id, Step.OCR, "done" if ok else "empty",
                     "" if ok else "图集 OCR 空结果")
    return "done" if ok else "empty"


def extract_one(aweme_id: str, cfg, steps: tuple[str, ...], repo, ctx,
                video_row: dict | None = None) -> str:
    """单视频逐 step 推进，返回终态（done/empty/error/skipped）。

    captions 段：get_detail（TTL 缓存）→ extract_caption_if_any → set_transcript。
    asr 段：字幕已命中 → done 跳过；否则 read_stream(仅音频) → transcribe；
      读流自愈链耗尽（403）→ force 强刷 detail 换新 URL 重试一次。
    ocr 段：视频走 read_stream 抽帧 → ocr_run；图集（aweme_type=68）走
      download_gallery → run_gallery_ocr（T5.3，无音轨不抽帧）。
    """
    result = "skipped"
    cur: Step | None = None
    try:
        for step in steps:
            if step not in _STEP_OF:
                log.warning("未知 step=%s，忽略", step)
                continue
            cur = _STEP_OF[step]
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
                if int(row.get("aweme_type") or 0) == 68:  # 图集：无音轨（T5.3）
                    repo.update_task(aweme_id, Step.ASR, "done", "图集无音轨，跳过 ASR")
                    result = "done"
                    continue
                wav = cfg.paths.media / f"{aweme_id}.wav"
                if not wav.exists():
                    art = _read_with_selfheal(aweme_id, cfg, repo, ctx, row,
                                              need_audio=True, need_frames=False)
                    if art is None:
                        repo.update_task(aweme_id, Step.ASR, "error", "无可播放地址")
                        return "error"
                t = asr_transcribe(wav, str(row.get("description") or ""), cfg)
                t.aweme_id = aweme_id
                repo.set_transcript(t)
                ok = bool(t.full_text)
                repo.update_task(aweme_id, Step.ASR, "done" if ok else "empty",
                                 "" if ok else "ASR 空结果")
                result = "done" if ok else "empty"
            elif step == "ocr":
                if not repo.pending([aweme_id], Step.OCR):
                    result = "done"
                    continue
                row = video_row or {}
                if int(row.get("aweme_type") or 0) == 68:  # 图集：直接下载原图 OCR（T5.3）
                    r = _gallery_ocr(aweme_id, cfg, repo, ctx)
                    result = r
                    continue
                art = _read_with_selfheal(aweme_id, cfg, repo, ctx, row,
                                          need_audio=False, need_frames=True)
                if art is None:
                    repo.update_task(aweme_id, Step.OCR, "error", "无可播放地址")
                    return "error"
                t = repo.get_transcript(aweme_id) or {}
                segs = [Segment(**s) for s in (t.get("segments") or [])]
                ocr_list = ocr_run(art.frames, str(t.get("full_text") or ""), segs, cfg)
                repo.set_ocr(aweme_id, ocr_list)
                ok = bool(ocr_list)
                repo.update_task(aweme_id, Step.OCR, "done" if ok else "empty",
                                 "" if ok else "OCR 空结果")
                result = "done" if ok else "empty"
    except ExtractStepError:
        raise
    except Exception as exc:  # noqa: BLE001 —— 包装 step 信息后上抛（外层记对工序）
        raise ExtractStepError(cur, exc) from exc
    return result


def run_extract(cfg, sec_uid: str, steps: tuple[str, ...] = ("captions",),
                limit: int = 0, console=None, lock=None) -> dict:
    """遍历博主全部视频逐条 extract_one（主线程串行，detail_delay 频控）。

    返回 stats 计数（done/empty/error/skipped）。中断无损：已 done 不重跑。
    lock：可选的已取得锁（API 在接受后台 job 前预先取得）；默认由本函数管理。
    """
    from vidnote.browser.session import close_session, open_session
    from vidnote.db.repo import open_repo
    from vidnote.pipeline.lock import SingleInstanceLock

    console = console or _quiet_console()
    _conn, repo = open_repo(cfg.paths.db)
    videos = repo.all_videos(sec_uid)
    batch = videos if limit <= 0 else videos[:limit]

    stats: dict[str, int] = {"done": 0, "empty": 0, "error": 0, "skipped": 0}
    if not batch:
        console.print("[yellow]库内无该博主视频——先跑 vidnote discover[/yellow]")
        return stats

    owns_lock = lock is None
    lock = lock or SingleInstanceLock(cfg.paths.root / ".vidnote.lock")
    if owns_lock and not lock.acquire():
        console.print("[red]另一个 vidnote 进程正在运行（.vidnote.lock）——"
                      "浏览器 profile 与数据库不能并行占用；请确认原任务结束后重试[/red]")
        return stats
    console.print(f"[bold]extract 开始：{len(batch)} 条 × steps={steps}[/bold]")
    delay = AdaptiveDelay(cfg.detail_delay)  # 自适应频控：异常退避，顺利回落
    ctx = None
    try:
        ctx = open_session(cfg)
        for i, v in enumerate(batch, 1):
            aid = v["aweme_id"]
            try:
                r = extract_one(aid, cfg, steps, repo, ctx, video_row=v)
            except ExtractStepError as exc:  # noqa: BLE001 —— 单条失败不阻断（B.10 容错约定）
                log.exception("extract_one %s 异常", aid)
                # 记到实际出错的 step（历史 bug：一律记 CAPTION，污染重试范围）
                repo.update_task(aid, exc.step or Step.CAPTION,
                                 "error", str(exc.exc)[:300])
                r = "error"
            except Exception as exc:  # noqa: BLE001 —— extract_one 之外的意外（理论到不了）
                log.exception("extract_one %s 异常", aid)
                repo.update_task(aid, Step.CAPTION, "error", str(exc)[:300])
                r = "error"
            stats[r] = stats.get(r, 0) + 1
            if r == "error":
                delay.on_failure()
            else:
                delay.on_success()
            if r != "skipped" or i == len(batch):
                console.print(f"  [{i}/{len(batch)}] {aid} → {r}")
            if i < len(batch):
                time.sleep(delay.sample())
    finally:
        try:
            if ctx is not None:
                close_session(ctx)
        finally:
            if owns_lock:
                lock.release()
    return stats


def _quiet_console():
    from rich.console import Console

    return Console()
