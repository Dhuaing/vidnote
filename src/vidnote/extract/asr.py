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

from vidnote.extract.captions import merge_full
from vidnote.models import Segment, Transcript

if TYPE_CHECKING:
    from numpy import ndarray

log = logging.getLogger("vidnote.asr")

_engine = None


class AsrUnavailable(RuntimeError):
    """引擎构建失败（模型下载失败/无计算资源）。"""


def _cuda_usable() -> bool:
    """GPU 可用性探测（实测修正：WhisperModel(device='cuda') 构建不报错，
    第一次 encode 才因缺 cublas64_12.dll 炸——构建前先 ctypes 试加载。"""
    import ctypes

    try:
        for dll in ("cublas64_12.dll", "cudart64_12.dll"):
            ctypes.WinDLL(dll)
        return True
    except OSError:
        log.warning("检测到 CUDA 设备但运行库缺失（cublas64_12/cudart64_12）→ 回落 CPU")
        return False


def get_engine(cfg, force_cpu: bool = False):
    """单例引擎。compute：GPU=float16，CPU=cfg.asr_compute（默认 int8）。

    GPU 是加速项不是硬依赖：运行库缺失/OOM 均自动回落 CPU。
    """
    global _engine
    if _engine is not None:
        return _engine
    # Compose forwards an unset variable as an empty string; huggingface_hub then
    # builds a protocol-less URL ("URL missing http://"). Treat empty as unset.
    if not os.environ.get("HF_ENDPOINT", "").strip():
        os.environ.pop("HF_ENDPOINT", None)
    os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
    # xet 协议直连 cas-server.xethub.hf.co（不过镜像，被 401）→ 禁用回落 HTTP（走镜像）
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    import ctranslate2
    from faster_whisper import WhisperModel

    has_cuda = bool(ctranslate2.get_cuda_device_count()) and not force_cpu \
        and _cuda_usable()
    # Cap CPU threads: the hosted worker runs with cpus=2, and unlimited
    # ctranslate2 thread pools inflate virtual address space enough to break
    # RLIMIT_AS (measured ~7 GiB VAS before capping).
    try:
        cpu_threads = max(1, int(os.environ.get("VIDNOTE_MEDIA_ASR_THREADS", "2")))
    except ValueError:
        cpu_threads = 2
    attempts = ([("cuda", "float16"), ("cpu", cfg.asr_compute)] if has_cuda
                else [("cpu", cfg.asr_compute)])
    last_exc: Exception | None = None
    for device, compute in attempts:  # GPU 失败 → CPU 兜底；OOM → 降档 small
        model_name = cfg.asr_model
        try:
            try:
                _engine = WhisperModel(model_name, device=device, compute_type=compute,
                                       download_root=str(cfg.paths.cache / "models"),
                                       cpu_threads=cpu_threads, num_workers=1)
            except Exception as exc:
                if "out of memory" in str(exc).lower() and model_name != "small":
                    log.warning("显存不足 → 降档 small 重试")
                    model_name = "small"
                    _engine = WhisperModel(model_name, device=device, compute_type=compute,
                                           download_root=str(cfg.paths.cache / "models"),
                                           cpu_threads=cpu_threads, num_workers=1)
                else:
                    raise
            log.info("ASR 引擎就绪: model=%s device=%s compute=%s",
                     model_name, device, compute)
            return _engine
        except Exception as exc:  # noqa: BLE001 —— 本档失败降下一档
            last_exc = exc
            log.warning("ASR 构建失败（device=%s）: %s", device, exc)
    raise AsrUnavailable(str(last_exc))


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


def _collect(model, audio, kwargs: dict) -> list[Segment]:
    return [Segment(start=s.start, end=s.end, text=s.text.strip())
            for s in model.transcribe(audio, **kwargs)[0]
            if s.text and s.text.strip()]


def transcribe(wav: Path, hint: str, cfg) -> Transcript:
    """wav → Transcript(source=asr)。VAD 过滤静音 + 主题提示注入 + 幻觉截断。"""
    global _engine
    model = get_engine(cfg)
    audio = _decode_wav(wav)
    kwargs: dict = {"language": "zh", "vad_filter": True}
    if hint:
        kwargs["initial_prompt"] = f"主题：{hint[:120]}"
    try:
        segs = _collect(model, audio, kwargs)
    except RuntimeError as exc:  # GPU 运行时错误（构建期探测兜不住的）→ CPU 重试一次
        if not any(k in str(exc).lower() for k in ("cublas", "cudart", "cudnn", ".dll", "cuda")):
            raise
        log.warning("GPU 转写失败 → 强制 CPU 重试: %s", exc)
        _engine = None
        segs = _collect(get_engine(cfg, force_cpu=True), audio, kwargs)
    segs, warned_h = trim_hallucination(segs)
    full, warned_m = merge_full(segs)
    return Transcript(aweme_id="", source="asr", lang="zh", full_text=full,
                      segments=segs, quality_warning=warned_h or warned_m)
