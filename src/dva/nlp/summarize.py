"""视频级 LLM 摘要（实现文档 B.13/B.14）：逐条结构化，降级/拒答都是合法终态。

职责切分：summarize_video 是纯 LLM 调用+校验（不落库，测试友好）；
run_summarize 负责遍历/幂等/落库。批处理铁律：单条失败不冒异常——
structured/degraded/refused 三态全部落库，报告如实呈现拒答数。
"""

from __future__ import annotations

import logging
import time

from dva.models import SummaryDegraded, VideoSummary

log = logging.getLogger("dva.summarize")


def _sleep(sec: float) -> None:
    time.sleep(sec)  # 测试注入点


def summarize_video(client, meta: dict, transcript: dict | None,
                    ocrs: list, cfg) -> tuple[str, VideoSummary | SummaryDegraded]:
    """单视频 → (status, 摘要对象)。status ∈ structured/degraded/refused。

    - refused：模型安全策略拒答（合法终态，不重试）；
    - degraded：prompt_fallback 解析失败/schema 校验失败（one_liner 留原文摘要底）；
    - structured：VideoSummary。
    """
    from dva.nlp.prompts import (
        SYS_VIDEO,
        USER_VIDEO,
        VIDEO_SCHEMA,
        clip_transcript,
        ocr_residual,
    )

    aid = meta["aweme_id"]
    full = str((transcript or {}).get("full_text") or "")
    user = USER_VIDEO.format(
        desc=str(meta.get("desc") or ""),
        hashtags=" ".join(f"#{h}" for h in (meta.get("hashtags") or [])),
        transcript=clip_transcript(full),
        ocr_residual=ocr_residual(ocrs),
    )
    data, mode = client.chat_structured(
        [{"role": "system", "content": SYS_VIDEO},
         {"role": "user", "content": user}],
        VIDEO_SCHEMA, model=cfg.llm_model)

    if mode == "refused":
        return "refused", SummaryDegraded(aweme_id=aid, text="", mode="refused")
    if data is None:
        return "degraded", SummaryDegraded(aweme_id=aid, text=clip_transcript(full, 200),
                                           mode="degraded")
    try:
        return "structured", VideoSummary.model_validate(data)
    except Exception as exc:  # noqa: BLE001 —— schema 校验失败 → 降级
        log.warning("aweme %s 摘要校验失败 → 降级: %s", aid, exc)
        return "degraded", SummaryDegraded(aweme_id=aid, text=clip_transcript(full, 200),
                                           mode="degraded")


def _open_repo(db_path):
    from dva.db.repo import open_repo

    return open_repo(db_path)


def run_summarize(cfg, sec_uid: str, video_limit: int = 0, console=None) -> dict:
    """遍历有 transcript 的视频逐条摘要（幂等：已 structured 跳过）。返回三态计数。"""
    from dva.nlp.client import LLMClient
    from dva.nlp.prompts import clip_transcript

    console = console or _quiet()
    _conn, repo = _open_repo(cfg.paths.db)
    client = LLMClient(cfg)

    batch: list[tuple[dict, dict]] = []
    no_transcript = 0
    for v in repo.all_videos(sec_uid):
        t = repo.get_transcript(v["aweme_id"])
        if t:
            batch.append((v, t))
        else:
            no_transcript += 1
        if video_limit and len(batch) >= video_limit:
            break
    if not batch:
        console.print("[yellow]库内无可用 transcript——先跑 dva extract[/yellow]")
        return {"structured": 0, "degraded": 0, "refused": 0,
                "no_transcript": no_transcript}

    stats = {"structured": 0, "degraded": 0, "refused": 0}
    console.print(f"[bold]summarize 开始：{len(batch)} 条[/bold]")
    for i, (meta, t) in enumerate(batch, 1):
        aid = meta["aweme_id"]
        if repo.summary_status(aid) == "structured":  # 幂等
            stats["structured"] += 1
            console.print(f"  [{i}/{len(batch)}] {aid} → structured（已缓存，跳过）")
            continue
        try:
            status, obj = summarize_video(client, meta, t, repo.get_ocr(aid), cfg)
        except Exception as exc:  # noqa: BLE001 —— LLMSDKFailed 等：单条失败记降级不阻断
            log.exception("summarize %s 异常", aid)
            status, obj = "degraded", SummaryDegraded(
                aweme_id=aid, text=f"LLM 调用失败: {str(exc)[:120]}", mode="degraded")
        _save(repo, aid, status, obj, t, cfg)
        stats[status] = stats.get(status, 0) + 1
        console.print(f"  [{i}/{len(batch)}] {aid} → {status}")
        if i < len(batch):
            _sleep(0.5)  # 轻频控（LLM 侧不做重压）
    stats["no_transcript"] = no_transcript
    return stats


def _save(repo, aid: str, status: str, obj, t: dict, cfg) -> None:
    """三态统一落库：degraded/refused 用占位 VideoSummary + status 标记。"""
    if isinstance(obj, SummaryDegraded):
        from dva.nlp.prompts import clip_transcript

        full = str(t.get("full_text") or "")
        s = VideoSummary(
            theme="（拒答）" if obj.mode == "refused" else "（降级）",
            content_type=obj.mode,
            one_liner=(clip_transcript(full, 120) if obj.mode == "degraded"
                       else "内容触发模型安全策略"),
        )
        repo.set_summary(aid, s, cfg.llm_model, status=status)
    else:
        repo.set_summary(aid, obj, cfg.llm_model, status=status)


def _quiet():
    from rich.console import Console

    return Console()
