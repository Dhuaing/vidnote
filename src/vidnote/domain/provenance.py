"""Pure provenance verification, timestamp location, and point triage rules."""

from __future__ import annotations

import logging
import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable

log = logging.getLogger("vidnote.domain.provenance")

_MAX_QUOTE_CHARS = 60  # 归一化后超长引句放弃校验/定位（易误命中，宁缺毋假）
_MAX_POINTS_PER_VIDEO = 8
_VALID_DIFFICULTIES = frozenset({"入门", "进阶", "高级"})


@dataclass(frozen=True)
class TriagedPoint:
    """Validated and provenance-checked knowledge point ready for persistence."""

    category: str
    content: str
    quote: str
    difficulty: str
    status: str  # "active" | "unverified"
    source_t: float | None


def normalize_text(s: str) -> str:
    """NFKC normalization keeping only letters and digits in lowercase."""
    return "".join(
        ch for ch in unicodedata.normalize("NFKC", str(s or "")).lower()
        if unicodedata.category(ch).startswith(("L", "N"))
    )


def verify_quote(quote: str, full_text: str) -> bool:
    """Return True when ``quote`` appears verbatim (after normalization) in ``full_text``."""
    q = normalize_text(quote)
    return bool(q) and len(q) <= _MAX_QUOTE_CHARS and q in normalize_text(full_text)


def locate_quote(quote: str, segments: list) -> float | None:
    """Map ``quote`` to the start timestamp (seconds) of its starting transcript segment."""
    q = normalize_text(quote)
    if not q or len(q) > _MAX_QUOTE_CHARS:
        return None
    parts: list[str] = []
    spans: list[tuple[int, float]] = []
    pos = 0
    for seg in segments or []:
        text = normalize_text(seg.get("text") or "")
        if not text:
            continue
        try:
            start = float(seg["start"])
        except (KeyError, TypeError, ValueError):
            continue
        spans.append((pos, start))
        parts.append(text)
        pos += len(text)
    concat = "".join(parts)
    idx = concat.find(q)
    if idx < 0:
        return None
    hit = None
    for start_char, seg_start in spans:
        if start_char <= idx:
            hit = seg_start
        else:
            break
    return hit


def triage_points(
    points: Iterable[Any],
    full_text: str,
    segments: list | None = None,
    *,
    aweme_id: str = "",
) -> list[TriagedPoint]:
    """Truncate, normalize difficulty, and classify points as active vs unverified."""
    pts = list(points)
    if len(pts) > _MAX_POINTS_PER_VIDEO:
        log.warning("aweme %s 条目超上限，截断（%d→%d）", aweme_id, len(pts), _MAX_POINTS_PER_VIDEO)
    pts = pts[:_MAX_POINTS_PER_VIDEO]

    out: list[TriagedPoint] = []
    for p in pts:
        content = str(getattr(p, "content", None) if not isinstance(p, dict) else p.get("content") or "").strip()
        if not content:
            continue
        raw_cat = getattr(p, "category", None) if not isinstance(p, dict) else p.get("category")
        raw_diff = getattr(p, "difficulty", None) if not isinstance(p, dict) else p.get("difficulty")
        raw_quote = getattr(p, "quote", None) if not isinstance(p, dict) else p.get("quote")

        difficulty = str(raw_diff or "").strip()
        if difficulty not in _VALID_DIFFICULTIES:
            difficulty = "进阶"
        quote = str(raw_quote or "").strip()
        if quote and verify_quote(quote, full_text):
            status = "active"
            source_t = locate_quote(quote, segments or [])
        elif quote:
            status = "unverified"
            source_t = None
        else:
            status = "active"
            source_t = None

        out.append(
            TriagedPoint(
                category=str(raw_cat),
                content=content,
                quote=quote,
                difficulty=difficulty,
                status=status,
                source_t=source_t,
            )
        )
    return out
