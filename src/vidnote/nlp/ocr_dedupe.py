"""OCR 文本去噪（实现文档 B.12 / T5.2）：残差过滤 + 相邻合并。

目标：滤掉"上屏字幕"（与转写文本重复的硬字幕）和 UI 水印，只留画面增量信息
（口播里贴的代码、PPT、清单等）。全部纯函数，零外部依赖（test_ocr_dedupe 直测）。
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from vidnote.models import OcrFrame

_PUNCT_RE = re.compile(r"[\s，。、；：？！,.;:?!'\"“”‘’（）()\[\]【】《》<>—\-…·]")


def normalize_str(s: str) -> str:
    """lower / 全角半角 / 去标点空白（B.12 norm）。"""
    table = str.maketrans({chr(f): chr(t) for f, t in
                           zip(range(0xFF01, 0xFF5F), range(0x21, 0x7F))})
    return _PUNCT_RE.sub("", s.translate(table).lower())


def grams2(s: str) -> set[str]:
    """2-gram 集合（中文按字符）；单字符串退化为该字符本身。"""
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 1 else ({s} if s else set())


def jaccard2gram(a: str, b: str) -> float:
    ga, gb = grams2(normalize_str(a)), grams2(normalize_str(b))
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / len(ga | gb)


def contain2gram(a: str, b: str) -> float:
    """包含度 = 交集/较短侧（实测修正：Jaccard 对"子集"不敏感——短上屏字幕对长窗口
    Jaccard 只有 ~0.4，会被误留；包含度对截断/子集均给出 1.0）。"""
    ga, gb = grams2(normalize_str(a)), grams2(normalize_str(b))
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / min(len(ga), len(gb))


def transcript_windows(full_text: str, segments: list) -> Iterator[str]:
    """近似滑窗（B.12：连续 2–3 条 segment 合并文本），覆盖全文即可，不逐字符扫。"""
    segs = [s.text for s in segments if (s.text or "").strip()]
    if not segs:  # 无 segments（如 OCR 先行）→ 全文整窗
        if full_text.strip():
            yield full_text
        return
    n = len(segs)
    for i in range(n):
        for w in (1, 2, 3):
            if i + w <= n:
                yield "".join(segs[i:i + w])


def is_residual(text: str, full_text: str, segments: list, threshold: float) -> bool:
    """残差判定：与任一转写窗口包含度 > threshold → 不是增量（False=弃）。"""
    for win in transcript_windows(full_text, segments):
        if contain2gram(text, win) > threshold:
            return False
    return True


def merge_adjacent(frames: list[OcrFrame], gap: float = 2.5,
                   sim_threshold: float = 0.6) -> list[OcrFrame]:
    """相邻合并：时间近（≤gap 秒，fps=0.5 帧距 2s → 默认 2.5）且文本近似
    （包含度≥阈值）→ 合一帧（保留早时间、较长文本、高 conf）。

    fps=0.5 抽帧同一字幕会连续多帧重复出现，合并后 report 不被刷屏。
    """
    out: list[OcrFrame] = []
    last_t: float | None = None  # 对比基准是"上一帧"（含被合并的），否则链式重复漏合
    for f in frames:
        if (last_t is not None and f.t - last_t <= gap
                and contain2gram(f.text, out[-1].text) >= sim_threshold):
            prev = out[-1]
            out[-1] = OcrFrame(
                t=prev.t,
                text=(f.text if len(f.text) >= len(prev.text) else prev.text),
                conf=max(prev.conf, f.conf))
        else:
            out.append(f)
        last_t = f.t
    return out
