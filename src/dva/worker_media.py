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


def extract(source: Path, output: Path, config_root: Path):
    if os.name != "nt":
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (4 * 1024 ** 3, 4 * 1024 ** 3))
        resource.setrlimit(resource.RLIMIT_CPU, (1800, 1800))
        resource.setrlimit(resource.RLIMIT_FSIZE, (256 * 1024 ** 2, 256 * 1024 ** 2))
    from dva.config import load_config
    from dva.extract.asr import get_engine, transcribe
    from dva.extract.media import find_ffmpeg
    from dva.extract.ocr_frames import run as ocr_run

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
    subprocess.run(command, check=True, timeout=600, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    if has_audio:
        get_engine(cfg, force_cpu=True)
        transcript = transcribe(wav, "", cfg)
    else:
        from dva.models import Transcript
        transcript = Transcript(aweme_id=source.stem, source="asr")
    frame_paths = sorted(output.parent.glob("f_*.jpg"))
    ocr = ocr_run([(i * 2.0, p) for i, p in enumerate(frame_paths)],
                  transcript.full_text, transcript.segments, cfg)
    output.write_text(json.dumps({"full_text": transcript.full_text,
                                 "segments": [s.model_dump() for s in transcript.segments],
                                 "ocr": [o.model_dump() for o in ocr],
                                 "duration_seconds": duration},
                                ensure_ascii=False), "utf-8")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        extract(*(Path(p) for p in sys.argv[1:4]))
    except Exception:
        # Parent exposes only a stable error code, never parser output or paths.
        sys.exit(1)
