"""核心数据模型与解析收口（实现文档 B.2）。

约定：所有"抖音字段 → 模型"的解析都是这里的**纯函数**；
单条解析失败记日志跳过，绝不让整页失败（数据丢失 < 流程中断）。
"""

from __future__ import annotations

import logging
import re
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field

log = logging.getLogger("vidnote.models")

# 话题标签：# 后跟中文/字母数字/·/-，到空白、另起 # 或行尾为止
_HASHTAG_RE = re.compile(r"#([\w\u4e00-\u9fff·\-]+)")


class Step(str, Enum):
    """任务状态机工序（task_state.step）。"""

    DISCOVER = "discover"
    CAPTION = "caption"
    ASR = "asr"
    OCR = "ocr"
    SUMMARY = "summary"


class Segment(BaseModel):
    start: float
    end: float
    text: str


class BlogMeta(BaseModel):
    sec_uid: str
    nickname: str = ""
    signature: str = ""
    follower_count: int = 0
    aweme_count: int = 0
    raw: dict[str, Any] = Field(default_factory=dict)


class VideoMeta(BaseModel):
    aweme_id: str
    sec_uid: str = ""
    description: str = ""
    hashtags: list[str] = Field(default_factory=list)
    create_time: int = 0  # unix 秒
    duration: int = 0  # 秒
    aweme_type: int = 0  # 0/2=视频 68=图集；派生判断见 is_gallery
    stats: dict[str, int] = Field(default_factory=dict)
    raw: dict[str, Any] = Field(default_factory=dict)

    @property
    def is_gallery(self) -> bool:
        """图集/纯图：aweme_type=68 或 raw 里 images 非空。"""
        if self.aweme_type == 68:
            return True
        return bool((self.raw or {}).get("images"))

    @classmethod
    def from_raw(cls, aw: dict, sec_uid: str = "") -> "VideoMeta":
        desc = str(aw.get("desc") or "")
        stats_raw = aw.get("statistics") or {}
        stats = {
            k: int(stats_raw.get(k) or 0)
            for k in ("digg_count", "comment_count", "share_count", "collect_count", "play_count")
        }
        dur_raw = (aw.get("video") or {}).get("duration") or 0
        # 抖音 duration 单位历史上一度是 ms；>1000 视为 ms 归一
        duration = int(dur_raw // 1000) if dur_raw > 1000 else int(dur_raw)
        return cls(
            aweme_id=str(aw.get("aweme_id") or ""),
            sec_uid=sec_uid or str(((aw.get("author") or {}).get("sec_uid")) or ""),
            description=desc,
            hashtags=_HASHTAG_RE.findall(desc),
            create_time=int(aw.get("create_time") or 0),
            duration=max(0, duration),
            aweme_type=int(aw.get("aweme_type") or 0),
            stats=stats,
            raw=aw,
        )

    @classmethod
    def safe_from_raw(cls, aw: dict, sec_uid: str = "") -> "VideoMeta | None":
        """解析容错：单条失败返回 None（由调用方记日志跳过）。"""
        if not (aw or {}).get("aweme_id"):
            return None
        try:
            return cls.from_raw(aw, sec_uid)
        except Exception as exc:  # noqa: BLE001 —— 边界层容错
            log.warning("aweme %s 解析失败: %s", (aw or {}).get("aweme_id"), exc)
            return None


class Transcript(BaseModel):
    aweme_id: str
    source: Literal["caption", "asr"]
    lang: str = "zh"
    full_text: str = ""
    segments: list[Segment] = Field(default_factory=list)
    srt_path: str = ""
    quality_warning: bool = False  # 幻觉截断/频繁重复等标记


class OcrFrame(BaseModel):
    t: float  # 出现时间（秒）
    text: str
    conf: float = 0.0


class VideoSummary(BaseModel):
    """LLM 结构化输出目标 schema。"""

    model_config = {"extra": "ignore"}

    theme: str
    content_type: str
    one_liner: str
    key_points: list[str] = Field(default_factory=list)
    entities: list[str] = Field(default_factory=list)
    hook_analysis: str = ""


class SummaryDegraded(BaseModel):
    """结构化失败时的降级终态（实现文档 B.13：拒答与解析失败都是合法终态）。"""

    aweme_id: str
    text: str
    mode: Literal["degraded", "refused"]


class PointDraft(BaseModel):
    """知识条目提取输出目标 schema（实现文档 K.1/K.2）。

    quote：≤30 字转写原文片段，LLM 须**原样照抄**（含错别字——content 才用正确
    术语），空 = 视频级条目。quote 校验与时间戳定位在 repo.add_points 落库时
    进行（nlp/points.verify_quote），编造引句在入库前即被拦为 unverified。
    """

    model_config = {"extra": "ignore"}

    category: Literal["A", "B", "C"]
    content: str = Field(min_length=1)
    quote: str = ""
    difficulty: str = ""   # 入门/进阶/高级；落库时白名单归一（非法值归"进阶"）


def parse_post_page(entry: dict) -> tuple[list[VideoMeta], bool]:
    """aweme/post 响应 → (视频列表, has_more)。解析唯一收口，纯函数。"""
    items: list[VideoMeta] = []
    for aw in entry.get("aweme_list") or []:
        m = VideoMeta.safe_from_raw(aw)
        if m:
            items.append(m)
    has_more = bool(entry.get("has_more"))
    return items, has_more


def parse_detail(aweme_detail: dict) -> VideoMeta | None:
    """aweme/detail 响应 → 单条 VideoMeta（也接受裸 aweme dict，fresh_detail 直取后可丢入）。

    纯函数；容错约定与 parse_post_page 一致：解析失败返回 None，绝不让调用方流程中断。
    """
    aw = (aweme_detail or {}).get("aweme_detail") or aweme_detail or {}
    return VideoMeta.safe_from_raw(aw)


def parse_profile(entry: dict) -> BlogMeta | None:
    """user/profile 响应 → BlogMeta（解析收口，纯函数；失败返回 None）。"""
    u = (entry or {}).get("user") or {}
    if not u.get("sec_uid"):
        return None
    return BlogMeta(
        sec_uid=str(u["sec_uid"]),
        nickname=str(u.get("nickname") or ""),
        signature=str(u.get("signature") or ""),
        follower_count=int(u.get("follower_count") or 0),
        aweme_count=int(u.get("aweme_count") or 0),
        raw=u,
    )
