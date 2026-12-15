"""提示词三模板（实现文档 B.14）+ token 边界截断。

截断规则：transcript >2000 字保留前 60% + 后 40%（开场钩子与结尾 CTA 必保），
省略处显式标记"[...中间省略 n 字...]"；OCR 残差 >500 字保留前 30 条。
截断是摘要质量问题而非失败，报告不因此降级。
"""

from __future__ import annotations

from vidnote.domain.prompts import (
    MERGE_POINTS,
    MERGE_SCHEMA,
    POINTS_SCHEMA,
    SYS_POINTS,
    SYS_TOC,
    TOC_PLAN,
    TOC_SCHEMA,
    USER_POINTS,
    clip_transcript,
    ocr_residual,
)
from vidnote.models import OcrFrame

_TRANSCRIPT_MAX = 2000
_OCR_CHARS_MAX = 500
_OCR_ITEMS_MAX = 30

SYS_VIDEO = """你是短视频内容分析师。以下给你: (1)标题与文案 (2)视频语音全文 (3)画面文字残差。
严格基于材料，不编造未出现的名词/数字。输出 JSON 字段:
theme(主题分类,≤12字), content_type(类型), one_liner(一句话,≤40字),
key_points(3-8条要点,每条≤30字, 含可验证事实), entities(人名/产品/数据,可空), hook_analysis(开头钩子描述,≤30字)。"""

USER_VIDEO = """标题文案: {description}
话题标签: {hashtags}
语音全文: {transcript}
画面残差: {ocr_residual}
请输出 JSON。"""

VIDEO_SCHEMA = {
    "type": "object",
    "properties": {
        "theme": {"type": "string"},
        "content_type": {"type": "string"},
        "one_liner": {"type": "string"},
        "key_points": {"type": "array", "items": {"type": "string"}},
        "entities": {"type": "array", "items": {"type": "string"}},
        "hook_analysis": {"type": "string"},
    },
    "required": ["theme", "content_type", "one_liner", "key_points"],
    "additionalProperties": False,
}

SYS_MAP = """你是账号分析师。以下是同一博主 {n} 条视频的结构化摘要与标题。
归纳输出 JSON 字段: theme_dist(主题分布), patterns(共性模式), tiers(分层观察), value(读者价值)。"""

SYS_REDUCE = """你是账号诊断顾问。基于分批归纳结果与账号统计 JSON，输出账号级报告。
硬性要求：数字只引用注入的 stats JSON，禁止估算；无数据的节写"样本不足"。
必须输出 JSON 对象（json_object 模式），结构:
{"markdown": "完整报告正文，Markdown 格式，含 7 节大纲：账号定位/主题矩阵/爆款特征/发布节奏/互动效能/内容质量/代表作品与建议"}"""
