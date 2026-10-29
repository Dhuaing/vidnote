"""报告渲染（T3.2 占位：纯文本骨架，验证数据流通；T7.1 换 Markdown 7 节模板）。"""

from __future__ import annotations


def render_video_line(meta: dict, transcript: dict | None) -> str:
    """单视频一行骨架：id / 来源 / 质量标记 / 正文预览。"""
    if transcript:
        warn = " ⚠quality" if transcript.get("quality_warning") else ""
        preview = (transcript.get("full_text") or "")[:40]
        return f"· {meta['aweme_id']} [{transcript.get('source')}]{warn} {preview}"
    return f"· {meta['aweme_id']} [--]（无 transcript）"


def render_skeleton(stats: dict[str, int], samples: list[str]) -> str:
    """extract 结束后的骨架预览（纯文本）。"""
    head = f"== extract 骨架预览（T7.1 换正式报告）== stats={stats}"
    return "\n".join([head, *samples])
