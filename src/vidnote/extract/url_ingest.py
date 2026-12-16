"""SSRF-safe multi-platform video URL & collection ingestion via yt-dlp.

Security boundaries:
- Only ``http://`` and ``https://`` URLs without embedded credentials are accepted.
- Hostnames are resolved and every IP is checked against loopback, RFC1918 private,
  link-local/cloud-metadata (169.254.0.0/16), CGNAT (100.64.0.0/10), reserved, and
  multicast ranges (including IPv4-mapped IPv6 addresses).
- Short-link redirects (e.g. ``v.douyin.com``, ``b23.tv``) are followed manually hop
  by hop with the same SSRF check at every redirect target.
- ``yt-dlp`` runs in a disposable subprocess with a minimal environment allowlist:
  it never receives ``VIDNOTE_DATABASE_URL``, ``VIDNOTE_LLM_KEY``, ``VIDNOTE_SECRET_KEY``,
  or ``VIDNOTE_OPS_TOKEN``.
- Optional read-only cookie files (``VIDNOTE_YTDLP_COOKIES_FILE``) are server-owned
  deployment config and are never accepted from API request bodies, stored in DB, or logged.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from typing import Callable
from urllib.parse import parse_qs, urljoin, urlsplit
import urllib.error
import urllib.request

from vidnote.adapters.media.private_store import MAX_UPLOAD_BYTES
from vidnote.application.jobs import RetryableJobError

# Strict RFC 3986 ASCII URL characters so CJK share text immediately glued after a
# Douyin/Bilibili link (e.g. "https://v.douyin.com/abc/复制打开抖音") never gets absorbed.
_URL_IN_TEXT_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+", re.IGNORECASE)
_TRAILING_PUNCT = ".,;:!?\"')]"
_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".localdomain", ".internal")
_BLOCKED_EXACT_HOSTS = frozenset({"localhost", "metadata.google.internal", "metadata"})
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_MAX_DISCOVER_STDOUT_BYTES = 16 * 1024 * 1024  # 16 MiB cap on --dump-single-json
_MAX_STDERR_BYTES = 64 * 1024                  # 64 KiB cap on diagnostic stderr
_MAX_STDERR_FILE_BYTES = 4 * 1024 * 1024       # 4 MiB hard cap on temp stderr file
_MAX_INFO_JSON_BYTES = 2 * 1024 * 1024         # 2 MiB cap on yt-dlp .info.json
MANAGED_COOKIES_FILENAME = "ytdlp_cookies.txt"
MAX_COOKIES_BYTES = 512 * 1024                 # 512 KiB max uploaded cookies.txt
MAX_COOKIE_LINES = 8000
_COOKIE_DOMAIN_RE = re.compile(r"^[A-Za-z0-9._:-]{1,253}$")
_COOKIE_EXPIRES_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_DOUYIN_SHARE_VIDEO_RE = re.compile(r"/share/video/(\d+)")
_DOUYIN_NOTE_RE = re.compile(r"/(?:note|video)/(\d+)")
_INTERMEDIATE_STREAM_RE = re.compile(r"\.f\d+\.mp4$", re.IGNORECASE)
_TWO_PART_SUFFIXES = frozenset({
    "com.cn", "net.cn", "org.cn", "gov.cn", "edu.cn",
    "co.uk", "co.jp", "co.kr", "com.hk", "com.tw", "com.au",
})

_CLEAN_SUBPROCESS_ENV = frozenset({
    "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "USERPROFILE",
    "LOCALAPPDATA", "APPDATA", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
    "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE",
})


class UrlIngestRejected(ValueError):
    """Raised when a URL fails validation, SSRF checks, policy caps, or fetching."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "INVALID_URL",
        status: int = 422,
        details: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.details = dict(details or {})


@dataclass(frozen=True)
class UrlIngestPolicy:
    enabled: bool = True
    hosted_collection_max_videos: int = 10
    selfhosted_collection_max_videos: int = 0  # 0 = unlimited
    max_download_bytes: int = MAX_UPLOAD_BYTES
    max_duration_seconds: int = 7200
    discover_timeout_seconds: float = 45.0
    download_timeout_seconds: float = 600.0

    def collection_cap(self, *, hosted: bool) -> int | None:
        if hosted:
            return max(1, int(self.hosted_collection_max_videos))
        val = int(self.selfhosted_collection_max_videos)
        return val if val > 0 else None


@dataclass(frozen=True)
class DownloadedVideo:
    path: Path
    size_bytes: int
    title: str
    webpage_url: str


