"""Offline contract tests for the cloud ASR provider (no network calls)."""

from __future__ import annotations

import json
import wave
from pathlib import Path

import pytest

from dva.extract.asr_cloud import (
    CLOUD_ASR_COST_MICROUNITS_PER_MINUTE,
    CloudAsrConfig,
    CloudAsrUnavailable,
    asr_cost_microunits_per_minute,
    asr_provider_from_environment,
    fallback_local_enabled,
    transcribe_cloud,
)


def make_wav(path: Path, *, seconds: float = 1.0, rate: int = 16000) -> Path:
    frames = int(seconds * rate)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b"\x00\x00" * frames)
    return path


def event(name: str, **extra) -> str:
    return json.dumps({"header": {"event": name, "task_id": "t"}, "payload": extra})


class FakeWebSocket:
    def __init__(self, events: list[str]) -> None:
        self.events = list(events)
        self.sent: list[object] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def send(self, data) -> None:
        self.sent.append(data)

    def recv(self, timeout=None) -> str:
        if not self.events:
            raise TimeoutError("no more events")
        return self.events.pop(0)


def server_events() -> list[str]:
    return [
        event("task-started"),
        event("result-generated", output={
            "sentence": {"begin_time": 0, "end_time": 500, "text": "中间", "sentence_end": False},
        }),
        event("result-generated", output={
            "sentence": {
                "begin_time": 170, "end_time": 900, "text": "第一句。",
                "sentence_end": True, "heartbeat": False,
            },
        }, usage={"duration": 1}),
        event("result-generated", output={
            "sentence": {"begin_time": 0, "end_time": 0, "text": "", "heartbeat": True},
        }),
        event("result-generated", output={
            "sentence": {
                "begin_time": 1000, "end_time": 1800, "text": "第二句。",
                "sentence_end": True, "heartbeat": False,
            },
        }, usage={"duration": 2}),
        event("task-finished"),
    ]


def test_provider_and_cost_configuration(monkeypatch) -> None:
    monkeypatch.delenv("DVA_ASR_PROVIDER", raising=False)
    monkeypatch.delenv("DVA_ASR_COST_MICROUNITS_PER_MINUTE", raising=False)
    assert asr_provider_from_environment() == "local"
    assert asr_cost_microunits_per_minute() == 0

    monkeypatch.setenv("DVA_ASR_PROVIDER", "cloud")
    assert asr_provider_from_environment() == "cloud"
    assert asr_cost_microunits_per_minute() == CLOUD_ASR_COST_MICROUNITS_PER_MINUTE
    assert CLOUD_ASR_COST_MICROUNITS_PER_MINUTE == 13_200

    monkeypatch.setenv("DVA_ASR_COST_MICROUNITS_PER_MINUTE", "5000")
    assert asr_cost_microunits_per_minute() == 5000
    monkeypatch.setenv("DVA_ASR_COST_MICROUNITS_PER_MINUTE", "-1")
    with pytest.raises(ValueError, match="non-negative"):
        asr_cost_microunits_per_minute()

    monkeypatch.setenv("DVA_ASR_PROVIDER", "telepathy")
    with pytest.raises(ValueError, match="DVA_ASR_PROVIDER"):
        asr_provider_from_environment()


def test_cloud_config_validation_and_defaults(monkeypatch) -> None:
    for name in ("DVA_ASR_CLOUD_MODEL", "DVA_ASR_CLOUD_WS_URL",
                 "DVA_ASR_CLOUD_TIMEOUT_SECONDS", "DVA_ASR_CLOUD_MAX_RETRIES",
                 "DVA_ASR_CLOUD_CHUNK_BYTES"):
        monkeypatch.delenv(name, raising=False)
    config = CloudAsrConfig.from_environment()
    assert config.model == "paraformer-realtime-v2"
    assert config.ws_url.startswith("wss://")
    assert config.timeout_seconds == 120.0
    assert config.max_retries == 2
    assert config.chunk_bytes == 6400

    with pytest.raises(ValueError, match="TIMEOUT"):
        CloudAsrConfig(timeout_seconds=0)
    with pytest.raises(ValueError, match="RETRIES"):
        CloudAsrConfig(max_retries=9)


def test_fallback_flag(monkeypatch) -> None:
    monkeypatch.delenv("DVA_ASR_CLOUD_FALLBACK_LOCAL", raising=False)
    assert fallback_local_enabled() is True
    monkeypatch.setenv("DVA_ASR_CLOUD_FALLBACK_LOCAL", "0")
    assert fallback_local_enabled() is False


def test_transcribe_cloud_parses_sentences_and_usage(tmp_path, monkeypatch) -> None:
    import websockets.sync.client as ws_client

    wav = make_wav(tmp_path / "a.wav")
    fake = FakeWebSocket(server_events())
    monkeypatch.setattr(ws_client, "connect", lambda *args, **kwargs: fake)
    monkeypatch.setattr("dva.extract.asr_cloud.time.sleep", lambda *_: None)

    result = transcribe_cloud(wav, config=CloudAsrConfig(), api_key="test-key")
    assert result.transcript.full_text == "第一句。第二句。"
    assert [(s.start, s.end, s.text) for s in result.transcript.segments] == [
        (0.17, 0.9, "第一句。"),
        (1.0, 1.8, "第二句。"),
    ]
    assert result.usage_seconds == 2
    sent = fake.sent
    assert isinstance(sent[0], str) and json.loads(sent[0])["header"]["action"] == "run-task"
    assert any(isinstance(item, bytes) for item in sent)
    assert json.loads(sent[-1])["header"]["action"] == "finish-task"


def test_transcribe_cloud_retries_then_succeeds(tmp_path, monkeypatch) -> None:
    import websockets.sync.client as ws_client

    wav = make_wav(tmp_path / "b.wav")
    calls = {"count": 0}

    def flaky_connect(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise OSError("connection reset")
        return FakeWebSocket(server_events())

    monkeypatch.setattr(ws_client, "connect", flaky_connect)
    monkeypatch.setattr("dva.extract.asr_cloud.time.sleep", lambda *_: None)
    result = transcribe_cloud(wav, config=CloudAsrConfig(max_retries=1), api_key="test-key")
    assert result.transcript.full_text
    assert calls["count"] == 2


def test_transcribe_cloud_fails_after_retries(tmp_path, monkeypatch) -> None:
    import websockets.sync.client as ws_client

    wav = make_wav(tmp_path / "c.wav")

    def always_fail(*args, **kwargs):
        raise OSError("unreachable")

    monkeypatch.setattr(ws_client, "connect", always_fail)
    monkeypatch.setattr("dva.extract.asr_cloud.time.sleep", lambda *_: None)
    with pytest.raises(CloudAsrUnavailable):
        transcribe_cloud(wav, config=CloudAsrConfig(max_retries=1), api_key="test-key")


def test_transcribe_cloud_rejects_wrong_audio_format(tmp_path, monkeypatch) -> None:
    import websockets.sync.client as ws_client

    wav = make_wav(tmp_path / "8k.wav", rate=8000)
    monkeypatch.setattr(ws_client, "connect", lambda *a, **k: FakeWebSocket(server_events()))
    with pytest.raises(CloudAsrUnavailable, match="16 kHz"):
        transcribe_cloud(wav, config=CloudAsrConfig(), api_key="test-key")
