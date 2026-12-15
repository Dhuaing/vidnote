"""配置加载（实现文档 B.1）。

- 默认值硬编码在 DEFAULTS（技术方案 7 章）；
- 可选覆盖文件 `data/config.toml`（[llm]/[limits]/[freq]/[asr]/[ocr]/[browser] 小节）；
- API key 只从环境变量 VIDNOTE_LLM_KEY 读，不入文件；require_llm_key() 由 nlp/summarize 侧显式调用。
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy.engine import URL

_FORBIDDEN_LLM_CONFIG_KEYS = frozenset({"api_key", "apikey", "key", "secret", "token"})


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
        db=data / "vidnote.db",
        media=data / "media",
        reports=data / "reports",
        profile=data / "browser_profile",
        cache=data / "cache",
    )


def _validate_llm_base_url(url: str, field_name: str) -> str:
    value = str(url or "").strip()
    if not value:
        return ""
    parts = urlsplit(value)
    if parts.username is not None or parts.password is not None:
        raise ValueError(f"{field_name} 禁止包含用户名或密钥凭证")
    return value


def load_config(root: Path | None = None) -> Config:
    root = (root or Path.cwd()).resolve()
    merged = {k: dict(v) for k, v in DEFAULTS.items()}
    cfg_file = root / "data" / "config.toml"
    if cfg_file.exists():
        with cfg_file.open("rb") as fh:
            user = tomllib.load(fh)
        llm_section = user.get("llm")
        if isinstance(llm_section, dict):
            forbidden = sorted(
                k for k in llm_section if str(k).strip().lower() in _FORBIDDEN_LLM_CONFIG_KEYS
            )
            if forbidden:
                raise ValueError("禁止在 config.toml 中写入模型密钥；请使用环境变量或 Docker secret 注入")
        for section, values in user.items():
            if isinstance(values, dict) and section in merged:
                merged[section].update(values)

    env_overrides = (
        ("VIDNOTE_LLM_BASE_URL", "llm", "base_url"),
        ("VIDNOTE_LLM_MODEL", "llm", "model"),
        ("VIDNOTE_LLM_BASE_URL_LEARN", "llm", "base_url_learn"),
        ("VIDNOTE_LLM_MODEL_LEARN", "llm", "model_learn"),
        ("VIDNOTE_ASR_MODEL", "asr", "model"),
        ("VIDNOTE_ASR_COMPUTE_TYPE", "asr", "compute_type"),
    )
    for env_key, section, key in env_overrides:
        raw = os.environ.get(env_key)
        if raw is not None and raw.strip():
            merged[section][key] = raw.strip()

    llm_base_url = _validate_llm_base_url(merged["llm"]["base_url"], "llm.base_url")
    llm_base_url_learn = _validate_llm_base_url(
        merged["llm"]["base_url_learn"], "llm.base_url_learn"
    )

    return Config(
        llm_base_url=llm_base_url,
        llm_model=merged["llm"]["model"],
        llm_base_url_learn=llm_base_url_learn,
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


def read_secret(env: str) -> str:
    """Read a secret from ``ENV`` or Docker secret file ``ENV_FILE``.

    Never includes secret values or filesystem paths in raised exception messages.
    """
    direct = os.environ.get(env, "").strip()
    file_var = f"{env}_FILE"
    file_path = os.environ.get(file_var, "").strip()
    if direct and file_path:
        raise RuntimeError(f"{env} 与 {file_var} 不能同时设置")
    if direct:
        return direct
    if not file_path:
        return ""
    try:
        value = Path(file_path).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError(f"无法读取密钥文件配置项 {file_var}") from exc
    if not value:
        raise RuntimeError(f"密钥文件配置项 {file_var} 内容为空")
    return value


def resolve_database_url() -> str | URL:
    """Resolve PostgreSQL URL from ``VIDNOTE_DATABASE_URL(_FILE)`` or ``VIDNOTE_POSTGRES_*``."""
    direct = read_secret("VIDNOTE_DATABASE_URL")
    if direct:
        return direct
    host = os.environ.get("VIDNOTE_POSTGRES_HOST", "").strip()
    if not host:
        return ""
    password = read_secret("VIDNOTE_POSTGRES_PASSWORD")
    if not password:
        raise RuntimeError("VIDNOTE_POSTGRES_PASSWORD（或 VIDNOTE_POSTGRES_PASSWORD_FILE）未设置")
    user = os.environ.get("VIDNOTE_POSTGRES_USER", "vidnote").strip() or "vidnote"
    database = os.environ.get("VIDNOTE_POSTGRES_DB", "vidnote").strip() or "vidnote"
    port = int(os.environ.get("VIDNOTE_POSTGRES_PORT", "5432").strip() or "5432")
    return URL.create(
        "postgresql+psycopg",
        username=user,
        password=password,
        host=host,
        port=port,
        database=database,
    )


def require_llm_key(env: str = "VIDNOTE_LLM_KEY") -> str:
    """指定用途的 key：优先读 env / env_FILE，缺省回落 VIDNOTE_LLM_KEY / VIDNOTE_LLM_KEY_FILE。"""
    key = read_secret(env)
    if not key and env != "VIDNOTE_LLM_KEY":
        key = read_secret("VIDNOTE_LLM_KEY")
    if not key:
        raise RuntimeError(f"环境变量 {env}（或 {env}_FILE）未设置（LLM 功能需要；其他工序不受影响）")
    return key
