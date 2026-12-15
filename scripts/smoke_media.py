"""T4.1 验收 smoke：单条视频 read_stream（真网络，跑完保留产物供检查）。"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from vidnote.browser.aweme_detail import fresh_detail
from vidnote.browser.session import close_session, open_session
from vidnote.config import load_config
from vidnote.extract.downloader import resolve_stream_urls
from vidnote.extract.media import read_stream

AID = "7700998050681448875"  # 98s 口播视频
cfg = load_config()
ctx = open_session(cfg)
try:
    d = fresh_detail(ctx, AID)
    lowbr, fb = resolve_stream_urls(d)
    urls = [u for u in (lowbr, fb) if u]
    print(f"候选 URL {len(urls)} 个，首选 {'lowbr' if lowbr else 'play_addr'}")
    t0 = time.time()
    art = read_stream(AID, urls, 98, cfg.paths.media, cfg, ctx=ctx)
    dt = time.time() - t0
    wav_mb = art.wav.stat().st_size / 2**20 if art.wav and art.wav.exists() else 0
    print(f"耗时 {dt:.0f}s · wav {wav_mb:.1f} MB · frames {len(art.frames)}")
    print("首 5 帧 pts:", [t for t, _ in art.frames[:5]])
    print(f"产物目录: {cfg.paths.media}")
finally:
    close_session(ctx)