def _truthy(raw: str | None, *, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _int_env(name: str, default: int, *, minimum: int = 0) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if val < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return val


def url_ingest_policy_from_environment() -> UrlIngestPolicy:
    return UrlIngestPolicy(
        enabled=_truthy(os.environ.get("VIDNOTE_URL_INGEST_ENABLED"), default=True),
        hosted_collection_max_videos=_int_env(
            "VIDNOTE_HOSTED_COLLECTION_MAX_VIDEOS", 10, minimum=1
        ),
        selfhosted_collection_max_videos=_int_env(
            "VIDNOTE_SELFHOSTED_COLLECTION_MAX_VIDEOS", 0, minimum=0
        ),
        max_download_bytes=_int_env(
            "VIDNOTE_URL_MAX_BYTES", MAX_UPLOAD_BYTES, minimum=1024 * 1024
        ),
        max_duration_seconds=_int_env(
            "VIDNOTE_URL_MAX_DURATION_SECONDS", 7200, minimum=60
        ),
    )


def cookies_env_configured() -> bool:
    return bool((os.environ.get("VIDNOTE_YTDLP_COOKIES_FILE") or "").strip())


def cookies_file_from_environment() -> Path | None:
    raw = (os.environ.get("VIDNOTE_YTDLP_COOKIES_FILE") or "").strip()
    if not raw:
        return None
    path = Path(raw)
    return path if path.is_file() else None


def default_managed_cookies_path(data_root: Path) -> Path:
    return data_root.resolve() / MANAGED_COOKIES_FILENAME


def resolve_cookies_file(
    *,
    data_root: Path | None = None,
    allow_managed: bool = True,
) -> tuple[Path | None, str | None]:
    """Resolve active yt-dlp cookies file.

    Precedence:
    1. Explicit ``VIDNOTE_YTDLP_COOKIES_FILE`` env var (read-only operator mount).
    2. Self-hosted managed file ``<data_root>/ytdlp_cookies.txt`` when ``allow_managed=True``.
    """
    if cookies_env_configured():
        env_path = cookies_file_from_environment()
        return (env_path, "env") if env_path is not None else (None, "env")
    if allow_managed and data_root is not None:
        managed = default_managed_cookies_path(data_root)
        if not managed.is_symlink() and managed.is_file():
            return managed, "managed"
    return None, None


def _canonical_cookie_domain(raw_domain: str) -> str:
    host = raw_domain.strip().lstrip(".").lower()
    if not host:
        return ""
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    labels = [part for part in host.split(".") if part]
    if len(labels) <= 2:
        return ".".join(labels)
    if ".".join(labels[-2:]) in _TWO_PART_SUFFIXES and len(labels) >= 3:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def parse_netscape_cookies(content: str) -> tuple[str, list[dict[str, object]], int]:
    """Validate and normalize Netscape cookies.txt content.

    Returns ``(normalized_text, domain_summary_list, entry_count)`` without ever
    returning cookie values.
    """
    if not isinstance(content, str):
        raise UrlIngestRejected("请提供 Netscape 格式的 cookies.txt 文本。", code="INVALID_COOKIES", status=422)
    raw_bytes = content.encode("utf-8", errors="strict")
    if len(raw_bytes) > MAX_COOKIES_BYTES:
        raise UrlIngestRejected("Cookie 文件超过 512 KiB 上限，请仅导出所需视频平台的 Cookie。", code="COOKIES_TOO_LARGE", status=413)
    if "\x00" in content:
        raise UrlIngestRejected("Cookie 文件包含无效的二进制字符，请导出纯文本 Netscape cookies.txt。", code="INVALID_COOKIES", status=422)

    cleaned = content.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = cleaned.split("\n")
    if len(lines) > MAX_COOKIE_LINES:
        raise UrlIngestRejected("Cookie 文件行数过多，请仅导出所需平台的 Cookie。", code="COOKIES_TOO_LARGE", status=413)

    counts: Counter[str] = Counter()
    entry_count = 0
    out_lines: list[str] = ["# Netscape HTTP Cookie File"]

    for lineno, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped:
            continue
        is_http_only = False
        if stripped.startswith("#HttpOnly_"):
            is_http_only = True
            body = line[len("#HttpOnly_"):] if line.startswith("#HttpOnly_") else stripped[len("#HttpOnly_"):]
        elif stripped.startswith("#"):
            continue
        else:
            body = line

        parts = body.split("\t")
        if len(parts) != 7:
            raise UrlIngestRejected(
                f"cookies.txt 格式不正确（第 {lineno} 行不是有效的 Netscape 7 列制表符记录）。请使用 Get cookies.txt LOCALLY 等扩展导出 Netscape 格式。",
                code="INVALID_COOKIES",
                status=422,
            )
        domain, include_sub, path, secure, expires, name, value = parts
        clean_domain = domain.strip()
        if not clean_domain or not _COOKIE_DOMAIN_RE.match(clean_domain):
            raise UrlIngestRejected(
                f"cookies.txt 第 {lineno} 行域名无效。",
                code="INVALID_COOKIES",
                status=422,
            )
        norm_sub = include_sub.strip().upper()
        if norm_sub not in ("TRUE", "FALSE"):
            raise UrlIngestRejected(
                f"cookies.txt 第 {lineno} 行子域标记无效。",
                code="INVALID_COOKIES",
                status=422,
            )
        if not path.startswith("/"):
            raise UrlIngestRejected(
                f"cookies.txt 第 {lineno} 行路径字段无效。",
                code="INVALID_COOKIES",
                status=422,
            )
        norm_secure = secure.strip().upper()
        if norm_secure not in ("TRUE", "FALSE"):
            raise UrlIngestRejected(
                f"cookies.txt 第 {lineno} 行安全标记无效。",
                code="INVALID_COOKIES",
                status=422,
            )
        raw_exp = expires.strip()
        if raw_exp and not _COOKIE_EXPIRES_RE.match(raw_exp):
            raise UrlIngestRejected(
                f"cookies.txt 第 {lineno} 行过期时间戳无效。",
                code="INVALID_COOKIES",
                status=422,
            )
        if any(ch.isspace() for ch in name) or (not name and not value):
            raise UrlIngestRejected(
                f"cookies.txt 第 {lineno} 行 Cookie 名称无效。",
                code="INVALID_COOKIES",
                status=422,
            )

        # Canonicalize to strict MozillaCookieJar / YoutubeDLCookieJar invariants:
        #   assert (include_sub == "TRUE") == domain.startswith(".")
        #   non-negative integer expires; column-0 #HttpOnly_ prefix.
        if norm_sub == "TRUE" and not clean_domain.startswith("."):
            norm_domain = "." + clean_domain
        elif norm_sub == "FALSE" and clean_domain.startswith("."):
            norm_domain = clean_domain.lstrip(".")
        else:
            norm_domain = clean_domain
        if not norm_domain:
            raise UrlIngestRejected(
                f"cookies.txt 第 {lineno} 行域名无效。",
                code="INVALID_COOKIES",
                status=422,
            )
        if not raw_exp:
            norm_expires = "0"
        else:
            exp_int = int(float(raw_exp))
            norm_expires = str(exp_int if exp_int > 0 else 0)

        prefix = "#HttpOnly_" if is_http_only else ""
        out_lines.append(
            f"{prefix}{norm_domain}\t{norm_sub}\t{path}\t{norm_secure}\t{norm_expires}\t{name}\t{value}"
        )

        canonical = _canonical_cookie_domain(norm_domain)
        if canonical:
            counts[canonical] += 1
        entry_count += 1

    if entry_count == 0:
        raise UrlIngestRejected(
            "未识别到有效 Cookie 记录。请使用浏览器扩展（如 Get cookies.txt LOCALLY）导出 Netscape 格式的 cookies.txt。",
            code="INVALID_COOKIES",
            status=422,
        )

    normalized = "\n".join(out_lines) + "\n"
    if len(normalized.encode("utf-8")) > MAX_COOKIES_BYTES:
        raise UrlIngestRejected(
            "Cookie 文件规范化后超过 512 KiB 上限，请仅导出所需视频平台的 Cookie。",
            code="COOKIES_TOO_LARGE",
            status=413,
        )

    domains: list[dict[str, object]] = [
        {"domain": dom, "count": cnt}
        for dom, cnt in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:20]
    ]
    return normalized, domains, entry_count


