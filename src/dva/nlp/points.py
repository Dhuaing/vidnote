"""知识条目纯函数（实现文档 K.1/K.2）：quote 校验与时间戳定位。

约定：quote 是 LLM 从转写**原样照抄**的连续片段（含错别字），content 才使用
正确术语——校验在 repo.add_points 落库前进行，编造引句在入库前即被拦下
（边界审核 B5：定位产出只用于 UI 文字提示，不做伪跳转）。

本模块保持零依赖（仅 stdlib），放独立文件以避免与 learn.py 的 WIP 变更耦合。
"""

from __future__ import annotations

import unicodedata

_MAX_QUOTE_CHARS = 60  # 归一化后超长引句放弃校验/定位（易误命中，宁缺毋假）


def _norm(s: str) -> str:
    """归一化：NFKC（全半角统一）+ 仅保留字母/数字 + 小写——仅用于包含性比对。

    标点一并丢弃：ASR 转写的逗号/句号是随机插入的，LLM 抄引句时经常省略，
    保留标点会造成大量误判 unverified；去标点不改变字符序列，无误命中风险。
    """
    return "".join(
        ch for ch in unicodedata.normalize("NFKC", str(s or "")).lower()
        if unicodedata.category(ch).startswith(("L", "N"))
    )


def verify_quote(quote: str, full_text: str) -> bool:
    """quote 是否原样出现在转写中（归一化包含比对）。"""
    q = _norm(quote)
    return bool(q) and len(q) <= _MAX_QUOTE_CHARS and q in _norm(full_text)


def locate_quote(quote: str, segments: list) -> float | None:
    """quote → 起始字符所在段的 start 秒；找不到返回 None（视频级兜底）。

    实测教训（T-K3.1 真机）：ASR 段粒度 2~4s（≈10~20 字），30 字引句常跨多段，
    单段包含匹配几乎必然失败 → 改为拼接全文 + 字符位置回溯到引句起始所在段。
    segments 为 transcripts.segments 的 dict 列表（start/end/text）。
    """
    q = _norm(quote)
    if not q or len(q) > _MAX_QUOTE_CHARS:
        return None
    parts: list[str] = []
    spans: list[tuple[int, float]] = []   # (拼接后起始字符位, 段 start)
    pos = 0
    for seg in segments or []:
        text = _norm(seg.get("text") or "")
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
    for start_char, seg_start in spans:   # spans 按起点升序 → 取引句起始所在段
        if start_char <= idx:
            hit = seg_start
        else:
            break
    return hit
