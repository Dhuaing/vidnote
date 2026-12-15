"""Container-side benchmark: run the real media child on one MP4 and report cost."""
import json
import sys
import time
from pathlib import Path

import vidnote.worker_media as worker_media

source = Path(sys.argv[1])
work = Path(sys.argv[2])
work.mkdir(parents=True, exist_ok=True)
output = work / "extraction.json"

started = time.time()
worker_media.extract(source, output, Path("/var/lib/vidnote"))
wall = time.time() - started

data = json.loads(output.read_text("utf-8"))
values = {}
for line in Path("/proc/self/status").read_text().splitlines():
    if line.startswith(("VmPeak", "VmHWM", "VmRSS")):
        key, value = line.split(":", 1)
        values[key] = value.strip()

print(json.dumps({
    "file": source.name,
    "duration_seconds": data["duration_seconds"],
    "wall_seconds": round(wall, 2),
    "realtime_factor": round(wall / data["duration_seconds"], 3),
    "text_chars": len(data["full_text"]),
    "segments": len(data["segments"]),
    "ocr_items": len(data["ocr"]),
    "vmpeak": values.get("VmPeak"),
    "vmhwm": values.get("VmHWM"),
}, ensure_ascii=False), flush=True)
