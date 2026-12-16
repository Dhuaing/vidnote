"""Independent self-hosted worker: python -m vidnote.worker [--check | --once]."""
from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path
import signal
import threading

from sqlalchemy import inspect, text
from sqlalchemy.engine import make_url

from vidnote.abuse import abuse_from_environment
from vidnote.adapters.db import JobRepository, make_postgres_engine, metadata
from vidnote.adapters.db.job_artifacts import UploadArtifacts
from vidnote.adapters.media.local_upload import LocalUploadExtractor
from vidnote.adapters.media.private_store import PrivateMediaStore
from vidnote.application.jobs import JobWorker
from vidnote.application.uploads import UploadPipeline, UrlPipeline
from vidnote.config import load_config, read_secret, resolve_database_url
from vidnote.extract.asr_cloud import (
    CloudAsrConfig,
    asr_cost_microunits,
    asr_provider_from_environment,
    fallback_local_enabled,
    llm_key_reusable_for_cloud_asr,
)
from vidnote.extract.url_ingest import (
    download_video_url,
    resolve_cookies_file,
    url_ingest_policy_from_environment,
)
from vidnote.quota import QuotaService, quota_from_environment
from vidnote.usage import UsageLedgerService, usage_from_environment

log = logging.getLogger(__name__)


def build_worker(engine, *, config_root: Path, media_root: Path, data_root: Path | None = None):
    cfg = load_config(config_root)
    artifacts = UploadArtifacts(engine)
    provider = asr_provider_from_environment()
    if provider == "cloud":
        CloudAsrConfig.from_environment()  # fail fast on invalid cloud settings
        has_asr_key = bool(read_secret("VIDNOTE_ASR_CLOUD_KEY")) or (
            llm_key_reusable_for_cloud_asr() and bool(read_secret("VIDNOTE_LLM_KEY"))
        )
        if not has_asr_key:
            if not fallback_local_enabled():
                raise RuntimeError(
                    "cloud ASR requires VIDNOTE_ASR_CLOUD_KEY(_FILE) or an allowed VIDNOTE_LLM_KEY"
                )
            log.warning("CLOUD_ASR_KEY_MISSING → every job will fall back to local ASR")
    log.info("WORKER_ASR_PROVIDER=%s", provider)

    def client():
        from vidnote.nlp.client import LLMClient
        c = LLMClient(cfg, mode="json_object")
        c.o = c.o.with_options(timeout=60, max_retries=0)
        return c

    # Existing legacy clients can log provider responses. Only emit fixed worker
    # codes here; hosted usage/provider handling is a later adapter task.
    for name in ("vidnote.llm", "vidnote.domain.knowledge", "vidnote.domain.provenance", "httpx", "httpcore", "openai"):
        logging.getLogger(name).disabled = True
    usage = usage_from_environment(engine)

    def guarded_client():
        if usage is not None:
            usage.ensure_budget()
        return client()

    def usage_hook(job):
        if usage is None:
            return None

        def sink(record: dict) -> None:
            usage.record_llm(
                workspace_id=job["workspace_id"], job_id=job["id"],
                provider=cfg.llm_base_url or "platform",
                model=str(record.get("model") or cfg.llm_model),
                purpose=str(record.get("purpose") or "video"), record=record,
            )

        return sink

    extractor = LocalUploadExtractor(media_root, config_root)
    pipeline = UploadPipeline(
        artifacts, extractor, guarded_client,
        model=cfg.llm_model, usage_hook=usage_hook if usage is not None else None)
    store_media = PrivateMediaStore(media_root)
    url_policy = url_ingest_policy_from_environment()
    resolved_data_root = (data_root or (config_root / "data")).resolve()
    hosted_mode = os.environ.get("VIDNOTE_HOSTED_ACCOUNTS", "").strip().lower() in ("1", "true", "yes", "on")

    def url_fetcher(job, source_url: str, ctx) -> str:
        import tempfile
        from uuid import UUID

        work_dir = media_root.resolve() / ".work" / str(UUID(job["workspace_id"])) / str(UUID(job["id"]))
        work_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        cookies_path, _ = resolve_cookies_file(
            data_root=resolved_data_root,
            allow_managed=(not hosted_mode),
        )
        with tempfile.TemporaryDirectory(prefix="fetch-", dir=work_dir) as folder:
            downloaded = download_video_url(
                source_url,
                Path(folder),
                max_bytes=url_policy.max_download_bytes,
                max_duration=url_policy.max_duration_seconds,
                timeout=url_policy.download_timeout_seconds,
                cancel_check=ctx.check_cancelled,
                cookies_file=cookies_path,
            )
            artifacts.register_media(
                job,
                downloaded.path,
                store=store_media,
                extension="mp4",
                mime="video/mp4",
                size=downloaded.size_bytes,
            )
            return downloaded.title

    url_pipeline = UrlPipeline(
        artifacts, url_fetcher, extractor, guarded_client,
        model=cfg.llm_model, usage_hook=usage_hook if usage is not None else None)
    store = JobRepository(engine)
    quota = quota_from_environment(engine)
    if quota is not None:
        store = QuotaSettlingStore(store, quota)  # type: ignore[assignment]
    store = PauseAwareStore(store, abuse_from_environment(engine))  # type: ignore[assignment]
    pipelines = {"upload": pipeline.stages()}
    if url_policy.enabled:
        pipelines["url"] = url_pipeline.stages()
    return JobWorker(store, authorize=artifacts.authorize, pipelines=pipelines)


