"""Unit tests: extract metadata plumbing and ASR cost settlement."""
from __future__ import annotations

from vidnote.application.uploads import UploadPipeline
from vidnote.worker import QuotaSettlingStore


class FakeArtifacts:
    def __init__(self) -> None:
        self.saved = None

    def has_extraction(self, job):
        return False

    def media(self, job):
        return {"object_key": "w/j/m.mp4"}

    def save_extraction(self, job, data):
        self.saved = data


class FakeContext:
    def __init__(self) -> None:
        self.job = {"id": "j1", "workspace_id": "w1"}
        self.progress = {}
        self.pulses = 0

    def check_cancelled(self) -> None:
        return None

    def pulse(self, **kwargs) -> None:
        self.pulses += 1


def test_extract_persists_provider_and_usage_metadata() -> None:
    artifacts = FakeArtifacts()

    def extractor(job, media, ctx):
        return {
            "full_text": "第一句。", "segments": [],
            "ocr": [], "duration_seconds": 60,
            "asr_provider": "cloud", "asr_usage_seconds": 30.5,
        }

    pipeline = UploadPipeline(artifacts, extractor, lambda: None, model="m")
    ctx = FakeContext()
    pipeline.extract(ctx)

    assert ctx.progress["asr_provider"] == "cloud"
    assert ctx.progress["asr_usage_seconds"] == 30.5
    assert ctx.progress["media_seconds"] == 60
    assert ctx.pulses >= 1  # persisted before returning for crash safety
    assert artifacts.saved is not None


class FakeStore:
    def __init__(self, progress):
        self.progress = progress
        self.row = {"id": "j1", "workspace_id": "w1", "attempts": 1, "progress": progress}

    def claim_next(self, **kwargs):
        return dict(self.row)

    def heartbeat(self, **kwargs):
        return dict(self.row)

    def finish(self, **kwargs):
        return dict(self.row)

    def get_owned(self, **kwargs):
        return dict(self.row)


class FakeQuota:
    def __init__(self) -> None:
        self.calls = []

    def settle_job(self, **kwargs):
        self.calls.append(kwargs)


def _settle(progress, provider_env, monkeypatch):
    monkeypatch.setenv("VIDNOTE_ASR_PROVIDER", provider_env)
    monkeypatch.delenv("VIDNOTE_ASR_COST_MICROUNITS_PER_MINUTE", raising=False)
    quota = FakeQuota()
    store = QuotaSettlingStore(FakeStore(progress), quota)
    store.claim_next()
    store.finish(job_id="j1", attempt=1, status="succeeded")
    assert len(quota.calls) == 1
    return quota.calls[0]


def test_cloud_settlement_records_real_cost(monkeypatch) -> None:
    call = _settle(
        {"media_seconds": 90, "asr_provider": "cloud", "asr_usage_seconds": 60},
        "cloud", monkeypatch,
    )
    assert call["provider"] == "cloud"
    assert call["amount_microunits"] == 13_200  # 60 s × 13,200/min


def test_local_fallback_settlement_is_free(monkeypatch) -> None:
    call = _settle(
        {"media_seconds": 90, "asr_provider": "local", "asr_usage_seconds": None},
        "cloud", monkeypatch,
    )
    assert call["provider"] == "local"
    assert call["amount_microunits"] == 0
