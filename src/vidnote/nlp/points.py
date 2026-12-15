"""知识条目纯函数（实现文档 K.1/K.2）：quote 校验与时间戳定位。

核心纯逻辑位于 ``vidnote.domain.provenance``；此处保留兼容导出，避免破坏已有调用方。
"""

from __future__ import annotations

from vidnote.domain.provenance import locate_quote, normalize_text as _norm, verify_quote

__all__ = ["_norm", "locate_quote", "verify_quote"]
