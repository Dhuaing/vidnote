"""Cloud ASR provider (DashScope Paraformer realtime) with sentence timestamps.

Selected with ``DVA_ASR_PROVIDER=cloud``. The media child keeps its resource
limits; only the ASR step changes, OCR stays local. The API key is injected by
the parent worker as ``DVA_ASR_CLOUD_KEY`` (never logged, never written to disk).

Protocol: WebSocket duplex run-task -> task-started -> binary PCM frames ->
finish-task -> result-generated(task-finished). See
https://help.aliyun.com/zh/model-studio/ws-paraformer-real-time-service
"""
from __future__ import annotations

import json
import os
import time
import uuid
import wave
from dataclasses import dataclass
from pathlib import Path

from dva.models import Segment, Transcript

DEFAULT_WS_URL = "wss://dashscope.aliyuncs.com/api-ws/v1/inference"
DEFAULT_MODEL = "paraformer-realtime-v2"
DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_CHUNK_BYTES = 6400  # 200 ms of 16 kHz / 16-bit mono
CLOUD_ASR_COST_MICROUNITS_PER_MINUTE = 13_200  # ¥0.00022/s × 60 s × 1e6
KEY_ENV = "DVA_ASR_CLOUD_KEY"


class CloudAsrUnavailable(RuntimeError):
    """Cloud ASR could not complete (already retried or non-retryable)."""


