"""Bounded local upload extraction in a disposable child process."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from uuid import UUID


class LocalUploadExtractor:
    def __init__(self, root: Path, config_root: Path, *, timeout: float = 1800):
        self.root, self.config_root = root.resolve(), config_root.resolve()
        self.timeout = timeout
        if timeout <= 0:
            raise ValueError("media timeout must be positive")

    def resolve_media(self, job, media) -> Path:
        suffix = Path(media["object_key"]).suffix.lower()
        expected = f"{UUID(job['workspace_id'])}/{UUID(job['id'])}/{UUID(media['id'])}{suffix}"
        if suffix not in (".mp4", ".mov") or media["object_key"] != expected:
            raise ValueError("invalid private media key")
        if media["media_type"] not in ("video/mp4", "video/quicktime"):
            raise ValueError("invalid media type")
        path = (self.root / expected).resolve()
        if not path.is_relative_to(self.root) or not path.is_file():
            raise ValueError("private media is unavailable")
        size = path.stat().st_size
        if size != media["size_bytes"] or not 12 <= size <= 200 * 1024 ** 2:
            raise ValueError("invalid media size")
        with path.open("rb") as fh:
            header = fh.read(12)
        if header[4:8] != b"ftyp":
            raise ValueError("invalid media container")
        return path

    @staticmethod
    def _kill(proc):
        if os.name == "nt":
            subprocess.run(["taskkill.exe", "/PID", str(proc.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        proc.wait(timeout=10)

    def __call__(self, job, media, ctx):
        source = self.resolve_media(job, media)
        work = self.root / ".work" / str(UUID(job["workspace_id"])) / str(UUID(job["id"]))
        if work.resolve() != work:
            raise ValueError("private work directory must not use symlinks")
        work.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Do not pass the database URL, model API key, cookies or unrelated secrets.
        allowed = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "USERPROFILE",
                   "LOCALAPPDATA", "APPDATA", "HF_ENDPOINT", "HF_HOME", "XDG_CACHE_HOME",
                   "VIDNOTE_MEDIA_ASR_THREADS", "VIDNOTE_MEDIA_MAX_ADDRESS_SPACE_MIB",
                   "VIDNOTE_ASR_PROVIDER", "VIDNOTE_ASR_CLOUD_MODEL", "VIDNOTE_ASR_CLOUD_WS_URL",
                   "VIDNOTE_ASR_CLOUD_TIMEOUT_SECONDS", "VIDNOTE_ASR_CLOUD_MAX_RETRIES",
                   "VIDNOTE_ASR_CLOUD_CHUNK_BYTES", "VIDNOTE_ASR_CLOUD_FALLBACK_LOCAL",
                   "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "SSL_CERT_FILE"}
        env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
        env.update({"OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"})
        if env.get("VIDNOTE_ASR_PROVIDER", "local").strip().lower() == "cloud":
            # Cloud ASR needs the platform key inside the media child. The child is
            # the same uid and lives only for this job; the key is passed via env
            # (never written to disk or logged) and the parent keeps the only
            # long-lived copy.
            from vidnote.config import read_secret
            from vidnote.extract.asr_cloud import llm_key_reusable_for_cloud_asr

            # Prefer a dedicated ASR key; only fall back to the LLM key when the
            # endpoints are the same provider or the operator explicitly allows it
            # (prevents sending a DeepSeek key to the Aliyun ASR endpoint).
            key = read_secret("VIDNOTE_ASR_CLOUD_KEY")
            if not key and llm_key_reusable_for_cloud_asr():
                key = read_secret("VIDNOTE_LLM_KEY")
            if key:
                env["VIDNOTE_ASR_CLOUD_KEY"] = key
        with tempfile.TemporaryDirectory(prefix="extract-", dir=work) as folder:
            output = Path(folder) / "extraction.json"
            proc = subprocess.Popen(
                [sys.executable, "-m", "vidnote.worker_media", str(source), str(output), str(self.config_root)],
                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=os.name != "nt",
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            deadline = time.monotonic() + self.timeout
            try:
                while proc.poll() is None:
                    ctx.check_cancelled()
                    if time.monotonic() >= deadline:
                        raise TimeoutError("media processing timed out")
                    time.sleep(0.1)
                ctx.check_cancelled()
                if proc.returncode or not output.is_file() or output.stat().st_size > 5 * 1024 ** 2:
                    raise ValueError("media processing failed")
                return json.loads(output.read_text("utf-8"))
            finally:
                # A failed child may leave ffmpeg descendants in its process group.
                if proc.poll() is None or os.name != "nt":
                    self._kill(proc)