class QuotaSettlingStore:
    """Delegates to JobRepository and settles the media reservation on terminal states."""

    def __init__(self, store: JobRepository, quota: QuotaService) -> None:
        self._store, self._quota = store, quota
        self._claimed: dict | None = None

    def claim_next(self, **kwargs):
        self._claimed = self._store.claim_next(**kwargs)
        exhausted = getattr(self._store, "pop_last_exhausted", lambda: None)()
        if exhausted is not None:
            try:
                self._quota.release(
                    workspace_id=exhausted["workspace_id"],
                    job_id=exhausted["id"],
                )
            except Exception:
                log.warning("QUOTA_SETTLEMENT_PENDING job=%s", exhausted["id"])
        return self._claimed

    def heartbeat(self, **kwargs):
        return self._store.heartbeat(**kwargs)

    def finish(self, **kwargs):
        row = self._store.finish(**kwargs)
        job = self._claimed
        self._claimed = None
        if row is None or job is None:
            return row
        final_status = str(row.get("status") or kwargs["status"])
        try:
            fresh = self._store.get_owned(
                workspace_id=job["workspace_id"], job_id=job["id"]
            ) or job
            progress = fresh.get("progress") or {}
            media_seconds = int(progress.get("media_seconds") or 0)
            provider = str(progress.get("asr_provider") or "local")
            usage = progress.get("asr_usage_seconds")
            billed_seconds = (
                float(usage) if isinstance(usage, (int, float)) and usage > 0 else media_seconds
            )
            self._quota.settle_job(
                workspace_id=job["workspace_id"], job_id=job["id"],
                status=final_status, media_seconds=media_seconds,
                provider=provider,
                amount_microunits=asr_cost_microunits(
                    provider=provider, audio_seconds=billed_seconds
                ),
            )
        except Exception:
            # A pending settlement must never turn a finished job into a failure.
            log.warning("QUOTA_SETTLEMENT_PENDING job=%s", job["id"])
        return row


class PauseAwareStore:
    """Stops claiming new jobs while the hosted submissions switch is on.

    Already-running jobs finish normally; only the *claim* step is gated, so a
    pause drains the queue without abandoning leased work.
    """

    def __init__(self, store, abuse) -> None:
        self._store, self._abuse = store, abuse

    def claim_next(self, **kwargs):
        if self._abuse.paused():
            return None
        return self._store.claim_next(**kwargs)

    def __getattr__(self, name):
        return getattr(self._store, name)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="VidNote self-hosted PostgreSQL worker")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="check database/schema; do not claim work")
    modes.add_argument("--once", action="store_true", help="poll and execute at most one job")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        url = resolve_database_url()
    except RuntimeError:
        log.error("VIDNOTE_DATABASE_URL_INVALID")
        return 2
    if not url:
        log.error("VIDNOTE_DATABASE_URL is required")
        return 2
    engine = None
    try:
        options = str(make_url(url).query.get("options", "")) + " -cstatement_timeout=10000"
        engine = make_postgres_engine(url, pool_pre_ping=True, hide_parameters=True,
                                      connect_args={"connect_timeout": 10, "options": options})
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        if not set(metadata.tables).issubset(inspect(engine).get_table_names()):
            log.error("DATABASE_SCHEMA_NOT_READY")
            return 2
        if args.check:
            log.info("WORKER_DATABASE_READY")
            return 0
        try:
            key = read_secret("VIDNOTE_LLM_KEY")
        except RuntimeError:
            log.error("VIDNOTE_LLM_KEY_INVALID")
            return 2
        if not key:
            log.error("VIDNOTE_LLM_KEY is required")
            return 2
        root = Path(os.environ.get("VIDNOTE_ROOT", ".")).resolve()
        worker = build_worker(engine, config_root=root,
                              media_root=Path(os.environ.get("VIDNOTE_MEDIA_ROOT", str(root / "data" / "private_media"))),
                              data_root=Path(os.environ.get("VIDNOTE_DATA_ROOT", str(root / "data"))).resolve())
        if args.once:
            worker.run_once()
            return 0
        stop = threading.Event()
        previous = {}
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, lambda *_: stop.set())
        try:
            log.info("WORKER_STARTED")
            worker.run(stop)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        return 0
    except Exception:
        # Never include connection URLs, parser stderr, payloads or provider errors.
        log.error("WORKER_STARTUP_OR_DATABASE_FAILED")
        return 1
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
