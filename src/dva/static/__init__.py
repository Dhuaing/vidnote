"""静态资源目录：index.html（MVP 前端，T9.2）。

无构建链——单 HTML 内嵌 CSS/JS；marked.js 走 CDN，离线时报告降级为等宽原文。
"""

from pathlib import Path

STATIC_DIR = Path(__file__).parent