def cookies_status_summary(*, data_root: Path | None, allow_managed: bool = True) -> dict[str, object]:
    """Return non-sensitive metadata for the active yt-dlp cookies configuration."""
    path, source = resolve_cookies_file(data_root=data_root, allow_managed=allow_managed)
    writable = allow_managed and source != "env"
    if path is None:
        return {
            "configured": False,
            "source": source,
            "writable": writable,
            "domains": [],
            "entry_count": 0,
            "updated_at": None,
            "env_missing": source == "env",
            "parse_error": False,
        }
    domains: list[dict[str, object]] = []
    entry_count = 0
    updated_at: str | None = None
    parse_error = False
    try:
        stat = path.stat()
        updated_at = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()
        if stat.st_size <= MAX_COOKIES_BYTES:
            raw = path.read_text(encoding="utf-8", errors="replace")
            _, domains, entry_count = parse_netscape_cookies(raw)
        else:
            parse_error = True
    except Exception:
        # Never crash status inspection on an operator-supplied env file.
        domains, entry_count, parse_error = [], 0, True
    return {
        "configured": not parse_error,
        "source": source,
        "writable": writable,
        "domains": domains,
        "entry_count": entry_count,
        "updated_at": updated_at,
        "env_missing": False,
        "parse_error": parse_error,
    }


