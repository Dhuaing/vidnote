"""OCR 帧识别（实现文档 B.12 / T5.1）：rapidocr 单例 + conf 过滤 + pHash 去重 + 残差 + 合并。

- pHash 去重：fps 抽帧同画面连续重复（T4.1 设计变更后场景冗余在此承接）——
  8×8 DCT 感知哈希，汉明距离 ≤阈值 视为近重复帧直接跳过；
- 残差过滤（T5.2）：滤上屏字幕/水印，只留画面增量；
- 相邻合并（T5.2）：同字幕跨帧合一。
"""

from __future__ import annotations

import logging
from pathlib import Path

from vidnote.models import OcrFrame
from vidnote.nlp.ocr_dedupe import is_residual, merge_adjacent

log = logging.getLogger("vidnote.ocr")

_engine = None
_PHASH_DIST = 6  # 汉明距离 ≤6/64 视为近重复（经验值，宽松侧）


def _engine_fn(cfg):
    """rapidocr 单例。返回 img_path -> (txts, scores)。"""
    global _engine
    if _engine is None:
        from rapidocr import RapidOCR

        # Minimal ONNX thread pools: the worker runs with cpus=2, and the default
        # per-core arenas inflate virtual address space past the media child's
        # RLIMIT_AS (measured +4 GiB VAS before capping).
        _engine = RapidOCR(params={
            "EngineConfig.onnxruntime.intra_op_num_threads": 1,
            "EngineConfig.onnxruntime.inter_op_num_threads": 1,
            "Global.log_level": "error",
        })
    return _engine


def _recognize(img_path: Path, cfg) -> list[tuple[str, float]]:
    """单帧识别 → [(text, conf)]；引擎异常降级为空（单帧失败不阻断）。"""
    try:
        result = _engine_fn(cfg)(str(img_path))
    except Exception:  # noqa: BLE001
        log.exception("OCR 单帧失败: %s", img_path)
        return []
    if result is None or getattr(result, "txts", None) is None:
        return []
    return list(zip(result.txts, (float(s) for s in result.scores)))


def phash(img_path: Path) -> int | None:
    """8×8 DCT 感知哈希（cv2 可用时）；失败返回 None（跳过该帧的去重判定）。"""
    try:
        import cv2
        import numpy as np

        img = cv2.imread(str(img_path), cv2.IMREAD_GRAYSCALE)
        if img is None:
            return None
        small = cv2.resize(img, (32, 32)).astype(np.float32)
        d = cv2.dct(small)[:8, :8]
        bits = d > np.median(d)
        if bits.all() or not bits.any():  # 无纹理（纯色帧 DCT 退化）→ 不参与去重
            return None
        return int("".join("1" if b else "0" for b in bits.flatten()), 2)
    except Exception:  # noqa: BLE001
        return None


def _hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def run(frames: list[tuple[float, Path]], full_text: str, segments: list,
        cfg) -> list[OcrFrame]:
    """帧序列 → 去重去噪后的 OcrFrame 列表（B.12 run 签名 + segments 滑窗用）。"""
    out: list[OcrFrame] = []
    last_hash: int | None = None
    skipped_dup = 0
    for t, path in frames:
        h = phash(path)
        if h is not None and last_hash is not None and _hamming(h, last_hash) <= _PHASH_DIST:
            skipped_dup += 1
            continue
        if h is not None:
            last_hash = h
        for txt, conf in _recognize(path, cfg):
            if conf < 0.6:  # B.12 conf 阈值
                continue
            if not is_residual(txt, full_text, segments, cfg.dedupe_threshold):
                continue  # 上屏字幕/水印 → 弃
            out.append(OcrFrame(t=t, text=txt.strip(), conf=round(conf, 3)))
    if skipped_dup:
        log.info("pHash 去重跳过 %d/%d 帧", skipped_dup, len(frames))
    return merge_adjacent(out)
