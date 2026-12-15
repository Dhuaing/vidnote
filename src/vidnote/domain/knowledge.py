"""Pure knowledge domain services: extraction, TOC planning, merging, rendering, and views.

This module intentionally has zero dependencies on FastAPI, SQLite, SQLAlchemy,
or local filesystem paths. Persistence and caching enter only through ports.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable
from typing import Any, Protocol

from vidnote.db.ports import LearningRepository
from vidnote.domain.prompts import (
    MERGE_POINTS,
    MERGE_SCHEMA,
    POINTS_SCHEMA,
    SYS_POINTS,
    SYS_TOC,
    TOC_PLAN,
    TOC_SCHEMA,
    USER_POINTS,
    clip_transcript,
    ocr_residual,
)
from vidnote.models import PointDraft

log = logging.getLogger("vidnote.domain.knowledge")

MANUAL_NAME = "创作者经验学习手册.md"
FALLBACK_TITLE = "创作者经验学习手册"

GENERIC_TOC = """全书结构（按此权重组织）：
  第一章 基础认知与全景【中】：领域全景 / 核心概念 / 常见误区
  第二章 核心方法与流程【最重】：可直接照做的具体方法 / 完整步骤 / 工具用法
  第三章 问题→解法手册【重】：每条格式「症状 → 原因 → 具体解法 → 验证」，按主题分组
  第四章 经验与判断【中】：量化数字 / 选型原则（每条标注（个人经验））"""

CAT_ORDER = {"A": 0, "B": 1, "C": 2}
_POINTS_CACHE_SCHEMA_VERSION = 1


class StructuredLLM(Protocol):
    """Port for structured-JSON LLM calls."""

    def chat_structured(
        self,
        messages: list[dict[str, str]],
        schema: dict[str, Any] | None,
        *,
        purpose: str,
        required_nonempty: tuple[str, ...] = (),
    ) -> tuple[Any, str]: ...


class KnowledgeCache(Protocol):
    """Port for content-addressed knowledge intermediate caching."""

    def get(self, key: str) -> Any | None: ...

    def set(self, key: str, value: Any) -> None: ...

    def delete(self, key: str) -> None: ...


class NullKnowledgeCache:
    """In-memory no-op cache used when callers omit caching."""

    def get(self, key: str) -> Any | None:
        return None

    def set(self, key: str, value: Any) -> None:
        return None

    def delete(self, key: str) -> None:
        return None


def fingerprint(value: Any) -> str:
    """Deterministic SHA-256 content fingerprint."""
    payload = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def normalize_chapter_title(title: str) -> str:
    """Strip leading '第X章' prefixes so plan/assign/render/API share one title form."""
    return re.sub(r"^第[一二三四五六七八九十\d]+章[：:\s]*", "", str(title or "")).strip()


def safe_filename(title: str) -> str:
    """Sanitize a manual title for cross-platform filenames (max 40 chars)."""
    cleaned = re.sub(r'[\\/:*?"<>|]', "", str(title or "").strip()).strip()
    return (cleaned or FALLBACK_TITLE)[:40]


def parse_vrange(spec: str, label_to_aid: dict[str, str]) -> list[str]:
    """Parse 'V1~V30'/'V5'/'V1,V5' specs into known video keys."""
    out: list[str] = []
    for part in str(spec or "").replace("，", ",").split(","):
        part = part.strip()
        m = re.fullmatch(r"V(\d+)\s*[~\-—至]\s*V?(\d+)", part, re.I)
        if m:
            lo, hi = int(m.group(1)), int(m.group(2))
            out += [
                label_to_aid[f"V{n}"]
                for n in range(min(lo, hi), max(lo, hi) + 1)
                if f"V{n}" in label_to_aid
            ]
            continue
        m = re.fullmatch(r"V(\d+)", part, re.I)
        if m and f"V{int(m.group(1))}" in label_to_aid:
            out.append(label_to_aid[f"V{int(m.group(1))}"])
    return out


def _format_hashtags(raw_hashtags: Any) -> str:
    if isinstance(raw_hashtags, list):
        return " ".join(f"#{h}" for h in raw_hashtags)
    try:
        parsed = json.loads(raw_hashtags or "[]")
        if isinstance(parsed, list):
            return " ".join(f"#{h}" for h in parsed)
    except (json.JSONDecodeError, TypeError):
        pass
    return ""


def extract_points_for_video(
    llm: StructuredLLM,
    row: dict[str, Any],
    full_text: str,
    ocrs: list[Any],
    *,
    sec_uid: str,
    model_identity: dict[str, Any],
    cache: KnowledgeCache | None = None,
) -> tuple[str, list[PointDraft], bool]:
    """Extract knowledge points for one video using an injected cache port."""
    store = cache or NullKnowledgeCache()
    aid = str(row.get("aweme_id") or "")
    key_hash = fingerprint(
        {
            "schema": _POINTS_CACHE_SCHEMA_VERSION,
            "aid": aid,
            "transcript": full_text,
            "ocrs": [f"{o.t:.2f}|{o.text}" for o in ocrs],
            "model": model_identity,
            "system": SYS_POINTS,
            "prompt": USER_POINTS,
        }
    )[:20]
    cache_key = f"points_{sec_uid[:24]}_{aid[:12]}_{key_hash}"
    saved = store.get(cache_key)
    if isinstance(saved, dict):
        if saved.get("status") in ("structured", "empty"):
            try:
                pts = [PointDraft.model_validate(d) for d in saved.get("points") or []]
                return saved["status"], pts, True
            except ValueError as exc:
                log.warning("points 缓存校验失败，重建（%s）：%s", cache_key, exc)
        else:
            log.warning("points 缓存状态异常，重建（%s）", cache_key)
        store.delete(cache_key)

    user_msg = USER_POINTS.format(
        description=str(row.get("description") or ""),
        hashtags=_format_hashtags(row.get("hashtags")),
        transcript=clip_transcript(full_text),
        ocr_residual=ocr_residual(ocrs),
    )
    msgs = [
        {"role": "system", "content": SYS_POINTS},
        {"role": "user", "content": user_msg},
    ]
    data, mode = llm.chat_structured(msgs, POINTS_SCHEMA, purpose="points")
    if mode == "refused":
        return "refused", [], False
    raw = data.get("points") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        log.warning("points 字段缺失/非数组（aweme=%s）→ degraded", aid)
        return "degraded", [], False
    pts: list[PointDraft] = []
    for d in raw:
        try:
            pts.append(PointDraft.model_validate(d))
        except Exception:  # noqa: BLE001 —— 单条非法丢弃不影响其余
            log.warning("丢弃非法条目（aweme=%s）：%s", aid, str(d)[:80])
    status = "structured" if pts else "empty"
    store.set(cache_key, {"status": status, "points": [p.model_dump() for p in pts]})
    return status, pts, False


def plan_toc(
    llm: StructuredLLM,
    rows: list[dict[str, Any]],
    *,
    sec_uid: str,
    cache: KnowledgeCache | None = None,
    on_planned: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any] | None:
    """Plan a structured learner-oriented table of contents from video summaries."""
    store = cache or NullKnowledgeCache()
    plan_hash = fingerprint({"plan": TOC_PLAN, "system": SYS_TOC})[:12]
    cache_key = f"kb_toc_{sec_uid[:24]}_r{len(rows)}_{plan_hash}"
    cached = store.get(cache_key)
    if isinstance(cached, dict):
        if cached.get("title") and isinstance(cached.get("chapters"), list) and cached["chapters"]:
            for c in cached["chapters"]:
                c["title"] = normalize_chapter_title(c["title"])
            return cached
        log.warning("目录规划缓存无效，重建（%s）", cache_key)
        store.delete(cache_key)

    vid_list = "\n".join(
        f"[V{i}] 主题{r.get('theme') or '?'}：{(r.get('desc') or r.get('description') or '')[:60]}"
        for i, r in enumerate(rows, 1)
    )
    msgs = [
        {"role": "system", "content": SYS_TOC},
        {"role": "user", "content": TOC_PLAN.format(total=len(rows), videos=vid_list)},
    ]
    try:
        data, mode = llm.chat_structured(msgs, TOC_SCHEMA, purpose="toc")
    except Exception as exc:  # noqa: BLE001 —— 规划失败不阻断出书
        log.warning("目录规划调用失败（回退通用目录）：%s", exc)
        return None
    if not (data and data.get("title") and isinstance(data.get("chapters"), list) and data["chapters"]):
        log.warning("目录规划输出无效（mode=%s），回退通用目录", mode)
        return None
    plan = {
        "title": str(data["title"])[:60],
        "chapters": [
            {
                "title": normalize_chapter_title(c.get("title")) or f"第{i}章",
                "weight": str(c.get("weight") or "中"),
                "goal": str(c.get("goal") or ""),
                "points": [str(p) for p in (c.get("points") or [])[:6]],
                "videos": str(c.get("videos") or ""),
            }
            for i, c in enumerate(data["chapters"][:6], 1)
        ],
    }
    store.set(cache_key, plan)
    if on_planned:
        on_planned(plan)
    return plan


def assign_chapters(
    repo: LearningRepository,
    sec_uid: str,
    plan: dict[str, Any] | None,
    rows: list[dict[str, Any]],
) -> None:
    """Assign chapter titles to video knowledge points via ``LearningRepository``."""
    if not plan:
        return
    label_to_aid = {f"V{i}": r["aweme_id"] for i, r in enumerate(rows, 1)}
    covered: list[str] = []
    for ch in plan["chapters"]:
        aids = parse_vrange(ch.get("videos", ""), label_to_aid)
        if aids:
            covered += aids
            repo.set_chapter_for_videos(sec_uid, aids, ch["title"])
    if covered:
        repo.mark_unclassified(sec_uid, covered)
    repo.commit()


def merge_points(
    llm: StructuredLLM,
    repo: LearningRepository,
    sec_uid: str,
    *,
    model_name: str,
    model_identity: dict[str, Any],
    cache: KnowledgeCache | None = None,
    batch_size: int = 100,
) -> dict[str, int]:
    """Merge semantically duplicate active knowledge points within each chapter."""
    store = cache or NullKnowledgeCache()
    points = [
        p for p in repo.points_for(sec_uid, status="active")
        if not p.get("merged_at")
    ]
    stats: dict[str, int] = {"batches": 0, "merged": 0, "new": 0, "failed_batches": 0}
    if len(points) < 2:
        return stats

    by_chapter: dict[str, list[dict[str, Any]]] = {}
    for p in points:
        by_chapter.setdefault(p.get("chapter") or "", []).append(p)
    batches: list[tuple[str, list[dict[str, Any]]]] = []
    for chapter, items in by_chapter.items():
        items.sort(key=lambda p: (CAT_ORDER.get(p["category"], 9), str(p["id"])))
        for i in range(0, len(items), batch_size):
            batch = items[i:i + batch_size]
            if len(batch) >= 2:
                batches.append((chapter, batch))
            else:
                stats["skipped_small"] = stats.get("skipped_small", 0) + 1

    for chapter, batch in batches:
        semantic_entries = [
            {
                "id": p.get("id"),
                "aweme_id": p.get("aweme_id"),
                "chapter": p.get("chapter"),
                "category": p.get("category"),
                "content": p.get("content"),
                "quote": p.get("quote"),
                "difficulty": p.get("difficulty"),
                "source_label": p.get("source_label"),
                "status": p.get("status"),
            }
            for p in batch
        ]
        key_hash = fingerprint(
            {
                "schema": 1,
                "chapter": chapter,
                "entries": semantic_entries,
                "model": model_identity,
                "prompt": MERGE_POINTS,
            }
        )[:20]
        cache_key = f"learn_merge_{sec_uid[:24]}_{key_hash}"
        saved = store.get(cache_key)
        groups = saved.get("groups") if isinstance(saved, dict) else None
        if not isinstance(groups, list):
            if saved is not None:
                store.delete(cache_key)
            # Use integer prompt IDs directly when IDs are ints; use 1-based aliases for UUIDs.
            use_direct_int = all(isinstance(p["id"], int) for p in batch)
            prompt_map: dict[int, dict[str, Any]] = {}
            lines: list[str] = []
            for idx, p in enumerate(batch, 1):
                pid = p["id"] if use_direct_int else idx
                prompt_map[pid] = p
                lines.append(
                    f"[id={pid}]（{p['source_label']}）{p['category']}: {p['content']}"
                    + (f" ｜引句：{p['quote']}" if p.get("quote") else "")
                )
            msgs = [{"role": "user", "content": MERGE_POINTS.format(entries="\n".join(lines))}]
            try:
                data, mode = llm.chat_structured(msgs, MERGE_SCHEMA, purpose="merge")
            except Exception as exc:  # noqa: BLE001 —— 单批失败跳过，不阻断出书
                stats["failed_batches"] += 1
                log.warning("归并批失败（跳过，%s 条保持 active）：%s", len(batch), exc)
                continue
            groups = data.get("groups") if isinstance(data, dict) else None
            if not isinstance(groups, list):
                log.warning("归并输出无效（mode=%s）→ 跳过本批", mode)
                stats["failed_batches"] += 1
                continue
            store.set(cache_key, {"groups": groups})
        else:
            use_direct_int = all(isinstance(p["id"], int) for p in batch)
            prompt_map = {
                (p["id"] if use_direct_int else idx): p
                for idx, p in enumerate(batch, 1)
            }

        stats["batches"] += 1
        for g in groups:
            if not isinstance(g, dict):
                continue
            ids = g.get("ids") or []
            if (
                len(ids) < 2
                or len(set(ids)) != len(ids)
                or not all(i in prompt_map for i in ids)
            ):
                log.warning("归并组 ids 非法（%s），整组丢弃", ids)
                continue
            members = [prompt_map[i] for i in ids]
            content = str(g.get("content") or "").strip()
            category = str(g.get("category") or members[0]["category"])
            if category not in CAT_ORDER:
                category = members[0]["category"]
            if not content:
                continue
            repo.merge_point_group(
                sec_uid,
                [m["id"] for m in members],
                anchor_aweme_id=members[0]["aweme_id"],
                chapter=chapter or None,
                category=category,
                content=content,
                quote=str(g.get("quote") or members[0].get("quote") or ""),
                difficulty=members[0].get("difficulty") or "进阶",
                source_label=",".join(dict.fromkeys(m["source_label"] for m in members)),
                model=model_name,
            )
            stats["merged"] += len(members)
            stats["new"] += 1
        repo.commit()
    return stats


def render_manual(
    points: list[dict[str, Any]],
    plan: dict[str, Any] | None,
    title: str = "",
) -> str:
    """Pure markdown renderer from active knowledge points and optional TOC plan."""

    def _label_key(p: dict[str, Any]) -> int:
        m = re.search(r"V(\d+)", p.get("source_label") or "")
        return int(m.group(1)) if m else 10**9

    def _line(p: dict[str, Any]) -> str:
        return f"- {p['content']}（{p['source_label']}）"

    resolved_title = title or (plan or {}).get("title") or FALLBACK_TITLE
    lines = [f"# 《{resolved_title}》", ""]
    used: set[Any] = set()
    chapters = [
        (c["title"], c.get("weight") or "中", c.get("goal") or "")
        for c in (plan or {}).get("chapters", [])
    ]
    tiers = [("入门", "入门"), ("进阶", "核心"), ("高级", "精进")]
    tier_of = {"入门": 0, "进阶": 1, "高级": 2}

    def _tier(p: dict[str, Any]) -> int:
        return tier_of.get((p.get("difficulty") or "").strip(), 1)

    for idx, (ctitle, weight, goal) in enumerate(chapters, 1):
        entries = sorted(
            (p for p in points if p.get("chapter") == ctitle),
            key=lambda p: (_tier(p), CAT_ORDER.get(p["category"], 9), _label_key(p)),
        )
        if not entries:
            continue
        used |= {p["id"] for p in entries}
        num = "一二三四五六七八"[idx - 1] if idx <= 8 else str(idx)
        lines += [f"## 第{num}章 {ctitle}【{weight}】", ""]
        if goal:
            lines += [f"> 本章目标：{goal}", ""]
        for tidx, (label, _) in enumerate(tiers):
            tier_entries = [p for p in entries if _tier(p) == tidx]
            if not tier_entries:
                continue
            if len(entries) > 2:
                lines += [f"**{label}**", ""]
            lines += [_line(p) for p in tier_entries] + [""]

    rest = [p for p in points if p["id"] not in used]
    if rest:
        if chapters:
            rest.sort(key=lambda p: (CAT_ORDER.get(p["category"], 9), _label_key(p)))
            lines += ["## 未归类", ""] + [_line(p) for p in rest] + [""]
        else:
            for ckey, ctitle in (
                ("A", "方法与设计经验"),
                ("B", "问题与解法"),
                ("C", "经验与判断"),
            ):
                entries = sorted(
                    (p for p in rest if p["category"] == ckey),
                    key=_label_key,
                )
                if entries:
                    lines += [f"## {ctitle}", ""] + [_line(p) for p in entries] + [""]
    return "\n".join(lines).rstrip() + "\n"


def point_view(p: dict[str, Any]) -> dict[str, Any]:
    """Project a stored point row into the minimal UI/API card payload."""
    return {
        "id": p["id"],
        "category": p["category"],
        "content": p["content"],
        "quote": p.get("quote") or "",
        "source_t": p.get("source_t"),
        "source_label": p.get("source_label") or "",
        "aweme_id": p.get("aweme_id") or "",
        "difficulty": p.get("difficulty") or "",
        "status": p["status"],
        "chapter": p.get("chapter"),
    }


def build_kb_view(
    points: list[dict[str, Any]],
    plan: dict[str, Any] | None,
) -> dict[str, Any]:
    """Group knowledge points by TOC chapters into a framework-agnostic view dict."""
    chapters: list[dict[str, Any]] = []
    used: set[Any] = set()
    for ch in (plan or {}).get("chapters", []):
        entries = [p for p in points if p.get("chapter") == ch["title"]]
        used |= {p["id"] for p in entries}
        chapters.append(
            {
                "title": ch["title"],
                "weight": ch.get("weight") or "中",
                "goal": ch.get("goal") or "",
                "count": len(entries),
                "points": [point_view(p) for p in entries],
            }
        )
    unclassified = [point_view(p) for p in points if p["id"] not in used]
    return {
        "title": (plan or {}).get("title") or FALLBACK_TITLE,
        "chapters": chapters,
        "unclassified": unclassified,
        "plan_found": plan is not None,
    }
