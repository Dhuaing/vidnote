"""配置加载（实现文档 B.1）。

- 默认值硬编码在 DEFAULTS（技术方案 7 章）；
- 可选覆盖文件 `data/config.toml`（[llm]/[limits]/[freq]/[asr]/[ocr]/[browser] 小节）；
- API key 只从环境变量 DVA_LLM_KEY 读，不入文件；require_llm_key() 由 nlp/summarize 侧显式调用。
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Paths:
    root: Path
    data: Path
    db: Path
    media: Path
    reports: Path
    profile: Path
    cache: Path


@dataclass(frozen=True)
class Config:
    # llm（全局默认 = summarize 等日常用途；learn 有独立覆盖，见下）
    llm_base_url: str
    llm_model: str
    llm_batch: int
    llm_price_hit: float  # ¥/M 缓存命中输入；0 = 自动按 DeepSeek flash 时段牌价
    llm_price_in: float   # ¥/M 缓存未命中输入；0 = 自动
    llm_price_out: float  # ¥/M 输出；0 = 自动
    # learn 独立后端覆盖（2026-11-16 分层）：map/reduce 对提炼质量敏感，
    # 免费小模型实测不合格——默认仍 deepseek-flash；
    # base_url_learn / model_learn 留空 = 跟随全局（单后端场景，如全硅基流动）
    llm_base_url_learn: str
    llm_model_learn: str
    # limits / freq
    max_videos_per_run: int
    max_collect_seconds: int
    scroll_delay: tuple[float, float]
    detail_delay: tuple[float, float]
    stream_concurrency: int
    # asr / ocr
    asr_model: str
    asr_compute: str
    ocr_fps: float
    dedupe_threshold: float
    # browser
    stealth_backend: str
    ffmpeg_path: str  # 显式指定（空 = 让 doctor 依次探测 PATH / tools/bin）
    # paths
    paths: Paths


DEFAULTS: dict[str, dict] = {
    # deepseek-chat 是平台兼容别名（实际路由 DeepSeek-V4.1-Flash）——2026-10 起 /models
    # 只暴露 deepseek-flash 与 deepseek-v4-pro，显式写新名，避免别名将来被移除
    "llm": {"base_url": "https://api.deepseek.com/v1", "model": "deepseek-flash",
            "base_url_learn": "", "model_learn": "deepseek-flash",
            "batch": 30,
            "price_hit": 0.0, "price_in": 0.0, "price_out": 0.0},
    "limits": {"max_videos_per_run": 100, "max_collect_seconds": 300},
    "freq": {"scroll_delay": [3.0, 8.0], "detail_delay": [1.0, 3.0], "stream_concurrency": 2},
    "asr": {"model": "medium", "compute_type": "int8"},
    "ocr": {"fps": 0.5, "dedupe_threshold": 0.8},
    "browser": {"stealth_backend": "stealth", "ffmpeg_path": ""},
}


def _paths(root: Path) -> Paths:
    data = root / "data"
    return Paths(
        root=root,
        data=data,
        db=data / "dva.db",
        media=data / "media",
        reports=data / "reports",
        profile=data / "browser_profile",
        cache=data / "cache",
    )


def load_config(root: Path | None = None) -> Config:
    root = (root or Path.cwd()).resolve()
    merged = {k: dict(v) for k, v in DEFAULTS.items()}
    cfg_file = root / "data" / "config.toml"
    if cfg_file.exists():
        with cfg_file.open("rb") as fh:
            user = tomllib.load(fh)
        for section, values in user.items():
            if isinstance(values, dict) and section in merged:
                merged[section].update(values)
    return Config(
        llm_base_url=merged["llm"]["base_url"],
        llm_model=merged["llm"]["model"],
        llm_base_url_learn=merged["llm"]["base_url_learn"],
        llm_model_learn=merged["llm"]["model_learn"],
        llm_batch=int(merged["llm"]["batch"]),
        llm_price_hit=float(merged["llm"]["price_hit"]),
        llm_price_in=float(merged["llm"]["price_in"]),
        llm_price_out=float(merged["llm"]["price_out"]),
        max_videos_per_run=int(merged["limits"]["max_videos_per_run"]),
        max_collect_seconds=int(merged["limits"]["max_collect_seconds"]),
        scroll_delay=tuple(merged["freq"]["scroll_delay"]),
        detail_delay=tuple(merged["freq"]["detail_delay"]),
        stream_concurrency=int(merged["freq"]["stream_concurrency"]),
        asr_model=merged["asr"]["model"],
        asr_compute=merged["asr"]["compute_type"],
        ocr_fps=float(merged["ocr"]["fps"]),
        dedupe_threshold=float(merged["ocr"]["dedupe_threshold"]),
        stealth_backend=merged["browser"]["stealth_backend"],
        ffmpeg_path=str(merged["browser"]["ffmpeg_path"]),
        paths=_paths(root),
    )


def require_llm_key(env: str = "DVA_LLM_KEY") -> str:
    """指定用途的 key：优先读 env（如 DVA_LLM_KEY_LEARN），缺省回落 DVA_LLM_KEY。

    分层后端时 learn 可用不同供应商的 key；只跑一个后端则只需设 DVA_LLM_KEY。
    """
    key = os.environ.get(env, "") or os.environ.get("DVA_LLM_KEY", "")
    if not key:
        raise RuntimeError(f"环境变量 {env} 未设置（LLM 功能需要；其他工序不受影响）")
    return key
