"""目标解析（实现文档 B.6）：URL / sec_uid 双输入 → sec_uid。

昵称搜索路径是 T8.3（M2）范围，当前不支持。
"""

from __future__ import annotations

import re

_SEC_UID_RE = re.compile(r"/user/(MS4wLjAB[A-Za-z0-9_-]{20,})")
_SEC_UID_BARE_RE = re.compile(r"^MS4wLjAB[A-Za-z0-9_-]{20,}$")


def resolve_target(user_input: str) -> str:
    """① 主页 URL → 正则提出 sec_uid；② 直投 sec_uid → 原样返回；否则 ValueError。"""
    s = (user_input or "").strip()
    m = _SEC_UID_RE.search(s)
    if m:
        return m.group(1)
    if _SEC_UID_BARE_RE.match(s):
        return s
    raise ValueError(
        "无法识别的目标：请给博主主页 URL（douyin.com/user/{sec_uid}）或直接给 sec_uid"
        "（昵称搜索路径在 T8.3 点亮）"
    )
