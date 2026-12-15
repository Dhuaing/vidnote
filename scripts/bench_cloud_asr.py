"""Cloud ASR benchmark against DashScope OpenAI-compatible chat/completions.

Uses qwen3-asr-flash with a base64 WAV data URI, measures wall time, and prints
the recognized text (no key is logged).
"""
import argparse
import base64
import json
import os
import time
from pathlib import Path

import httpx


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--wav", required=True)
    parser.add_argument("--model", default="qwen3-asr-flash")
    parser.add_argument("--base-url", default="https://dashscope.aliyuncs.com/compatible-mode/v1")
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    key = os.environ.get("VIDNOTE_PROBE_KEY", "").strip()
    if not key:
        raise SystemExit("VIDNOTE_PROBE_KEY missing")
    wav = Path(args.wav)
    encoded = base64.b64encode(wav.read_bytes()).decode("ascii")
    mime = {
        ".wav": "audio/wav", ".mp3": "audio/mpeg", ".m4a": "audio/mp4",
        ".mp4": "audio/mp4", ".ogg": "audio/ogg", ".amr": "audio/amr",
    }.get(wav.suffix.lower(), "audio/wav")
    payload = {
        "model": args.model,
        "messages": [{
            "role": "user",
            "content": [{
                "type": "input_audio",
                "input_audio": {"data": f"data:{mime};base64,{encoded}"},
            }],
        }],
        "asr_options": {"language": "zh", "enable_itn": True},
    }
    started = time.time()
    with httpx.Client(timeout=httpx.Timeout(300.0, connect=20.0)) as client:
        response = client.post(
            f"{args.base_url}/chat/completions",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json=payload,
        )
        wall = time.time() - started
        try:
            body = response.json()
        except Exception:
            body = {"raw": response.text[:200]}
    choice = (body.get("choices") or [{}])[0] if isinstance(body, dict) else {}
    message = choice.get("message") or {}
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    if args.out and content:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(str(content), encoding="utf-8")
    print(json.dumps({
        "wav": wav.name,
        "model": args.model,
        "status": response.status_code,
        "wall_seconds": round(wall, 2),
        "audio_seconds": round(len(wav.read_bytes()) / 32000, 2),
        "text_chars": len(str(content or "")),
        "text": str(content or "")[:120],
        "usage": body.get("usage") if isinstance(body, dict) else None,
        "error": body.get("error") if isinstance(body, dict) else body,
    }, ensure_ascii=False), flush=True)
    return 0 if response.status_code == 200 else 1


if __name__ == "__main__":
    raise SystemExit(main())