@dataclass(frozen=True)
class CloudAsrConfig:
    model: str = DEFAULT_MODEL
    ws_url: str = DEFAULT_WS_URL
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_retries: int = DEFAULT_MAX_RETRIES
    chunk_bytes: int = DEFAULT_CHUNK_BYTES

    def __post_init__(self) -> None:
        if self.timeout_seconds <= 0:
            raise ValueError("DVA_ASR_CLOUD_TIMEOUT_SECONDS must be positive")
        if not 0 <= self.max_retries <= 5:
            raise ValueError("DVA_ASR_CLOUD_MAX_RETRIES must be in 0..5")
        if not 1024 <= self.chunk_bytes <= 65536:
            raise ValueError("DVA_ASR_CLOUD_CHUNK_BYTES must be in 1024..65536")

    @classmethod
    def from_environment(cls) -> "CloudAsrConfig":
        return cls(
            model=(os.environ.get("DVA_ASR_CLOUD_MODEL") or DEFAULT_MODEL).strip(),
            ws_url=(os.environ.get("DVA_ASR_CLOUD_WS_URL") or DEFAULT_WS_URL).strip(),
            timeout_seconds=_float_env("DVA_ASR_CLOUD_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS),
            max_retries=_int_env("DVA_ASR_CLOUD_MAX_RETRIES", DEFAULT_MAX_RETRIES),
            chunk_bytes=_int_env("DVA_ASR_CLOUD_CHUNK_BYTES", DEFAULT_CHUNK_BYTES),
        )


@dataclass(frozen=True)
class CloudAsrResult:
    transcript: Transcript
    usage_seconds: float


def asr_provider_from_environment() -> str:
    provider = (os.environ.get("DVA_ASR_PROVIDER") or "local").strip().lower()
    if provider not in ("local", "cloud"):
        raise ValueError("DVA_ASR_PROVIDER must be 'local' or 'cloud'")
    return provider


def fallback_local_enabled() -> bool:
    raw = (os.environ.get("DVA_ASR_CLOUD_FALLBACK_LOCAL") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def asr_cost_microunits_per_minute() -> int:
    """Cost ledger unit price; cloud defaults to the published qwen3-asr price."""
    raw = (os.environ.get("DVA_ASR_COST_MICROUNITS_PER_MINUTE") or "").strip()
    if raw:
        value = int(raw)
        if value < 0:
            raise ValueError("DVA_ASR_COST_MICROUNITS_PER_MINUTE must be non-negative")
        return value
    return CLOUD_ASR_COST_MICROUNITS_PER_MINUTE if asr_provider_from_environment() == "cloud" else 0


def _int_env(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    return int(raw)


def _float_env(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    return float(raw)


def _read_pcm(wav: Path) -> bytes:
    with wave.open(str(wav), "rb") as handle:
        if handle.getsampwidth() != 2 or handle.getnchannels() != 1:
            raise CloudAsrUnavailable("cloud ASR requires 16-bit mono PCM wav")
        if handle.getframerate() != 16000:
            raise CloudAsrUnavailable("cloud ASR requires 16 kHz sample rate")
        return handle.readframes(handle.getnframes())


def _run_task(model: str, task_id: str) -> dict:
    return {
        "header": {"action": "run-task", "task_id": task_id, "streaming": "duplex"},
        "payload": {
            "task_group": "audio",
            "task": "asr",
            "function": "recognition",
            "model": model,
            "parameters": {
                "format": "pcm",
                "sample_rate": 16000,
                "disfluency_removal_enabled": False,
                "semantic_punctuation_enabled": False,
                "punctuation_prediction_enabled": True,
                "inverse_text_normalization_enabled": True,
            },
            "input": {},
        },
    }


def transcribe_cloud(wav: Path, *, config: CloudAsrConfig, api_key: str) -> CloudAsrResult:
    """Transcribe one 16 kHz mono wav; retries transient failures."""
    if not api_key:
        raise CloudAsrUnavailable("cloud ASR key missing")
    pcm = _read_pcm(wav)
    audio_seconds = len(pcm) / 32_000.0
    last_error: Exception | None = None
    for attempt in range(config.max_retries + 1):
        try:
            return _run_once(pcm, audio_seconds=audio_seconds, config=config, api_key=api_key)
        except Exception as exc:  # noqa: BLE001 - retried, then wrapped
            last_error = exc
            if attempt < config.max_retries:
                time.sleep(0.5 * (attempt + 1))
    raise CloudAsrUnavailable("cloud ASR failed after retries") from last_error


def _run_once(
    pcm: bytes, *, audio_seconds: float, config: CloudAsrConfig, api_key: str
) -> CloudAsrResult:
    from websockets.sync.client import connect

    task_id = str(uuid.uuid4())
    # Long recordings need more than the base timeout; cap at the media child's
    # own 1800 s wall limit so a stuck task never outlives the extractor timeout.
    budget = min(1800.0, max(config.timeout_seconds, audio_seconds * 0.3 + 30.0))
    deadline = time.monotonic() + budget
    sentences: list[tuple[float, float, str]] = []
    usage_seconds = 0.0

    with connect(
        config.ws_url,
        additional_headers={"Authorization": f"Bearer {api_key}"},
        open_timeout=min(config.timeout_seconds, 15.0),
        close_timeout=5.0,
    ) as ws:
        ws.send(json.dumps(_run_task(config.model, task_id)))
        while True:
            event = _recv_event(ws, deadline)
            name = str(event.get("header", {}).get("event") or "")
            if name == "task-started":
                break
            if name == "task-failed":
                raise CloudAsrUnavailable("cloud ASR task failed")

        for offset in range(0, len(pcm), config.chunk_bytes):
            if time.monotonic() > deadline:
                raise CloudAsrUnavailable("cloud ASR send timed out")
            ws.send(pcm[offset:offset + config.chunk_bytes])
            time.sleep(0.002)

        ws.send(json.dumps({
            "header": {"action": "finish-task", "task_id": task_id, "streaming": "duplex"},
            "payload": {"input": {}},
        }))

        while True:
            event = _recv_event(ws, deadline)
            name = str(event.get("header", {}).get("event") or "")
            if name == "task-failed":
                raise CloudAsrUnavailable("cloud ASR task failed")
            if name == "task-finished":
                break
            if name != "result-generated":
                continue
            payload = event.get("payload") or {}
            output = payload.get("output") or {}
            # Paraformer reports usage.duration at payload level; keep the
            # output.usage fallback for protocol variants.
            usage = payload.get("usage") or output.get("usage") or {}
            if isinstance(usage, dict) and usage.get("duration"):
                usage_seconds = float(usage["duration"])
            sentence = output.get("sentence") or {}
            if not isinstance(sentence, dict) or sentence.get("heartbeat"):
                continue
            if not sentence.get("sentence_end"):
                continue
            text = str(sentence.get("text") or "").strip()
            if not text:
                continue
            begin_ms = float(sentence.get("begin_time") or 0) / 1000.0
            end_value = sentence.get("end_time")
            end = float(end_value) / 1000.0 if end_value is not None else begin_ms + 1.0
            sentences.append((begin_ms, max(end, begin_ms), text))

    sentences.sort(key=lambda item: item[0])
    segments = [Segment(start=start, end=end, text=text) for start, end, text in sentences]
    full_text = "".join(segment.text for segment in segments)
    transcript = Transcript(
        aweme_id="", source="asr", lang="zh", full_text=full_text, segments=segments,
        quality_warning=False,
    )
    return CloudAsrResult(transcript=transcript, usage_seconds=usage_seconds)


def _recv_event(ws, deadline: float) -> dict:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CloudAsrUnavailable("cloud ASR receive timed out")
    raw = ws.recv(timeout=remaining)
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CloudAsrUnavailable("cloud ASR returned malformed event") from exc
