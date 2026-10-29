"""ASR 转写（实现文档 B.11）：faster-whisper 单例引擎 + VAD + 提示注入 + 幻觉截断。

- 引擎单例（模块级，进程内只加载一次）；
- GPU 检测用 ctranslate2（无 torch 依赖）；显存不足自动降档一次；
- 模型经 HF 镜像下载（HF_ENDPOINT 默认 hf-mirror.com，网络受限环境的实测选择）。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

from dva.extract.captions import merge_full
from dva.models import Segment, Transcript

if TYPE_CHECKING:
    from numpy import ndarray

log = logging.getLogger("dva.asr")

_engine = None


class AsrUnavailable(RuntimeError):
    """引擎构建失败（模型下载失败/无计算资源）。"""


def get_engine(cfg):
    """单例引擎。compute：GPU=float16，CPU=cfg.asr_compute（默认 int8）。"""
    global _engine
    if _engine is not None:
        return _engine
    os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
    # xet 协议直连 cas-server.xethub.hf.co（不过镜像，被 401）→ 禁用回落 HTTP（走镜像）
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    import ctranslate2
    from faster_whisper import WhisperModel

    device = "cuda" if ctranslate2.get_cuda_device_count() else "cpu"
    compute = "float16" if device == "cuda" else cfg.asr_compute
    try:
        _engine = WhisperModel(cfg.asr_model, device=device, compute_type=compute,
                               download_root=str(cfg.paths.cache / "models"))
    except Exception as exc:  # noqa: BLE001
        if "out of memory" in str(exc).lower() and cfg.asr_model != "small":
            log.warning("显存不足 → 降档 small 重试")
            _engine = WhisperModel("small", device=device, compute_type=compute,
                                   download_root=str(cfg.paths.cache / "models"))
        else:
            raise AsrUnavailable(str(exc)) from exc
    log.info("ASR 引擎就绪: model=%s device=%s compute=%s", cfg.asr_model, device, compute)
    return _engine


def trim_hallucination(segs: list[Segment], min_run: int = 5) -> tuple[list[Segment], bool]:
    """连续 ≥min_run 段同文本（whisper 循环幻觉）→ 保留 1 段截掉其余。"""
    out: list[Segment] = []
    warned = False
    i, n = 0, len(segs)
    while i < n:
        if i + min_run <= n and all(s.text == segs[i].text for s in segs[i:i + min_run]):
            out.append(segs[i])
            warned = True
            i += min_run
            while i < n and segs[i].text == out[-1].text:
                i += 1
        else:
            out.append(segs[i])
            i += 1
    return out, warned


def _decode_wav(path: Path) -> "ndarray":
    """stdlib wave 解码（实测修正：av 19 移除 metadata_errors，faster-whisper 的
    decode_audio 撞版本不兼容）——我们的 wav 由自己 ffmpeg 产出（16k mono PCM16），
    格式完全受控，直接 ndarray 喂模型，不再依赖 PyAV。"""
    import wave

    import numpy as np

    with wave.open(str(path), "rb") as w:
        n = w.getnframes()
        raw = w.readframes(n)
        if w.getsampwidth() != 2 or w.getnchannels() != 1:
            raise AsrUnavailable(f"wav 格式异常（需 16bit mono）: {path}")
        audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if not len(audio):
        raise AsrUnavailable(f"wav 零样本: {path}")
    return audio


def transcribe(wav: Path, hint: str, cfg) -> Transcript:
    """wav → Transcript(source=asr)。VAD 过滤静音 + 主题提示注入 + 幻觉截断。"""
    model = get_engine(cfg)
    audio = _decode_wav(wav)
    kwargs: dict = {"language": "zh", "vad_filter": True}
    if hint:
        kwargs["initial_prompt"] = f"主题：{hint[:120]}"
    raw_iter, _info = model.transcribe(audio, **kwargs)
    segs = [Segment(start=s.start, end=s.end, text=s.text.strip())
            for s in raw_iter if s.text and s.text.strip()]
    segs, warned_h = trim_hallucination(segs)
    full, warned_m = merge_full(segs)
    return Transcript(aweme_id="", source="asr", lang="zh", full_text=full,
                      segments=segs, quality_warning=warned_h or warned_m)
