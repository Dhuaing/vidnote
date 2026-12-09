"""Independent self-hosted worker: python -m dva.worker [--check | --once]."""
from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path
import signal
import threading

from sqlalchemy import inspect, text
from sqlalchemy.engine import make_url

from dva.adapters.db import JobRepository, make_postgres_engine, metadata
from dva.adapters.db.job_artifacts import UploadArtifacts
from dva.adapters.media.local_upload import LocalUploadExtractor
from dva.application.jobs import JobWorker
from dva.application.uploads import UploadPipeline
from dva.config import load_config, read_secret, resolve_database_url

log = logging.getLogger(__name__)


def build_worker(engine, *, config_root: Path, media_root: Path):
    cfg = load_config(config_root)
    artifacts = UploadArtifacts(engine)

    def client():
        from dva.nlp.client import LLMClient
        c = LLMClient(cfg, mode="json_object")
        c.o = c.o.with_options(timeout=60, max_retries=0)
        return c

    # Existing legacy clients can log provider responses. Only emit fixed worker
    # codes here; hosted usage/provider handling is a later adapter task.
    for name in ("dva.llm", "dva.domain.knowledge", "dva.domain.provenance", "httpx", "httpcore", "openai"):
        logging.getLogger(name).disabled = True
    pipeline = UploadPipeline(
        artifacts, LocalUploadExtractor(media_root, config_root), client, model=cfg.llm_model)
    return JobWorker(JobRepository(engine), authorize=artifacts.authorize,
                     pipelines={"upload": pipeline.stages()})


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="DVA self-hosted PostgreSQL worker")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="check database/schema; do not claim work")
    modes.add_argument("--once", action="store_true", help="poll and execute at most one job")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        url = resolve_database_url()
    except RuntimeError:
        log.error("DVA_DATABASE_URL_INVALID")
        return 2
    if not url:
        log.error("DVA_DATABASE_URL is required")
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
            key = read_secret("DVA_LLM_KEY")
        except RuntimeError:
            log.error("DVA_LLM_KEY_INVALID")
            return 2
        if not key:
            log.error("DVA_LLM_KEY is required")
            return 2
        root = Path(os.environ.get("DVA_ROOT", ".")).resolve()
        worker = build_worker(engine, config_root=root,
                              media_root=Path(os.environ.get("DVA_MEDIA_ROOT", str(root / "data" / "private_media"))))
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
