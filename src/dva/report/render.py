"""报告渲染（实现文档 B.15）：本地统计表注入 + 落盘。

两件事，不多做：①把 stats JSON 渲染成 Markdown 表格插入报告头部
（数字只来自本地，禁止模型重排分布）；②`.md` + `latest.md` 双写。
"""

from __future__ import annotations

from pathlib import Path


def _pct(n: int, total: int) -> str:
    return f"{n / total * 100:.0f}%" if total else "-"


def render_stats_table(stats: dict) -> str:
    """stats JSON → Markdown 账号统计节（数字全部本地生成）。"""
    total = stats.get("video_total") or 0
    lines = [
        "## 账号统计（本地生成，模型不可修改）",
        "",
        f"- 视频总数：{total}；已摘要：{stats.get('summary_total', 0)}",
        f"- 互动：平均赞 {stats.get('avg_digg', 0)} / 最高赞 {stats.get('max_digg', 0)}"
        f" / 总播放 {stats.get('total_play', 0)}",
        f"- 平均时长：{stats.get('avg_duration', 0)}s",
    ]
    themes = stats.get("theme_dist") or []
    if themes:
        lines += ["", "| 主题 | 条数 | 占比 | 平均赞 |", "|---|---|---|---|"]
        lines += [f"| {t['theme']} | {t['n']} | {_pct(t['n'], total)} | {t['avg_digg']} |"
                  for t in themes[:12]]
    hours = stats.get("post_hours") or []
    if hours:
        lines += ["", "发布高峰时段（UTC 小时）：" + "、".join(f"{h['hour']}时({h['n']}条)" for h in hours)]
    top = stats.get("top20") or []
    if top:
        lines += ["", "### 赞数 Top 20", "", "| 标题 | 赞 | 评 | 转 | 藏 |", "|---|---|---|---|---|"]
        lines += [f"| {(r.get('desc') or '')[:30]} | {r.get('digg_count', 0)} | "
                  f"{r.get('comment_count', 0)} | {r.get('share_count', 0)} | "
                  f"{r.get('collect_count', 0)} |" for r in top]
    return "\n".join(lines) + "\n"


def render(report_md: str, stats: dict, out_dir: Path) -> Path:
    """模型 Markdown + 本地统计表 → 落盘 {out_dir}/report.md 与 latest.md 双写。"""
    full = f"{report_md.rstrip()}\n\n---\n\n{render_stats_table(stats)}\n"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "latest.md").write_text(full, encoding="utf-8")
    return out_dir / "latest.md"


def render_video_line(meta: dict, transcript: dict | None) -> str:
    """extract 骨架预览行（T3.2 保留）。"""
    if transcript:
        warn = " ⚠quality" if transcript.get("quality_warning") else ""
        preview = (transcript.get("full_text") or "")[:40]
        return f"· {meta['aweme_id']} [{transcript.get('source')}]{warn} {preview}"
    return f"· {meta['aweme_id']} [--]（无 transcript）"


def render_skeleton(stats: dict[str, int], samples: list[str]) -> str:
    """extract 结束后的骨架预览（纯文本）。"""
    head = f"== extract 骨架预览（T7.1 换正式报告）== stats={stats}"
    return "\n".join([head, *samples])
