"""Cloud ASR provider (DashScope Paraformer realtime) with sentence timestamps.

Selected with ``VIDNOTE_ASR_PROVIDER=cloud``. The media child keeps its resource
limits; only the ASR step changes, OCR stays local. The API key is injected by
the parent worker as ``VIDNOTE_ASR_CLOUD_KEY`` (never logged, never written to disk).

Protocol: WebSocket duplex run-task -> task-started -> binary PCM frames ->
finish-task -> result-generated(task-finished). See
https://help.aliyun.com/zh/model-studio/ws-paraformer-real-time-service

Duplex note: the server emits many intermediate result events while audio is
still being sent. A *dedicated reader thread* drains them, so the websockets
receive queue can never fill (which would stop the background socket reader and
deadlock the sender), and a ``task-failed`` event aborts sending immediately.
"""
from __future__ import annotations

import json
import os
import queue
import threading
import time
import uuid
import wave
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from vidnote.models import Segment, Transcript

DEFAULT_WS_URL = "wss://dashscope.aliyuncs.com/api-ws/v1/inference"
DEFAULT_MODEL = "paraformer-realtime-v2"
DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_CHUNK_BYTES = 6400  # 200 ms of 16 kHz / 16-bit mono
CLOUD_ASR_COST_MICROUNITS_PER_MINUTE = 13_200  # ¥0.00022/s × 60 s × 1e6
KEY_ENV = "VIDNOTE_ASR_CLOUD_KEY"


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
            raise ValueError("VIDNOTE_ASR_CLOUD_TIMEOUT_SECONDS must be positive")
        if not 0 <= self.max_retries <= 5:
            raise ValueError("VIDNOTE_ASR_CLOUD_MAX_RETRIES must be in 0..5")
        if not 1024 <= self.chunk_bytes <= 65536:
            raise ValueError("VIDNOTE_ASR_CLOUD_CHUNK_BYTES must be in 1024..65536")
        if not self.model:
            raise ValueError("VIDNOTE_ASR_CLOUD_MODEL must not be empty")
        parts = urlsplit(self.ws_url)
        if parts.scheme not in ("wss", "ws") or not parts.hostname:
            raise ValueError("VIDNOTE_ASR_CLOUD_WS_URL must be ws(s)://host/path")
        if parts.username is not None or parts.password is not None:
            raise ValueError("VIDNOTE_ASR_CLOUD_WS_URL must not contain credentials")
        if parts.scheme == "ws" and parts.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("VIDNOTE_ASR_CLOUD_WS_URL must use wss:// outside loopback")

    @classmethod
    def from_environment(cls) -> "CloudAsrConfig":
        return cls(
            model=(os.environ.get("VIDNOTE_ASR_CLOUD_MODEL") or DEFAULT_MODEL).strip(),
            ws_url=(os.environ.get("VIDNOTE_ASR_CLOUD_WS_URL") or DEFAULT_WS_URL).strip(),
            timeout_seconds=_float_env("VIDNOTE_ASR_CLOUD_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS),
            max_retries=_int_env("VIDNOTE_ASR_CLOUD_MAX_RETRIES", DEFAULT_MAX_RETRIES),
            chunk_bytes=_int_env("VIDNOTE_ASR_CLOUD_CHUNK_BYTES", DEFAULT_CHUNK_BYTES),
        )


@dataclass(frozen=True)
class CloudAsrResult:
    transcript: Transcript
    usage_seconds: float


@dataclass
class _Collector:
    sentences: list[tuple[float, float, str]]
    usage_seconds: float = 0.0
    finished: bool = False

    def consume(self, event: dict) -> None:
        name = _event_name(event)
        if name == "task-failed":
            raise CloudAsrUnavailable("cloud ASR task failed")
        if name == "task-finished":
            self.finished = True
            return
        if name != "result-generated":
            return
        payload = event.get("payload") or {}
        output = payload.get("output") or {}
        # Paraformer reports usage.duration at payload level; keep the
        # output.usage fallback for protocol variants.
        usage = payload.get("usage") or output.get("usage") or {}
        if isinstance(usage, dict) and usage.get("duration"):
            self.usage_seconds = float(usage["duration"])
        sentence = output.get("sentence") or {}
        if not isinstance(sentence, dict) or sentence.get("heartbeat"):
            return
        if not sentence.get("sentence_end"):
            return
        text = str(sentence.get("text") or "").strip()
        if not text:
            return
        begin_ms = float(sentence.get("begin_time") or 0) / 1000.0
        end_value = sentence.get("end_time")
        end = float(end_value) / 1000.0 if end_value is not None else begin_ms + 1.0
        self.sentences.append((begin_ms, max(end, begin_ms), text))


def asr_provider_from_environment() -> str:
    provider = (os.environ.get("VIDNOTE_ASR_PROVIDER") or "local").strip().lower()
    if provider not in ("local", "cloud"):
        raise ValueError("VIDNOTE_ASR_PROVIDER must be 'local' or 'cloud'")
    return provider


def fallback_local_enabled() -> bool:
    raw = (os.environ.get("VIDNOTE_ASR_CLOUD_FALLBACK_LOCAL") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _truthy(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in ("1", "true", "yes", "on")


def _is_aliyun_endpoint(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return host == "aliyuncs.com" or host.endswith(".aliyuncs.com")


def llm_key_reusable_for_cloud_asr() -> bool:
    """Whether the platform LLM key may be sent to the cloud ASR endpoint.

    Cross-provider reuse is refused by default (a DeepSeek key must never be
    sent to Aliyun). It is allowed only for same-family endpoints or when the
    operator explicitly opts in with VIDNOTE_ASR_CLOUD_ALLOW_LLM_KEY=1.
    """
    if _truthy("VIDNOTE_ASR_CLOUD_ALLOW_LLM_KEY"):
        return True
    ws_url = (os.environ.get("VIDNOTE_ASR_CLOUD_WS_URL") or DEFAULT_WS_URL).strip()
    base_url = (os.environ.get("VIDNOTE_LLM_BASE_URL") or "").strip()
    return _is_aliyun_endpoint(ws_url) and _is_aliyun_endpoint(base_url)


def asr_cost_microunits_per_minute() -> int:
    """Cost ledger unit price; cloud defaults to the published qwen3-asr price."""
    raw = (os.environ.get("VIDNOTE_ASR_COST_MICROUNITS_PER_MINUTE") or "").strip()
    if raw:
        value = int(raw)
        if value < 0:
            raise ValueError("VIDNOTE_ASR_COST_MICROUNITS_PER_MINUTE must be non-negative")
        return value
    return CLOUD_ASR_COST_MICROUNITS_PER_MINUTE if asr_provider_from_environment() == "cloud" else 0


def asr_cost_microunits(*, provider: str, audio_seconds: float) -> int:
    """Recorded ASR cost for one settled job: local CPU is 0, cloud is metered."""
    if provider != "cloud" or audio_seconds <= 0:
        return 0
    return int(round(audio_seconds / 60.0 * asr_cost_microunits_per_minute()))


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
    events: queue.Queue = queue.Queue()
    reader_done = threading.Event()
    collector = _Collector(sentences=[])
    reader: threading.Thread | None = None

    def _read_loop(ws) -> None:
        try:
            while True:
                try:
                    raw = ws.recv(timeout=0.5)
                except TimeoutError:
                    continue
                event = _parse_event(raw)
                events.put(event)
                if _event_name(event) in ("task-finished", "task-failed"):
                    return
        except BaseException as exc:  # noqa: BLE001 - surfaced to the sender
            events.put(exc)
        finally:
            reader_done.set()

    try:
        with connect(
            config.ws_url,
            additional_headers={"Authorization": f"Bearer {api_key}"},
            open_timeout=min(config.timeout_seconds, 15.0),
            close_timeout=5.0,
            # Extra receive buffer; the reader thread drains it continuously.
            max_queue=64,
        ) as ws:
            ws.send(json.dumps(_run_task(config.model, task_id)))
            reader = threading.Thread(target=_read_loop, args=(ws,), daemon=True)
            reader.start()

            while True:
                event = _next_event(events, deadline)
                if _event_name(event) == "task-started":
                    break
                collector.consume(event)

            for offset in range(0, len(pcm), config.chunk_bytes):
                _drain_events(events, collector)
                if collector.finished:
                    break
                if reader_done.is_set() and events.empty():
                    raise CloudAsrUnavailable("cloud ASR connection closed before finish")
                if time.monotonic() > deadline:
                    raise CloudAsrUnavailable("cloud ASR send timed out")
                ws.send(pcm[offset:offset + config.chunk_bytes])
                time.sleep(0.002)

            if not collector.finished:
                ws.send(json.dumps({
                    "header": {"action": "finish-task", "task_id": task_id, "streaming": "duplex"},
                    "payload": {"input": {}},
                }))
                while not collector.finished:
                    collector.consume(_next_event(events, deadline))
    finally:
        if reader is not None:
            reader.join(timeout=2.0)

    sentences = sorted(collector.sentences, key=lambda item: item[0])
    segments = [Segment(start=start, end=end, text=text) for start, end, text in sentences]
    full_text = "".join(segment.text for segment in segments)
    transcript = Transcript(
        aweme_id="", source="asr", lang="zh", full_text=full_text, segments=segments,
        quality_warning=False,
    )
    return CloudAsrResult(transcript=transcript, usage_seconds=collector.usage_seconds)


def _event_name(event: dict) -> str:
    return str((event.get("header") or {}).get("event") or "")


def _parse_event(raw) -> dict:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CloudAsrUnavailable("cloud ASR returned malformed event") from exc


def _next_event(events: "queue.Queue", deadline: float) -> dict:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CloudAsrUnavailable("cloud ASR receive timed out")
    try:
        item = events.get(timeout=remaining)
    except queue.Empty as exc:
        raise CloudAsrUnavailable("cloud ASR receive timed out") from exc
    if isinstance(item, BaseException):
        raise CloudAsrUnavailable("cloud ASR connection failed") from item
    return item


def _drain_events(events: "queue.Queue", collector: _Collector) -> None:
    while True:
        try:
            item = events.get_nowait()
        except queue.Empty:
            return
        if isinstance(item, BaseException):
            raise CloudAsrUnavailable("cloud ASR connection failed") from item
        collector.consume(item)