def save_managed_cookies(data_root: Path, content: str) -> dict[str, object]:
    """Validate and atomically save Netscape cookies into the self-hosted data root."""
    if cookies_env_configured():
        raise UrlIngestRejected(
            "当前已由环境变量 VIDNOTE_YTDLP_COOKIES_FILE 只读托管，如需在网页中更新请先移除该环境变量。",
            code="COOKIES_LOCKED_BY_ENV",
            status=409,
        )
    normalized, domains, entry_count = parse_netscape_cookies(content)
    root = data_root.resolve()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = root / MANAGED_COOKIES_FILENAME
    if target.is_symlink():
        raise UrlIngestRejected("目标 Cookie 文件路径不可写。", code="INVALID_COOKIES", status=422)

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=root,
            prefix=".ytdlp-cookies-",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            fh.write(normalized.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)

    updated_at = datetime.fromtimestamp(target.stat().st_mtime, tz=timezone.utc).isoformat()
    return {
        "configured": True,
        "source": "managed",
        "writable": True,
        "domains": domains,
        "entry_count": entry_count,
        "updated_at": updated_at,
    }


def delete_managed_cookies(data_root: Path) -> dict[str, object]:
    """Remove the self-hosted managed cookies file if present."""
    if cookies_env_configured():
        raise UrlIngestRejected(
            "当前已由环境变量 VIDNOTE_YTDLP_COOKIES_FILE 只读托管，无法从网页清除。",
            code="COOKIES_LOCKED_BY_ENV",
            status=409,
        )
    target = default_managed_cookies_path(data_root)
    if target.is_symlink():
        raise UrlIngestRejected("目标 Cookie 文件路径不可清除。", code="INVALID_COOKIES", status=422)
    target.unlink(missing_ok=True)
    return {
        "configured": False,
        "source": None,
        "writable": True,
        "domains": [],
        "entry_count": 0,
        "updated_at": None,
    }


def extract_url_from_text(raw: str) -> str:
    """Extract the first HTTP(S) URL from raw input or pasted share text (e.g. Douyin)."""
    text = (raw or "").strip()
    if not text:
        raise UrlIngestRejected("请粘贴视频链接或分享文案。", code="INVALID_URL", status=422)
    if len(text) > 4000:
        raise UrlIngestRejected("输入内容过长，请仅粘贴视频链接或单条分享文案。", code="INVALID_URL", status=422)
    match = _URL_IN_TEXT_RE.search(text)
    if not match:
        raise UrlIngestRejected(
            "未识别到有效链接，请提供以 https:// 或 http:// 开头的视频地址。",
            code="INVALID_URL",
            status=422,
        )
    cleaned = match.group(0).rstrip(_TRAILING_PUNCT)
    if not cleaned:
        raise UrlIngestRejected("链接格式无效。", code="INVALID_URL", status=422)
    return cleaned


