#!/usr/bin/env python
"""反指纹冷启动 N 连测（T1.2 / G1 验收脚本，thin wrapper）。

用法：
    python scripts/stealth_probe.py --times 10   # G1 完整验收
    python scripts/stealth_probe.py --times 2    # smoke

每轮真实冷启动 Chrome → 打开 douyin.com → 6 项痕迹自检 + 风控信号探测。
注意：窗口会弹出，人工可同步观察是否出现滑块（脚本判 pass，肉眼判体验）。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def main() -> int:
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass

    parser = argparse.ArgumentParser(description="vidnote 反指纹冷启动连测")
    parser.add_argument("--times", type=int, default=10, help="冷启动轮数（G1 验收=10）")
    args = parser.parse_args()

    from vidnote.browser.stealth import run_cold_start_probe

    results = run_cold_start_probe(times=args.times)
    passed = sum(1 for r in results if r["pass"])
    print(f"\n冷启动连测结果：{passed}/{len(results)} 轮通过")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
