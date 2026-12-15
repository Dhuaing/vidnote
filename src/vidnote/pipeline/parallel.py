"""并行流水线（T8.1）：读流（浏览器/网络）与 ASR/OCR 计算（CPU）重叠。

**playwright sync API 铁律**：事件只在 playwright 调用挂起期间派发——所以
浏览器相关（detail/读流/图集下载）全在主线程；worker 线程只做纯计算
（faster-whisper / RapidOCR），绝不触 playwright 和 repo（SQLite 非线程安全）。

流水线：视频 i 的转写计算与视频 i+1 的读流重叠；单 FIFO worker 保证同视频
asr→ocr 顺序（OCR 去噪要合并 transcript，行为与串行一致）。另外串行版
asr/ocr 两步会读流两次（先纯音频、再纯帧）；本版一次读流双输出（media.py
本来的设计），天然省一半流量。背压：未完成任务 >2 时主线程阻塞回收。
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import dataclass, field

from vidnote.browser.aweme_detail import SelfHealExhausted, get_detail
from vidnote.extract.media import Artifacts
from vidnote.models import Segment, Step

log = logging.getLogger("vidnote.parallel")

_MAX_OUTSTANDING = 2


def _transcribe_job(wav, desc: str, cfg):
    from vidnote.extract.asr import transcribe

    return transcribe(wav, desc, cfg)


def _ocr_job(frames, full_text: str, segments: list, cfg):
    from vidnote.extract.ocr_frames import run as ocr_run

    return ocr_run(frames, full_text, segments, cfg)


def _gallery_ocr_job(paths: list, cfg):
    from vidnote.extract.gallery import run_gallery_ocr

    return run_gallery_ocr(paths, cfg)


class _Worker:
    """单 FIFO 计算线程：只做 CPU/磁盘工作，绝不触 playwright/repo。

    结果契约：(kind, aid, payload, None) 成功 | (None, aid, None, err) 失败。
    """

    def __init__(self):
        self.jobs: queue.Queue = queue.Queue()
        self.results: queue.Queue = queue.Queue()
        self._stop = object()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def submit(self, kind: str, aid: str, fn, *args):
        self.jobs.put((kind, aid, fn, args))

    def _loop(self):
        while True:
            item = self.jobs.get()
            if item is self._stop:
                self.jobs.task_done()
                return
            kind, aid, fn, args = item
            try:
                self.results.put((kind, aid, fn(*args), None))
            except Exception as exc:  # noqa: BLE001 —— 计算失败不炸 worker
                log.exception("worker 计算异常（aweme=%s）", aid)
                self.results.put((kind, aid, None, str(exc)[:300]))
            finally:
                self.jobs.task_done()

    def outstanding(self) -> int:
        # unfinished_tasks 同时包含排队中与正在执行的任务；qsize() 会漏掉 in-flight。
        return self.jobs.unfinished_tasks + self.results.qsize()

    def stop(self):
        self.jobs.put(self._stop)
        self._thread.join()  # 调用方先 drain 全部任务，故此处必须等待线程真正退出


@dataclass
class _HeldOcr:
    """已抽好帧、等 ASR 落库后才能提交的 OCR（保持 transcript 合并行为一致）。"""
    frames: list = field(default_factory=list)      # [(t, path), ...]


def run_extract_parallel(cfg, sec_uid: str, steps: tuple[str, ...] = ("captions",),
                         limit: int = 0, console=None, lock=None) -> dict:
    """与 pipeline.state.run_extract 等价的并行版。中断无损语义不变。

    lock：可选的已取得锁（API 在接受后台 job 前预先取得）；默认由本函数管理。
    """
    from vidnote.browser.session import close_session, open_session
    from vidnote.db.repo import open_repo
    from vidnote.pipeline.lock import SingleInstanceLock
    from vidnote.pipeline.state import _quiet_console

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
        console.print("[red]另一个 vidnote 进程正在运行（.vidnote.lock）[/red]")
        return stats

    console.print(f"[bold]extract(并行) 开始：{len(batch)} 条 × steps={steps}[/bold]")
    from vidnote.adaptive import AdaptiveDelay

    delay = AdaptiveDelay(cfg.detail_delay)  # 自适应频控：异常退避，顺利回落
    ctx = None
    worker = None
    held_ocr: dict[str, _HeldOcr] = {}   # aweme_id → 等本视频 ASR 落库后提交
    try:
        ctx = open_session(cfg)
        worker = _Worker()
        for i, v in enumerate(batch, 1):
            aid = v["aweme_id"]
            _drain(repo, worker, held_ocr, stats, cfg)  # 回收已完成计算（非阻塞）
            while worker.outstanding() >= _MAX_OUTSTANDING:  # 背压
                _drain(repo, worker, held_ocr, stats, cfg, block=True)
            current_step = [Step.CAPTION]
            try:
                _advance(cfg, repo, ctx, aid, v, steps, worker, held_ocr,
                         current_step=current_step)
                delay.on_success()
            except SelfHealExhausted as exc:
                delay.on_failure()
                repo.update_task(aid, current_step[0], "error", str(exc)[:300])
                stats["error"] += 1
            except Exception as exc:  # noqa: BLE001 —— 单条失败不阻断
                delay.on_failure()
                log.exception("advance %s 异常", aid)
                repo.update_task(aid, current_step[0], "error", str(exc)[:300])
                stats["error"] += 1
            if i < len(batch):
                time.sleep(delay.sample())
        while worker.outstanding() > 0 or held_ocr:   # 收尾：等全部在途任务落地
            _drain(repo, worker, held_ocr, stats, cfg, block=True)
    finally:
        try:
            if worker is not None:
                worker.stop()
        finally:
            try:
                if ctx is not None:
                    close_session(ctx)
            finally:
                if owns_lock:
                    lock.release()
    console.print(f"[bold]extract(并行) 完成：{stats}[/bold]")
    return stats


def _drain(repo, worker: _Worker, held_ocr: dict, stats: dict, cfg,
           block: bool = False) -> None:
    """回收 worker 结果并落库（主线程）；ASR 落库后顺手提交该视频的挂起 OCR。"""
    try:
        kind, aid, payload, err = worker.results.get(timeout=None if block else 0.05)
    except queue.Empty:
        return
    if err is not None:
        failed_step = Step.ASR if kind == "asr" else Step.OCR
        repo.update_task(aid, failed_step, "error", f"计算失败: {err}")
        stats["error"] += 1
        held = held_ocr.pop(aid, None)
        if held is not None and held.frames:  # 保活性：ASR 失败也把 OCR 跑掉（串行兜底）
            from vidnote.extract.ocr_frames import run as _orun

            ocr_list = _orun(held.frames, "", [], cfg)
            repo.set_ocr(aid, ocr_list)
            stats["done" if ocr_list else "empty"] += 1
        return
    if kind == "asr":
        t = payload
        t.aweme_id = aid
        repo.set_transcript(t)
        ok = bool(t.full_text)
        repo.update_task(aid, Step.ASR, "done" if ok else "empty",
                         "" if ok else "ASR 空结果")
        stats["done" if ok else "empty"] += 1
        held = held_ocr.pop(aid, None)
        if held is not None:  # 帧已备好 → 带 transcript 提交 OCR（行为同串行）
            worker.submit("ocr", aid, _ocr_job, held.frames,
                          str(t.full_text or ""), list(t.segments), cfg)
    else:  # ocr
        ocr_list = payload
        repo.set_ocr(aid, ocr_list)
        ok = bool(ocr_list)
        repo.update_task(aid, Step.OCR, "done" if ok else "empty",
                         "" if ok else "OCR 空结果")
        stats["done" if ok else "empty"] += 1


def _advance(cfg, repo, ctx, aid: str, row: dict, steps, worker: _Worker,
             held_ocr: dict, current_step: list | None = None) -> None:
    """单视频推进：浏览器部分全在主线程；计算提交给 worker。"""
    from vidnote.extract.captions import extract_caption_if_any
    from vidnote.pipeline.state import _read_with_selfheal

    if current_step is None:
        current_step = [Step.CAPTION]
    current_step[0] = Step.CAPTION
    if "captions" in steps and repo.pending([aid], Step.CAPTION):
        try:
            detail = get_detail(ctx, aid, cfg, repo)
        except SelfHealExhausted as exc:
            repo.update_task(aid, Step.CAPTION, "error", str(exc)[:300])
            return
        t = extract_caption_if_any(ctx, detail, cfg.paths.cache / "srt", aid)
        if t is not None:
            repo.set_transcript(t)
            repo.update_task(aid, Step.CAPTION, "done")
        else:
            repo.update_task(aid, Step.CAPTION, "empty", "无字幕")

    current_step[0] = Step.ASR
    is_gallery = int(row.get("aweme_type") or 0) == 68
    need_asr = ("asr" in steps and repo.pending([aid], Step.ASR)
                and not repo.get_transcript(aid))
    if need_asr and is_gallery:  # 图集：无音轨
        repo.update_task(aid, Step.ASR, "done", "图集无音轨，跳过 ASR")
        need_asr = False
    need_ocr = "ocr" in steps and repo.pending([aid], Step.OCR)
    if not need_asr and need_ocr:
        current_step[0] = Step.OCR
    if not (need_asr or need_ocr):
        return

    art: Artifacts | None = None
    if is_gallery and need_ocr:  # 图集：主线程下载原图（浏览器），计算提交 worker
        current_step[0] = Step.OCR
        from vidnote.extract.gallery import download_gallery

        detail = get_detail(ctx, aid, cfg, repo)
        paths = download_gallery(ctx, detail, cfg.paths.media, aid)
        if paths:
            worker.submit("ocr", aid, _gallery_ocr_job, paths, cfg)
        else:
            repo.update_task(aid, Step.OCR, "empty", "图集无图可下载")
        return

    art = _read_with_selfheal(aid, cfg, repo, ctx, row,
                              need_audio=need_asr, need_frames=need_ocr)
    if art is None:
        repo.update_task(aid, Step.ASR if need_asr else Step.OCR, "error",
                         "无可播放地址")
        return

    if need_asr:
        worker.submit("asr", aid, _transcribe_job, art.wav,
                      str(row.get("description") or ""), cfg)
        if need_ocr:
            held_ocr[aid] = _HeldOcr(frames=art.frames)  # 等 ASR 落库再提交
    elif need_ocr:  # 字幕已命中 → transcript 现成，直接提交
        t = repo.get_transcript(aid) or {}
        segs = [Segment(**s) for s in (t.get("segments") or [])]
        worker.submit("ocr", aid, _ocr_job, art.frames,
                      str(t.get("full_text") or ""), segs, cfg)
