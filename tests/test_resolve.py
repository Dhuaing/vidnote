"""tests/test_resolve.py —— T2.2：目标解析（URL / sec_uid 双输入）。"""

import pytest

from vidnote.browser.profile import resolve_target

UID = "MS4wLjABAAAAsampleSecUid0123456789abcdefXYZabcdeFGHIJKLmnopqrstuvwx"  # 假 uid，仅测解析


def test_resolve_from_url_with_query():
    url = f"https://www.douyin.com/user/{UID}?from_tab_name=main&vid=7647409144753323667"
    assert resolve_target(url) == UID


def test_resolve_bare_sec_uid():
    assert resolve_target(f"  {UID}  ") == UID


def test_resolve_rejects_nickname():
    with pytest.raises(ValueError):
        resolve_target("某个美食博主")


def test_resolve_rejects_short_id():
    with pytest.raises(ValueError):
        resolve_target("MS4wLjAB")  # 过短，非合法 sec_uid
