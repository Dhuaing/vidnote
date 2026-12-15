"""Internal ASR/OCR child entry; parent enforces wall time and cancellation."""
from __future__ import annotations

import json
import logging
import os
from dataclasses import replace
import math
from pathlib import Path
import subprocess
import sys

DEFAULT_ADDRESS_SPACE_MIB = 12 * 1024


def _address_space_limit() -> int:
    """Virtual-address cap for the media child.

    Measured on the self-hosted image (faster-whisper small int8 + RapidOCR,
    threads capped): peak VAS ≈ 9.1 GiB, RSS < 1 GiB. The cgroup memory limit
    remains the real RSS bound; this only stops pathological address-space growth.
    """
    raw = (os.environ.get("VIDNOTE_MEDIA_MAX_ADDRESS_SPACE_MIB") or "").strip()
    try:
        mib = int(raw) if raw else DEFAULT_ADDRESS_SPACE_MIB
    except ValueError:
        mib = DEFAULT_ADDRESS_SPACE_MIB
    return max(1024, mib) * 1024 ** 2


def extract(source: Path, output: Path, config_root: Path):
    if os.name != "nt":
        import resource
        address_space = _address_space_limit()
        resource.setrlimit(resource.RLIMIT_AS, (address_space, address_space))
        resource.setrlimit(resource.RLIMIT_CPU, (1800, 1800))
        # The first run downloads faster-whisper small (~0.5 GiB model.bin) into
        # the shared HF cache from inside this capped child; 256 MiB failed with
        # EFBIG. 1 GiB still bounds generated wav/frames (2h mono 16k ≈ 230 MiB).
        resource.setrlimit(resource.RLIMIT_FSIZE, (1024 ** 3, 1024 ** 3))
    from vidnote.config import load_config
    from vidnote.extract.asr import get_engine, transcribe
    from vidnote.extract.asr_cloud import (
        KEY_ENV,
        CloudAsrConfig,
        asr_provider_from_environment,
        fallback_local_enabled,
        transcribe_cloud,
    )
    from vidnote.extract.media import find_ffmpeg
    from vidnote.extract.ocr_frames import run as ocr_run

    # Take the cloud key out of the process environment before any untrusted
    # media parsing (av.open / ffmpeg). It is kept in memory only for the WS call.
    cloud_key = os.environ.pop(KEY_ENV, "")
    for secret_name in ("VIDNOTE_LLM_KEY", "VIDNOTE_LLM_KEY_FILE", "VIDNOTE_ASR_CLOUD_KEY_FILE"):
        os.environ.pop(secret_name, None)

    cfg = replace(load_config(config_root), asr_model="small", asr_compute="int8")
    ffmpeg = find_ffmpeg(cfg)
    # PyAV already comes with faster-whisper; metadata probing requires no
    # separately installed ffprobe binary and runs inside the same resource cap.
    import av
    with av.open(str(source), options={"protocol_whitelist": "file"}) as container:
        duration = float(container.duration or 0) / av.time_base
        streams = [{"codec_type": s.type, "width": getattr(s, "width", 0),
                    "height": getattr(s, "height", 0)} for s in container.streams]
    if not math.isfinite(duration) or not 0 < duration <= 7200 or len(streams) > 8:
        raise ValueError("unsupported media duration or stream count")
    visual = [s for s in streams if s.get("codec_type") == "video"]
    if not visual or any(not 0 < s.get("width", 0) * s.get("height", 0) <= 4096 * 2160 for s in visual):
        raise ValueError("unsupported video dimensions")
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    # The hosted worker's specification is CPU-only; model settings are server-owned.
    wav = output.parent / "audio.wav"
    frames = output.parent / "f_%04d.jpg"
    command = [
        ffmpeg, "-nostdin", "-v", "error", "-threads", "1",
        "-protocol_whitelist", "file", "-i", str(source),
    ]
    if has_audio:
        command += ["-map", "0:a:0", "-t", "7200", "-ar", "16000", "-ac", "1", str(wav)]
    command += [
        "-map", "0:v:0", "-t", "7200", "-frames:v", "30", "-vf", "fps=0.5",
        "-threads", "1", str(frames),
    ]
    # Defense in depth: ffmpeg must never inherit model/ASR credentials.
    ffmpeg_env = {
        key: value for key, value in os.environ.items()
        if key.upper() not in ("VIDNOTE_ASR_CLOUD_KEY", "VIDNOTE_LLM_KEY", "VIDNOTE_LLM_KEY_FILE")
    }
    subprocess.run(command, check=True, timeout=600, env=ffmpeg_env,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    provider = "local"
    usage_seconds = None
    if has_audio:
        provider = asr_provider_from_environment()
        if provider == "cloud":
            try:
                cloud = transcribe_cloud(
                    wav,
                    config=CloudAsrConfig.from_environment(),
                    api_key=cloud_key.strip(),
                )
                transcript, usage_seconds = cloud.transcript, cloud.usage_seconds
            except Exception:
                if not fallback_local_enabled():
                    raise
                provider = "local"
                get_engine(cfg, force_cpu=True)
                transcript = transcribe(wav, "", cfg)
        else:
            get_engine(cfg, force_cpu=True)
            transcript = transcribe(wav, "", cfg)
    else:
        from vidnote.models import Transcript
        transcript = Transcript(aweme_id=source.stem, source="asr")
    frame_paths = sorted(output.parent.glob("f_*.jpg"))
    ocr = ocr_run([(i * 2.0, p) for i, p in enumerate(frame_paths)],
                  transcript.full_text, transcript.segments, cfg)
    output.write_text(json.dumps({"full_text": transcript.full_text,
                                 "segments": [s.model_dump() for s in transcript.segments],
                                 "ocr": [o.model_dump() for o in ocr],
                                 "duration_seconds": duration,
                                 "asr_provider": provider,
                                 "asr_usage_seconds": usage_seconds},
                                ensure_ascii=False), "utf-8")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        extract(*(Path(p) for p in sys.argv[1:4]))
    except Exception:
        # Parent exposes only a stable error code, never parser output or paths.
        sys.exit(1)
