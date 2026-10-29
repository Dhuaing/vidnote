"""fixture 捕获器（T0.3 占位骨架；T2.2 联调时点亮，仅内部使用）。

用法（实现文档 B.18）：
    python scripts/collect_fixture.py --once      # 产生真实 fixtures

原理：headful 打开博主主页，page.on("response") 拦截 aweme/post 与 aweme/detail
响应，json.dump 一份到 tests/fixtures/，脱敏（昵称/URL 签名）后人工 review 入库。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

_FIXTURES = ROOT / "tests" / "fixtures"


def main() -> int:
    parser = argparse.ArgumentParser(description="抓包捕获解析 fixtures（T2.2 联调用）")
    parser.add_argument("--once", action="store_true", help="捕获一轮（首页翻一页）后退出")
    parser.add_argument("--out", type=Path, default=_FIXTURES, help="输出目录")
    args = parser.parse_args()

    print("TODO(T2.2)：占位骨架——待 T2.2 拦截层落地后点亮")
    print("  计划：open_session → 进入博主主页 → wait_for_json(r'/aweme/post/') → 脱敏 → 落盘")
    print(f"  输出目录：{args.out}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
