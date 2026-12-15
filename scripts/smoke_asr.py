"""T4.2 smoke：真实 wav → faster-whisper 转写（模型首次经 hf-mirror 下载）。"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from vidnote.config import load_config
from vidnote.extract.asr import transcribe

wav = Path("data/media/7700998050681448875.wav")
assert wav.exists(), f"缺素材: {wav}"

cfg = load_config()
print(f"模型: {cfg.asr_model}（首次运行需下载，经 hf-mirror）")
t0 = time.time()
t = transcribe(wav, hint="AI 跑任务跑偏？安排个监督员 AI 编程 Agent 天狼哥编程趣事", cfg=cfg)
dt = time.time() - t0

print(f"耗时 {dt:.0f}s · segments={len(t.segments)} · quality_warning={t.quality_warning}")
print("--- full_text 前 300 字 ---")
print(t.full_text[:300])
