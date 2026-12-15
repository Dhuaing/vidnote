"""Build a short narrated MP4 for local G2/container smoke tests.

Uses the Windows SAPI narration WAV plus Pillow frames so the video contains:
* real speech (exercises faster-whisper ASR),
* burned-in Chinese text (exercises RapidOCR).

This is a local fixture generator; it never runs inside the deployment.
"""

from __future__ import annotations

import sys
import wave
from pathlib import Path

import av
import numpy as np


FONT_CANDIDATES = (
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
)

LINES = (
    "最小复现输入",
    "先备份再修改",
    "记录判断依据",
)


def _font(size: int):
    from PIL import ImageFont

    for candidate in FONT_CANDIDATES:
        if Path(candidate).exists():
            return ImageFont.truetype(candidate, size)
    return ImageFont.load_default()


def _frame(index: int, total: int, duration: float, width: int, height: int) -> np.ndarray:
    from PIL import Image, ImageDraw

    progress = index / max(total - 1, 1)
    image = Image.new("RGB", (width, height), (22, 36, 54))
    draw = ImageDraw.Draw(image)
    title_font, body_font, small_font = _font(34), _font(56), _font(22)

    draw.text((40, 34), "VidNote G2 · 容器冒烟样片", font=title_font, fill=(226, 236, 250))
    segment = min(int(progress * len(LINES)), len(LINES) - 1)
    draw.text((40, height // 2 - 50), LINES[segment], font=body_font, fill=(255, 214, 120))
    draw.text((40, height // 2 + 40), "语音转写 + 画面文字提取", font=small_font, fill=(150, 190, 220))

    # Moving bar keeps frame hashes unique (OCR dedupe would otherwise collapse frames).
    bar_x = 40 + int(progress * (width - 120))
    draw.rectangle([40, height - 46, width - 40, height - 34], fill=(40, 62, 92))
    draw.rectangle([40, height - 46, bar_x, height - 34], fill=(92, 196, 168))

    clock = f"{min(index / 25, duration):05.1f}s / {duration:05.1f}s"
    draw.text((40, height - 30), clock, font=small_font, fill=(170, 180, 195))
    return np.asarray(image, dtype=np.uint8)


def build(wav_path: Path, out_path: Path, *, fps: int = 25) -> dict:
    with wave.open(str(wav_path), "rb") as handle:
        channels = handle.getnchannels()
        sample_width = handle.getsampwidth()
        rate = handle.getframerate()
        pcm = handle.readframes(handle.getnframes())
    if channels != 1 or sample_width != 2:
        raise SystemExit(f"expected mono 16-bit wav, got channels={channels} width={sample_width}")
    samples = np.frombuffer(pcm, dtype=np.int16)
    duration = len(samples) / float(rate)
    width, height = 640, 360
    total_frames = max(int(duration * fps), 2)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    container = av.open(str(out_path), mode="w")
    try:
        video = container.add_stream("libx264", rate=fps)
        video.width, video.height, video.pix_fmt = width, height, "yuv420p"
        video.options = {"preset": "veryfast", "crf": "30"}

        audio = container.add_stream("aac", rate=rate)
        audio.bit_rate = 64000
        audio.layout = "mono"

        for index in range(total_frames):
            frame = av.VideoFrame.from_ndarray(_frame(index, total_frames, duration, width, height), format="rgb24")
            frame.pts = index
            for packet in video.encode(frame):
                container.mux(packet)

        # AAC wants 1024-sample frames; feed the TTS PCM in chunks.
        chunk = 1024
        for offset in range(0, len(samples), chunk):
            block = samples[offset:offset + chunk]
            frame = av.AudioFrame.from_ndarray(block.reshape(1, -1), format="s16", layout="mono")
            frame.sample_rate = rate
            frame.pts = offset
            for packet in audio.encode(frame):
                container.mux(packet)

        for packet in video.encode():
            container.mux(packet)
        for packet in audio.encode():
            container.mux(packet)
    finally:
        container.close()
    return {
        "out": str(out_path),
        "bytes": out_path.stat().st_size,
        "duration_seconds": round(duration, 2),
        "sample_rate": rate,
        "fps": fps,
        "frames": total_frames,
    }


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) not in (2, 3):
        print("usage: make_g2_video.py <narration.wav> <out.mp4> [fps]", file=sys.stderr)
        return 2
    import json

    fps = int(argv[2]) if len(argv) == 3 else 25
    print(json.dumps(build(Path(argv[0]), Path(argv[1]), fps=fps), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
