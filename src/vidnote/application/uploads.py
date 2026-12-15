"""Private single-video analysis using injected media and storage adapters."""
from __future__ import annotations

from dataclasses import asdict

from vidnote.application.jobs import RetryableJobError
from vidnote.domain.knowledge import extract_points_for_video, render_manual
from vidnote.domain.provenance import triage_points
from vidnote.models import OcrFrame, Transcript


class UploadPipeline:
    def __init__(self, artifacts, extractor, llm_factory, *, model: str, usage_hook=None):
        self.artifacts, self.extractor = artifacts, extractor
        self.llm_factory, self.model = llm_factory, model
        # Hosted: returns a per-call sink bound to the current job's ledger row.
        self.usage_hook = usage_hook

    def stages(self):
        return [("extract", self.extract), ("knowledge", self.knowledge)]

    def extract(self, ctx):
        if self.artifacts.has_extraction(ctx.job):
            return
        media = self.artifacts.media(ctx.job)
        raw = self.extractor(ctx.job, media, ctx)
        transcript = Transcript(aweme_id=ctx.job["id"], source="asr",
                                full_text=raw["full_text"], segments=raw["segments"])
        ocr = [OcrFrame.model_validate(o) for o in raw["ocr"]]
        ctx.check_cancelled()
        asr_provider = str(raw.get("asr_provider") or "local")
        usage = raw.get("asr_usage_seconds")
        asr_usage_seconds = float(usage) if isinstance(usage, (int, float)) and usage > 0 else None
        self.artifacts.save_extraction(ctx.job, {
            "full_text": transcript.full_text, "segments": [s.model_dump() for s in transcript.segments],
            "ocr": [o.model_dump() for o in ocr],
        })
        # Persist the provider actually used (cloud vs local fallback) so quota
        # settlement can record real ASR cost instead of assuming the configured
        # provider. Pulse happens after the stage returns.
        ctx.progress["asr_provider"] = asr_provider
        if asr_usage_seconds is not None:
            ctx.progress["asr_usage_seconds"] = asr_usage_seconds
        # Media duration feeds quota settlement; 0 keeps the reservation untouched.
        media_seconds = int(raw.get("duration_seconds") or 0)
        if media_seconds > 0:
            ctx.progress["media_seconds"] = media_seconds
        # Persist before returning: a crash after artifact save must not lose the
        # provider actually used (settlement would otherwise under/over-bill).
        ctx.pulse()

    def knowledge(self, ctx):
        if self.artifacts.has_knowledge(ctx.job):
            return
        data = self.artifacts.extraction(ctx.job)
        client = self.llm_factory()
        if self.usage_hook is not None:
            client.usage_sink = self.usage_hook(ctx.job)
        status, points, _ = extract_points_for_video(
            client, {"aweme_id": ctx.job["id"], "description": "", "hashtags": []},
            data["full_text"], [OcrFrame.model_validate(o) for o in data["ocr"]],
            sec_uid=ctx.job["id"], model_identity={"model": self.model},
        )
        if status == "degraded":
            raise RetryableJobError("invalid structured output")
        if status == "refused":
            raise ValueError("model refused content")
        verified = triage_points(points, data["full_text"], data["segments"], aweme_id=ctx.job["id"])
        rendered = [{**asdict(p), "id": str(i), "source_label": "V1"}
                    for i, p in enumerate(verified) if p.status == "active"]
        markdown = render_manual(rendered, None)
        ctx.check_cancelled()
        self.artifacts.save_knowledge(ctx.job, verified, markdown=markdown, model=self.model)


class UrlPipeline(UploadPipeline):
    """3-stage pipeline for public video URLs: fetch -> extract -> knowledge."""

    def __init__(self, artifacts, fetcher, extractor, llm_factory, *, model: str, usage_hook=None):
        super().__init__(artifacts, extractor, llm_factory, model=model, usage_hook=usage_hook)
        self.fetcher = fetcher

    def stages(self):
        return [("fetch", self.fetch), ("extract", self.extract), ("knowledge", self.knowledge)]

    def fetch(self, ctx):
        if self.artifacts.has_extraction(ctx.job) or self.artifacts.has_media(ctx.job):
            return
        source_url = str((ctx.job.get("progress") or {}).get("source_url") or "").strip()
        if not source_url:
            raise ValueError("missing source_url for url job")
        fetched_title = self.fetcher(ctx.job, source_url, ctx)
        ctx.check_cancelled()
        if fetched_title:
            ctx.progress["title"] = str(fetched_title).strip()[:160]
            ctx.pulse()
