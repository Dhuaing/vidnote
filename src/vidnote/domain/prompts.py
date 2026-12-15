"""Pure prompt templates, JSON schemas, and input clipping helpers for knowledge extraction."""

from __future__ import annotations

from vidnote.models import OcrFrame

_TRANSCRIPT_MAX = 2000
_OCR_CHARS_MAX = 500
_OCR_ITEMS_MAX = 30

SYS_POINTS = """你是行业干货提取器。输入是一位行业创作者单条视频的转写与画面文字。
提取其中可直接照做的知识点，输出 JSON {"points": [...]}，每条字段:
category("A"=设计经验/"B"=问题解法/"C"=个人判断),
difficulty("入门"=零基础可照做/"进阶"=需要一定实践基础/"高级"=面向有经验的从业者),
content(≤200字,具体做法;B类用「症状→原因→解法→验证」格式),
quote(≤30字,从语音全文中**原样照抄**的连续片段,用于定位;找不到合适片段则留空)。
硬性要求：只收具体干货，空泛正确的废话不收；不编造转写里没有的名词/数字；
错别字在 content 中用正确术语，但 quote 必须原样照抄（标点可省略）；
difficulty 按学习者的前置知识要求判定，不按内容长短；
单条视频通常 1~6 条，确实无干货输出 {"points": []}。"""

USER_POINTS = """标题文案: {description}
话题标签: {hashtags}
语音全文: {transcript}
画面残差: {ocr_residual}
请输出 JSON。"""

POINTS_SCHEMA = {
    "type": "object",
    "properties": {
        "points": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "category": {"type": "string"},
                    "difficulty": {"type": "string"},
                    "content": {"type": "string"},
                    "quote": {"type": "string"},
                },
                "required": ["category", "content"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["points"],
    "additionalProperties": False,
}

SYS_TOC = "你是 JSON 输出引擎：严格输出完整 JSON 对象，禁止空字符串、占位符或省略。"

TOC_PLAN = """你是知识体系架构师。下面是一位行业创作者 {total} 条视频的清单（编号 V1~V{total}，按点赞排序）。
这些视频各自独立分享干货，观众看完无法形成系统性认知。请规划一本面向学习者的实战手册目录：
1. 通读主题分布，归纳 4~6 章（每章可含 3~6 条小节要点），章序体现「基础→进阶」的学习路径
2. 每章标注：weight（权重，最重/重/中/轻）、goal（学完本章学习者能做到什么，一句话≤40字）、
   videos（覆盖的视频编号范围，如 V1~V30；范围可交叠，但合起来覆盖 V1~V{total}）
3. 给手册起名：准确体现该创作者的行业领域与「实战手册」性质，不要出现「抖音/视频/博主」字样
4. 只依据清单归纳，禁止编造清单里没有的主题

视频清单（编号 主题：一句话摘要｜标题）：
{videos}

输出 JSON {{"title": "书名", "chapters": [{{"title": "章名", "weight": "最重|重|中|轻", "goal": "学完本章你能……", "points": ["要点"], "videos": "V1~V30"}}]}}"""

TOC_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "chapters": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "weight": {"type": "string"},
                    "goal": {"type": "string"},
                    "points": {"type": "array", "items": {"type": "string"}},
                    "videos": {"type": "string"},
                },
                "required": ["title", "weight"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["title", "chapters"],
    "additionalProperties": False,
}

MERGE_POINTS = """你是知识条目编辑。下面是同一章节下的知识条目列表（每条带 id/category/来源/正文/引句）。
找出**实质相同**的条目做合并：同一方法/同一问题被多条视频讲过才合并；
合并后 content 保留全部具体步骤、数字、工具名和适用条件，来源编号写全（如 V3,V44）。
不实质相同的条目不要强合。输出 JSON {{"groups": [{{"content": "合并后正文(≤200字)",
"category": "A|B|C", "quote": "组内任一条的原引句", "ids": [12, 31]}}]}}；
ids 是被合并的**全部**原条目 id（≥2 个）；无需合并的条目不要出现在 groups 里。

条目列表：
{entries}

输出 JSON。"""

MERGE_SCHEMA = {
    "type": "object",
    "properties": {
        "groups": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "content": {"type": "string"},
                    "category": {"type": "string"},
                    "quote": {"type": "string"},
                    "ids": {"type": "array", "items": {"type": "integer"}},
                },
                "required": ["content", "category", "ids"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["groups"],
    "additionalProperties": False,
}


def clip_transcript(text: str, limit: int = _TRANSCRIPT_MAX) -> str:
    """>limit → 前 60% + 后 40%，省略处显式标记（B.14）。"""
    if len(text) <= limit:
        return text
    head, tail = int(limit * 0.6), int(limit * 0.4)
    omitted = len(text) - head - tail
    return f"{text[:head]}[...中间省略 {omitted} 字...]{text[-tail:]}"


def ocr_residual(ocrs: list[OcrFrame]) -> str:
    """OcrFrame 列表 → "[t=12.3s] text" 行；>500 字保留前 30 条 + 标记。"""
    lines = [f"[t={o.t:.1f}s] {o.text}" for o in ocrs[:_OCR_ITEMS_MAX]]
    out = "\n".join(lines)
    if len(out) > _OCR_CHARS_MAX and len(ocrs) > _OCR_ITEMS_MAX:
        out = out[:_OCR_CHARS_MAX] + f"\n[...其余 {len(ocrs) - _OCR_ITEMS_MAX} 条省略...]"
    return out
