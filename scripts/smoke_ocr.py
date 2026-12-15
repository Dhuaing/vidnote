"""T5.1 smoke：真实帧 → rapidocr 实跑（验证引擎可用性 + 输出形态）。"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from vidnote.config import load_config
from vidnote.extract.ocr_frames import run

frames_dir = Path("data/media/7700998050681448875_frames")
frames = sorted(frames_dir.glob("f_*.jpg"))
assert frames, f"无帧产物: {frames_dir}"
# fps=0.5 → pts 每 2s 一帧
frame_list = [(i * 2.0, p) for i, p in enumerate(frames)]

cfg = load_config()
t0 = time.time()
out = run(frame_list, full_text="", segments=[], cfg=cfg)  # 空转写 → 残差全留，看 OCR 原始产出
print(f"{len(frames)} 帧 OCR 耗时 {time.time() - t0:.0f}s → {len(out)} 条 OcrFrame")
for o in out[:15]:
    print(f"  t={o.t:>5.1f}s conf={o.conf:.2f} {o.text[:50]}")
