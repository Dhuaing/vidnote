"""ffmpeg 单流双输出（实现文档 B.9，实测修正版）：一次直连读源 → wav(16k mono) + 抽帧。

自愈链（B.9）：URL 按序尝试（lowbr 优先）→ 全败 → 浏览器整读回退仅一次 →
再失败 SelfHealExhausted。超时 = duration*8 + 60 秒。
Windows 容错：子进程输出按 bytes 解码（errors=replace），绝不因 GBK stderr 崩溃。

**设计变更（2026-10-29 实测）**：B.9 原案"场景抽帧 gt(scene,0.30) → 零帧退 fps"在
口播视频上零帧是常态（场景几乎无变化），且退化重跑=第二次下载全流（流量×2，违背
P5）。改为：初始即 fps 抽帧（单命令单流量），场景冗余交 T5.2 pHash 去重承接。
ffmpeg exit≠0 但已有部分产物（如 wav 完好、仅帧输出空）→ 容忍继续（-t 截断时常见）。
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("vidnote.media")

_MAX_FRAMES = 30
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36")
_REPO_ROOT = Path(__file__).resolve().parents[3]  # src/vidnote/extract/ → 仓库根（源码运行时）
_FFMPEG_DIRS = (str(_REPO_ROOT / "tools" / "bin"),)

_PTS_RE = re.compile(r"pts_time:(\d+(?:\.\d+)?)")


class MediaError(RuntimeError):
    """单次读流失败（403 / 超时 / 零产物）。"""


class SelfHealExhausted(RuntimeError):
    """自愈链耗尽：直连 + 浏览器整读回退都失败。"""


@dataclass
class Artifacts:
    wav: Path | None = None
    frames: list[tuple[float, Path]] = field(default_factory=list)  # (pts_time, jpg)


def find_ffmpeg(cfg=None) -> str:
    """定位 ffmpeg：cfg.ffmpeg_path → PATH → tools/bin 兜底。找不到抛 MediaError。"""
    if cfg is not None and getattr(cfg, "ffmpeg_path", ""):
        if Path(cfg.ffmpeg_path).exists():
            return cfg.ffmpeg_path
    found = shutil.which("ffmpeg")
    if found:
        return found
    for d in _FFMPEG_DIRS:
        p = Path(d) / "ffmpeg.exe"
        if p.exists():
            return str(p)
    raise MediaError("ffmpeg 未找到（vidnote doctor 检查）")


def timeout_for(duration: int) -> int:
    """读流超时公式（B.9）：duration*8 + 60 秒。"""
    return duration * 8 + 60


def parse_pts(stderr_text: str) -> list[float]:
    """从 ffmpeg stderr 解析 showinfo 行的 pts_time 序列。"""
    return [float(m) for m in _PTS_RE.findall(stderr_text)]


def read_stream(aweme_id: str, urls: list[str], duration: int, out_dir: Path, cfg,
                ctx=None, need_audio: bool = True, need_frames: bool = True,
                keep_video: bool = False) -> Artifacts:
    """按序读流产出 Artifacts；全败且无回退时抛 SelfHealExhausted。"""
    urls = [u for u in urls if u]
    if not urls:
        raise MediaError("无可播放地址")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg = find_ffmpeg(cfg)
    timeout = timeout_for(duration)

    last = ""
    for i, url in enumerate(urls):
        try:
            art = _run_ffmpeg_direct(ffmpeg, url, duration, out_dir, cfg, aweme_id,
                                     need_audio, need_frames, keep_video, timeout)
            log.info("URL #%d 成功（%d 帧）", i + 1, len(art.frames))
            return art
        except MediaError as exc:
            last = str(exc)
            log.warning("URL #%d 直连失败: %s", i + 1, last)

    if ctx is not None:  # 浏览器整读回退（B.9：仅一次）
        log.info("直连全部失败 → 浏览器整读回退")
        try:
            tmp_mp4 = out_dir / f"{aweme_id}_tmp.mp4"
            try:
                _browser_read(ctx, urls[0], tmp_mp4)
                art = _run_ffmpeg_local(ffmpeg, tmp_mp4, out_dir, cfg, aweme_id,
                                        need_audio, need_frames, keep_video, timeout)
            finally:
                if not keep_video:  # 异常也清理（实测教训：首次 smoke 泄漏过 tmp.mp4）
                    tmp_mp4.unlink(missing_ok=True)
            return art
        except MediaError as exc:
            last = str(exc)
            log.warning("浏览器整读回退失败: %s", last)

    raise SelfHealExhausted(f"自愈链耗尽: {last}")


# ---- 内部 ---------------------------------------------------------------

def _base_cmd(ffmpeg: str, src: str, duration: int) -> list[str]:
    return [
        ffmpeg, "-y", "-hide_banner",
        "-headers", "Referer: https://www.douyin.com/\r\n",
        "-user_agent", _UA,
        "-i", src,
        "-t", str(max(1, duration)),
    ]


def _reset_frames_dir(frames_dir: Path) -> None:
    """帧目录清残留：上次部分失败留下的旧帧不能混入本次 glob 计数。"""
    frames_dir.mkdir(exist_ok=True)
    for old in frames_dir.glob("f_*.jpg"):
        old.unlink(missing_ok=True)


def _run_ffmpeg_direct(ffmpeg, url, duration, out_dir, cfg, aweme_id,
                       need_audio, need_frames, keep_video, timeout) -> Artifacts:
    cmd = _base_cmd(ffmpeg, url, duration)
    wav_path = out_dir / f"{aweme_id}.wav"
    frames_dir = out_dir / f"{aweme_id}_frames"
    if keep_video:
        cmd += ["-map", "0", "-c", "copy", str(out_dir / f"{aweme_id}.mp4")]
    if need_audio:
        cmd += ["-map", "0:a:0", "-ar", "16000", "-ac", "1", str(wav_path)]
    art = Artifacts(wav=wav_path if need_audio else None)
    if need_frames:
        _reset_frames_dir(frames_dir)
        cmd += ["-map", "0:v:0", "-frames:v", str(_MAX_FRAMES),
                "-vf", f"fps={cfg.ocr_fps}", "-vsync", "vfr",
                str(frames_dir / "f_%04d.jpg")]
    _run(cmd, timeout)  # exit≠0 但有产物时容忍（见模块 docstring）
    if need_frames:
        n = len(list(frames_dir.glob("f_*.jpg")))
        pts = [round(i / cfg.ocr_fps, 3) for i in range(n)]
        art.frames = [(t, frames_dir / f"f_{i + 1:04d}.jpg") for i, t in enumerate(pts)]
    _validate(art)
    return art


def _run_ffmpeg_local(ffmpeg, src_mp4: Path, out_dir, cfg, aweme_id,
                      need_audio, need_frames, keep_video, timeout) -> Artifacts:
    """与 direct 同构，但输入是本地文件（浏览器整读回退路径，无 headers 需求）。"""
    cmd = [ffmpeg, "-y", "-hide_banner", "-i", str(src_mp4)]
    wav_path = out_dir / f"{aweme_id}.wav"
    frames_dir = out_dir / f"{aweme_id}_frames"
    if need_audio:
        cmd += ["-map", "0:a:0", "-ar", "16000", "-ac", "1", str(wav_path)]
    art = Artifacts(wav=wav_path if need_audio else None)
    if need_frames:
        _reset_frames_dir(frames_dir)
        cmd += ["-map", "0:v:0", "-frames:v", str(_MAX_FRAMES),
                "-vf", f"fps={cfg.ocr_fps}", "-vsync", "vfr",
                str(frames_dir / "f_%04d.jpg")]
    _run(cmd, timeout)
    if need_frames:
        n = len(list(frames_dir.glob("f_*.jpg")))
        pts = [round(i / cfg.ocr_fps, 3) for i in range(n)]
        art.frames = [(t, frames_dir / f"f_{i + 1:04d}.jpg") for i, t in enumerate(pts)]
    _validate(art)
    return art


def _run(cmd: list[str], timeout: int) -> str:
    """跑 ffmpeg；超时抛 MediaError；返回 stderr 文本（编码容错）。

    exit≠0 不立刻抛——调用方产物校验（_validate）说了算（部分输出成功很常见）。
    """
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise MediaError(f"ffmpeg 超时（>{timeout}s）") from exc
    stderr = (proc.stderr or b"").decode("utf-8", errors="replace")
    if proc.returncode != 0:
        log.info("ffmpeg exit=%d（容忍，交产物校验）: %s", proc.returncode, stderr[-200:])
    return stderr


def _validate(art: Artifacts) -> None:
    """产物校验：wav 存在非空；帧文件存在。"""
    if art.wav is not None and (not art.wav.exists() or art.wav.stat().st_size < 1000):
        raise MediaError(f"wav 产物异常: {art.wav}")
    art.frames = [(t, f) for t, f in art.frames if f.exists()]
    if art.wav is None and not art.frames:
        raise MediaError("零产物")


def _browser_read(ctx, url: str, tmp_path: Path) -> Path:
    """浏览器上下文整读（page.request 等价：带登录态/风控 cookie）。"""
    resp = ctx.request.get(url, headers={"Referer": "https://www.douyin.com/",
                                         "User-Agent": _UA}, timeout=120_000)
    if resp.status != 200:
        raise MediaError(f"浏览器整读 HTTP {resp.status}")
    body = resp.body()
    if len(body) < 100_000:  # 防风控空页/小文件
        raise MediaError(f"浏览器整读体积过小（{len(body)}B）")
    tmp_path.write_bytes(body)
    log.info("浏览器整读 %s（%.1f MB）", tmp_path.name, len(body) / 2**20)
    return tmp_path