def _is_blocked_ip(raw_ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(raw_ip.split("%", 1)[0])
    except ValueError:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        return True
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NET:
        return True
    return False


def validate_public_url(
    url: str,
    *,
    resolve_dns: bool = True,
    resolver: Callable[[str, int], list[str]] | None = None,
) -> str:
    """Validate URL syntax and reject loopback/private/metadata SSRF targets."""
    cleaned = (url or "").strip()
    if not cleaned or len(cleaned) > 2048:
        raise UrlIngestRejected("链接长度无效。", code="INVALID_URL", status=422)
    parts = urlsplit(cleaned)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise UrlIngestRejected("仅支持 http:// 或 https:// 公开视频链接。", code="INVALID_URL", status=422)
    if parts.username is not None or parts.password is not None:
        raise UrlIngestRejected("链接不能包含用户名或密码凭证。", code="UNSAFE_URL", status=422)
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise UrlIngestRejected("链接端口格式无效。", code="INVALID_URL", status=422) from exc
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise UrlIngestRejected("链接缺少有效域名。", code="INVALID_URL", status=422)
    if host in _BLOCKED_EXACT_HOSTS or any(host.endswith(suf) for suf in _BLOCKED_HOST_SUFFIXES):
        raise UrlIngestRejected("拒绝访问本机或内网地址。", code="UNSAFE_URL", status=422)

    # Reject single-label internal hostnames (e.g. Docker service "postgres"/"web")
    # and non-canonical numeric IPv4 literals (e.g. 2130706433, 0x7f000001, 127.1).
    try:
        ipaddress.ip_address(host)
    except ValueError:
        is_literal_ip = False
    else:
        is_literal_ip = True
        if _is_blocked_ip(host):
            raise UrlIngestRejected("拒绝访问内网或保留 IP 地址。", code="UNSAFE_URL", status=422)

    if not is_literal_ip:
        try:
            packed = socket.inet_aton(host)
        except OSError:
            packed = None
        if packed is not None:
            dotted = socket.inet_ntoa(packed)
            is_literal_ip = True
            if _is_blocked_ip(dotted):
                raise UrlIngestRejected("拒绝访问内网或保留 IP 地址。", code="UNSAFE_URL", status=422)
        elif "." not in host:
            raise UrlIngestRejected("拒绝访问单标签内网主机名。", code="UNSAFE_URL", status=422)

    if resolve_dns and not is_literal_ip:
        try:
            if resolver is not None:
                ips = resolver(host, port)
            else:
                infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
                ips = [info[4][0] for info in infos if info[4]]
        except OSError as exc:
            raise UrlIngestRejected(
                "无法解析该链接域名，请检查链接是否可公网访问。",
                code="URL_UNREACHABLE",
                status=422,
            ) from exc
        if not ips:
            raise UrlIngestRejected("无法解析该链接域名。", code="URL_UNREACHABLE", status=422)
        for ip in ips:
            if _is_blocked_ip(ip):
                raise UrlIngestRejected(
                    "目标域名解析到了受限内网地址，已拒绝访问。",
                    code="UNSAFE_URL",
                    status=422,
                )
    return cleaned


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def canonicalize_platform_url(url: str) -> str:
    """Normalize common platform share/modal URLs to canonical video URLs yt-dlp handles."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host.endswith("iesdouyin.com"):
        m = _DOUYIN_SHARE_VIDEO_RE.search(parts.path or "")
        if m:
            return f"https://www.douyin.com/video/{m.group(1)}"
    if host in ("douyin.com", "www.douyin.com", "m.douyin.com"):
        qs = parse_qs(parts.query)
        modal_ids = qs.get("modal_id") or qs.get("vid") or []
        for raw_id in modal_ids:
            if raw_id.isdigit():
                return f"https://www.douyin.com/video/{raw_id}"
        m = _DOUYIN_NOTE_RE.search(parts.path or "")
        if m:
            return f"https://www.douyin.com/video/{m.group(1)}"
    return url


def resolve_safe_redirects(
    url: str,
    *,
    max_hops: int = 5,
    timeout: float = 10.0,
    resolver: Callable[[str, int], list[str]] | None = None,
) -> str:
    """Follow short-link redirects manually while enforcing SSRF checks on every hop."""
    current = validate_public_url(url, resolve_dns=True, resolver=resolver)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    }
    for _ in range(max_hops):
        redirected = False
        for method in ("HEAD", "GET"):
            req_headers = dict(headers)
            if method == "GET":
                req_headers["Range"] = "bytes=0-0"
            req = urllib.request.Request(current, headers=req_headers, method=method)
            try:
                with opener.open(req, timeout=timeout):
                    return canonicalize_platform_url(current)
            except urllib.error.HTTPError as exc:
                if exc.code in (301, 302, 303, 307, 308):
                    location = exc.headers.get("Location")
                    if not location:
                        return canonicalize_platform_url(current)
                    next_url = urljoin(current, location.strip())
                    # MUST NOT be swallowed: an SSRF redirect must abort immediately.
                    current = validate_public_url(next_url, resolve_dns=True, resolver=resolver)
                    redirected = True
                    break
                if method == "HEAD" and exc.code in (400, 403, 405, 501):
                    # Some short-link hosts (e.g. v.douyin.com, b23.tv) reject HEAD; retry GET.
                    continue
                return canonicalize_platform_url(current)
            except UrlIngestRejected:
                raise
            except (urllib.error.URLError, OSError, TimeoutError):
                return canonicalize_platform_url(current)
        if redirected:
            continue
    raise UrlIngestRejected("链接重定向次数过多，已中止访问。", code="UNSAFE_URL", status=422)


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k.upper() in _CLEAN_SUBPROCESS_ENV}


def _kill_proc(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            if proc.poll() is None:
                subprocess.run(
                    ["taskkill.exe", "/PID", str(proc.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
        else:
            try:
                # Always signal the entire POSIX process group to reap any stray ffmpeg grandchild.
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    except Exception:
        pass
    try:
        proc.wait(timeout=10)
    except Exception:
        pass


def _copy_cookies_snapshot(cookies_file: Path, dest: Path) -> bool:
    """Copy cookies file to a disposable 0600 snapshot, tolerating brief Windows replace races."""
    for attempt in range(3):
        try:
            shutil.copyfile(cookies_file, dest)
            try:
                os.chmod(dest, 0o600)
            except OSError:
                pass
            return True
        except FileNotFoundError:
            return False
        except PermissionError:
            if attempt == 2:
                return False
            time.sleep(0.05)
    return False


def _dir_bytes(path: Path) -> int:
    total = 0
    try:
        for child in path.rglob("*"):
            if child.is_file() and not child.is_symlink():
                try:
                    total += child.stat().st_size
                except OSError:
                    continue
    except OSError:
        return total
    return total


def _run_ytdlp(
    args: list[str],
    *,
    timeout: float,
    capture_stdout: bool = False,
    cancel_check: Callable[[], None] | None = None,
    cookies_file: Path | None = None,
    watch_dir: Path | None = None,
    max_dir_bytes: int | None = None,
    temp_root: Path | None = None,
) -> tuple[int, str, str]:
    """Run yt-dlp with file-backed stdout/stderr (no OS pipe deadlock) and disk bounds."""
    if temp_root is not None:
        temp_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix="ytdlp-io-", dir=temp_root) as io_dir:
        io_root = Path(io_dir)
        stdout_path = io_root / "stdout.txt"
        stderr_path = io_root / "stderr.txt"
        cmd = [sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-exec", "--no-warnings"]
        if cookies_file is not None:
            # Copy cookies to a disposable 0600 snapshot so yt-dlp's save-on-exit
            # never fails with PermissionError or mutates operator/managed files.
            tmp_cookies = io_root / "cookies.txt"
            if _copy_cookies_snapshot(cookies_file, tmp_cookies):
                cmd += ["--cookies", str(tmp_cookies)]
        cmd.extend(args)

        out_fh = stdout_path.open("wb") if capture_stdout else None
        err_fh = stderr_path.open("wb")
        proc: subprocess.Popen | None = None
        try:
            proc = subprocess.Popen(
                cmd,
                env=_clean_env(),
                stdout=out_fh if out_fh is not None else subprocess.DEVNULL,
                stderr=err_fh,
                start_new_session=os.name != "nt",
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            deadline = time.monotonic() + timeout
            while proc.poll() is None:
                if cancel_check is not None:
                    cancel_check()
                if time.monotonic() >= deadline:
                    raise TimeoutError("yt-dlp timed out")
                if watch_dir is not None and max_dir_bytes is not None:
                    if _dir_bytes(watch_dir) > max_dir_bytes:
                        raise UrlIngestRejected(
                            "下载视频体积超出允许范围（≤ 200MiB）。",
                            code="URL_TOO_LARGE",
                            status=413,
                        )
                try:
                    if capture_stdout and stdout_path.stat().st_size > _MAX_DISCOVER_STDOUT_BYTES:
                        raise UrlIngestRejected(
                            "合集元数据体积过大，请缩小采集条数上限或改用单条视频链接。",
                            code="URL_FETCH_FAILED",
                            status=422,
                        )
                    if stderr_path.stat().st_size > _MAX_STDERR_FILE_BYTES:
                        raise UrlIngestRejected(
                            "链接解析输出异常过大，已中止处理。",
                            code="URL_FETCH_FAILED",
                            status=422,
                        )
                except OSError:
                    pass
                time.sleep(0.1)
            rc = int(proc.returncode or 0)
        finally:
            if proc is not None:
                _kill_proc(proc)
            if out_fh is not None:
                out_fh.close()
            err_fh.close()

        out = ""
        if capture_stdout and stdout_path.is_file():
            with stdout_path.open("rb") as fh:
                out = fh.read(_MAX_DISCOVER_STDOUT_BYTES).decode("utf-8", errors="replace")
        err = ""
        if stderr_path.is_file():
            with stderr_path.open("rb") as fh:
                err = fh.read(_MAX_STDERR_BYTES).decode("utf-8", errors="replace")
        return rc, out, err


def _is_transient_fetch_error(stderr: str) -> bool:
    low = (stderr or "").lower()
    return any(
        tok in low
        for tok in (
            "timed out",
            "connection reset",
            "temporary failure",
            "http error 502",
            "http error 503",
            "http error 504",
            "http error 429",
            "too many requests",
            "remote end closed connection",
        )
    )


def _friendly_fetch_error(stderr: str) -> tuple[str, str]:
    low = (stderr or "").lower()
    if "file is larger than max-filesize" in low or "max-filesize" in low:
        return "URL_TOO_LARGE", "目标视频超过 200MiB 大小限制"
    if "does not look like a netscape" in low or "loaderror" in low:
        return (
            "URL_FETCH_FAILED",
            "当前配置的 cookies.txt 无法被解析，请在「设置页」重新导出 Netscape 格式覆盖或先清除 Cookie",
        )
    if "fresh cookies" in low or "login" in low or "cookies" in low or "sign in" in low:
        return (
            "URL_AUTH_REQUIRED",
            "该平台链接需要登录态才能读取；自部署可在「设置页」上传浏览器导出的 cookies.txt（或挂载只读 Cookie 文件），也可下载后本地上传",
        )
    if "unsupported url" in low:
        return "URL_UNSUPPORTED", "暂不支持解析该链接格式，请确认是具体视频页或下载后本地上传"
    if "private video" in low or "unavailable" in low:
        return "URL_UNAVAILABLE", "目标视频不可用或非公开内容"
    return "URL_FETCH_FAILED", "链接视频读取失败，请确认链接可公开访问或下载后本地上传"


def _iter_flat_entries(node: object):
    """Flatten nested yt-dlp playlist/channel tab structures (e.g. YouTube @handle)."""
    if not isinstance(node, dict):
        return
    entries = node.get("entries")
    if isinstance(entries, list):
        for child in entries:
            yield from _iter_flat_entries(child)
    else:
        yield node


def _is_tab_placeholder(item: dict) -> bool:
    ie_key = str(item.get("ie_key") or item.get("extractor_key") or "").strip().lower()
    return ie_key == "youtubetab" or str(item.get("_type") or "").strip().lower() == "playlist"


def _extract_entry_url(item: dict) -> str:
    if _is_tab_placeholder(item):
        return ""
    raw = str(
        item.get("webpage_url") or item.get("original_url") or item.get("url") or ""
    ).strip()
    if raw.startswith(("http://", "https://")):
        return canonicalize_platform_url(raw)
    # yt-dlp --flat-playlist emits bare video IDs for YouTube/Bilibili entries.
    vid = raw or str(item.get("id") or "").strip()
    ie_key = str(item.get("ie_key") or item.get("extractor_key") or "").strip().lower()
    if not vid or "/" in vid or " " in vid:
        return ""
    if ie_key == "youtube":
        return f"https://www.youtube.com/watch?v={vid}"
    if ie_key in ("bilibili", "bilibilianthology"):
        return f"https://www.bilibili.com/video/{vid}"
    return ""


def discover_collection(
    url: str,
    *,
    max_videos: int | None = None,
    timeout: float = 45.0,
    cookies_file: Path | None = None,
    resolve_redirects: bool = True,
    _depth: int = 0,
) -> list[dict[str, str]]:
    """Expand a profile/playlist/collection URL into validated video entries."""
    safe_url = (
        resolve_safe_redirects(url, timeout=min(10.0, timeout))
        if resolve_redirects
        else validate_public_url(url, resolve_dns=True)
    )
    args = ["--flat-playlist", "--dump-single-json", "--skip-download"]
    if max_videos is not None and max_videos > 0:
        args += ["--playlist-end", str(int(max_videos))]
    args += ["--", safe_url]

    try:
        rc, out, err = _run_ytdlp(
            args,
            timeout=timeout,
            capture_stdout=True,
            cookies_file=cookies_file,
        )
    except TimeoutError as exc:
        raise UrlIngestRejected("解析合集/主页链接超时，请稍后重试或改用单条视频链接。", code="URL_TIMEOUT", status=504) from exc

    if rc != 0 or not out.strip():
        code, message = _friendly_fetch_error(err)
        raise UrlIngestRejected(message, code=code, status=422)

    try:
        payload = json.loads(out)
    except json.JSONDecodeError as exc:
        raise UrlIngestRejected("未能解析出视频列表，请检查链接是否有效。", code="URL_FETCH_FAILED", status=422) from exc

    flat_items = list(_iter_flat_entries(payload))
    results: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in flat_items:
        entry_url = _extract_entry_url(item)
        if not entry_url:
            continue
        try:
            validated = validate_public_url(entry_url, resolve_dns=False)
        except UrlIngestRejected:
            continue
        if validated in seen:
            continue
        seen.add(validated)
        title = str(item.get("title") or item.get("fulltitle") or "").strip()[:160]
        results.append({"url": validated, "title": title})
        if max_videos is not None and max_videos > 0 and len(results) >= max_videos:
            break

    # YouTube @handle channels emit 1-level YoutubeTab placeholders (/videos, /shorts)
    # under --flat-playlist; follow the primary /videos tab once to get actual videos.
    if not results and _depth == 0:
        tab_urls = [
            str(item.get("url") or item.get("webpage_url") or "").strip()
            for item in flat_items
            if _is_tab_placeholder(item)
        ]
        tab_urls = [u for u in tab_urls if u.startswith(("http://", "https://"))]
        preferred = next((u for u in tab_urls if u.rstrip("/").endswith("/videos")), None) or (
            tab_urls[0] if tab_urls else None
        )
        if preferred:
            return discover_collection(
                preferred,
                max_videos=max_videos,
                timeout=timeout,
                cookies_file=cookies_file,
                resolve_redirects=resolve_redirects,
                _depth=1,
            )

    if not results:
        raise UrlIngestRejected(
            "未在该链接下发现可读取的公开视频（部分平台主页需在自部署「设置页」配置 cookies.txt 或粘贴单条视频链接）。",
            code="URL_EMPTY_COLLECTION",
            status=422,
        )
    return results


def download_video_url(
    url: str,
    dest_dir: Path,
    *,
    max_bytes: int = MAX_UPLOAD_BYTES,
    max_duration: int = 7200,
    timeout: float = 600.0,
    cancel_check: Callable[[], None] | None = None,
    cookies_file: Path | None = None,
) -> DownloadedVideo:
    """Download one public video URL into ``dest_dir`` as a validated MP4 file."""
    safe_url = resolve_safe_redirects(url, timeout=10.0)
    dest_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    out_tpl = str(dest_dir / "video.%(ext)s")
    args = [
        "--no-playlist",
        "--max-filesize", str(int(max_bytes)),
        # Reject livestreams; use <=? so direct MP4s with unknown pre-download
        # duration still proceed (PyAV enforces 0 < duration <= 7200 afterward).
        "--match-filter", f"!is_live & duration <=? {int(max_duration)}",
        "-f", "bv*[ext=mp4][height<=1080]+ba[ext=m4a]/b[ext=mp4][height<=1080]/bv*[height<=1080]+ba/b",
        "--merge-output-format", "mp4",
        "--remux-video", "mp4",
        "--write-info-json",
        "-o", out_tpl,
        "--",
        safe_url,
    ]

    try:
        rc, _out, err = _run_ytdlp(
            args,
            timeout=timeout,
            capture_stdout=False,
            cancel_check=cancel_check,
            cookies_file=cookies_file,
            watch_dir=dest_dir,
            max_dir_bytes=int(max_bytes * 2.5),
            temp_root=dest_dir,
        )
    except TimeoutError as exc:
        raise RetryableJobError("video link download timed out") from exc

    if rc != 0:
        if _is_transient_fetch_error(err):
            raise RetryableJobError("transient error while fetching video url")
        code, message = _friendly_fetch_error(err)
        raise UrlIngestRejected(message, code=code, status=422)

    exact_mp4 = dest_dir / "video.mp4"
    mp4_candidates = [exact_mp4] if exact_mp4.is_file() else [
        p for p in sorted(dest_dir.glob("video*.mp4"))
        if not _INTERMEDIATE_STREAM_RE.search(p.name)
    ]
    if not mp4_candidates:
        mp4_candidates = sorted(dest_dir.glob("video*.mp4"))
    if not mp4_candidates:
        # Fallback if a video skipped download due to match-filter (e.g. live or > 2h)
        low_err = (err or "").lower()
        if "does not pass filter" in low_err:
            if "is_live" in low_err:
                raise UrlIngestRejected("暂不支持抓取进行中的直播流。", code="URL_UNSUPPORTED", status=422)
            raise UrlIngestRejected("目标视频超过单条最长 2 小时限制。", code="URL_TOO_LONG", status=422)
        code, message = _friendly_fetch_error(err)
        raise UrlIngestRejected(message, code=code, status=422)

    video_path = mp4_candidates[0]
    size = video_path.stat().st_size
    if size < 12 or size > max_bytes:
        video_path.unlink(missing_ok=True)
        raise UrlIngestRejected("下载视频体积超出允许范围（≤ 200MiB）。", code="URL_TOO_LARGE", status=413)
    with video_path.open("rb") as fh:
        header = fh.read(12)
    if header[4:8] != b"ftyp":
        video_path.unlink(missing_ok=True)
        raise UrlIngestRejected("下载文件不是有效的 MP4 视频容器。", code="INVALID_MEDIA", status=422)

    title = ""
    webpage_url = safe_url
    info_files = sorted(dest_dir.glob("video*.info.json"))
    if info_files:
        try:
            if info_files[0].stat().st_size <= _MAX_INFO_JSON_BYTES:
                meta = json.loads(info_files[0].read_text(encoding="utf-8", errors="replace"))
                title = str(meta.get("title") or meta.get("fulltitle") or "").strip()[:160]
                webpage_url = str(meta.get("webpage_url") or safe_url).strip()[:512]
        except Exception:
            pass
        finally:
            for info_file in info_files:
                info_file.unlink(missing_ok=True)

    return DownloadedVideo(
        path=video_path,
        size_bytes=size,
        title=title,
        webpage_url=webpage_url,
    )
