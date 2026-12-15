"""零网络字幕线（实现文档 B.10）：cla_info → 字幕 JSON → segments/SRT。

- pick_caption：caption_infos 里 zh 优先、is_auto_caption 次之；
- 解析失败/无字幕 → 返回 None → 上层走 ASR（F3 风险：字段迁移时优先修 fixture）；
- merge_full：full_text 做口水词折叠（连续 ≥3 次重复 1-2 字片段 → 保留 2 次），
  segments 永不删词（"可回查原文"的底线），发生折叠 → quality_warning=True。
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from vidnote.models import Segment, Transcript

log = logging.getLogger("vidnote.captions")

_FOLD_RE = re.compile(r"(.{1,2}?)\1{2,}")


def pick_caption(detail: dict) -> dict | None:
    """从 detail（aweme_detail 或裸 aweme dict）选一条字幕：zh 优先，auto 次之，最后第一条。"""
    video = (detail or {}).get("video") or detail or {}
    caps = ((video.get("cla_info") or {}).get("caption_infos")) or []
    if not caps:
        return None
    for c in caps:  # 1) 中文（人工/自动皆可）
        if str(c.get("lang") or "").lower().startswith("zh"):
            return c
    for c in caps:  # 2) 自动生成优先（覆盖面通常更全）
        if c.get("is_auto_caption"):
            return c
    return caps[0]


def parse_caption_json(j: dict) -> list[Segment]:
    """字幕 JSON（events[].tStartMs/dDurationMs/segs[].utf8）→ segments；空 → []。"""
    segs: list[Segment] = []
    for e in (j or {}).get("events") or []:
        text = "".join(seg.get("utf8", "") for seg in e.get("segs") or []).strip()
        if not text:
            continue
        start = (e.get("tStartMs") or 0) / 1000
        end = (e.get("tStartMs") or 0) + (e.get("dDurationMs") or 0)
        segs.append(Segment(start=start, end=end / 1000, text=text))
    return segs


def merge_full(segs: list[Segment]) -> tuple[str, bool]:
    """segments → (full_text, quality_warning)。

    折叠只作用于 full_text（LLM 消化用），segments 原文不动。
    """
    text = "".join(s.text for s in segs)
    folded = _FOLD_RE.sub(r"\1\1", text)
    return folded, folded != text


def _fmt_ts(sec: float) -> str:
    total_ms = int(round(sec * 1000))
    h, rem = divmod(total_ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def write_srt(path: Path, segs: list[Segment]) -> Path:
    """segments → SRT 文件（标准时间轴，可被播放器加载）。"""
    lines: list[str] = []
    for i, sg in enumerate(segs, 1):
        lines.append(f"{i}\n{_fmt_ts(sg.start)} --> {_fmt_ts(sg.end)}\n{sg.text}\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def fetch_caption_json(ctx, caption_url: str) -> dict:
    """经 context 级 request 拉字幕小文件（带 Referer）。T3.2 全链路/T4.3 复用。"""
    resp = ctx.request.get(caption_url, headers={"Referer": "https://www.douyin.com/"})
    resp.raise_for_status()
    return resp.json()


def extract_caption_if_any(ctx, detail: dict, out_dir: Path,
                           aweme_id: str) -> Transcript | None:
    """字幕线完整入口：pick → 拉取 → 解析 → SRT → Transcript；任何一环为空 → None（走 ASR）。"""
    pick = pick_caption(detail)
    if not pick:
        return None
    url = pick.get("Url") or pick.get("url")
    if not url:
        return None
    try:
        j = fetch_caption_json(ctx, url)
    except Exception as exc:  # noqa: BLE001 —— 字幕拉取失败降级走 ASR
        log.warning("aweme %s 字幕拉取失败: %s", aweme_id, exc)
        return None
    segs = parse_caption_json(j)
    if not segs:  # 解析失败视为无字幕 → 走 ASR
        return None
    out_dir.mkdir(parents=True, exist_ok=True)
    srt_path = write_srt(out_dir / f"{aweme_id}.srt", segs)
    full, warned = merge_full(segs)
    return Transcript(
        aweme_id=aweme_id, source="caption", lang=str(pick.get("lang") or "zh"),
        full_text=full, segments=segs, srt_path=str(srt_path), quality_warning=warned,
    )
