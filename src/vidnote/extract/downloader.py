"""下载地址解析与 403 自愈链（实现文档 B.8）。"""

from __future__ import annotations

import logging

log = logging.getLogger("vidnote.downloader")


def resolve_stream_urls(detail: dict) -> tuple[str | None, str | None]:
    """从 detail/aweme dict 提取 (lowbr_url, fallback_url)；调用方按序尝试。

    优先级：play_addr_lowbr（低码率省流量，P4 预测）> play_addr。
    纯函数；字段迁移时优先修 fixture（技术方案 1 章约定）。
    """
    video = (detail or {}).get("video") or detail or {}
    lowbr = ((video.get("play_addr_lowbr") or {}).get("url_list")) or []
    play = ((video.get("play_addr") or {}).get("url_list")) or []
    lowbr_url = lowbr[0] if lowbr else None
    fallback_url = play[0] if play else None
    return lowbr_url, fallback_url
