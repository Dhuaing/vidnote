"""体检报告（vidnote retro）：运行证据 → 迭代简报——自我迭代飞轮的工单来源。

只读聚合四类证据，不改库不触网不花 LLM 钱：
- task_state：工序三态分布 + error 明细（哪一步、什么错、多少条）；
- summaries：structured/degraded/refused 三态（质量信号）；
- llm_usage.jsonl：窗口内调用数/token/成本（按 purpose 分列，复用三档计价）；
- data 体积：media 残留（wav/帧）、cache（detail/learn/srt）。

产出 docs/迭代简报/retro-<时间戳>.md（仓库根无 docs 时落 data/），
控制台打印要点。设计原则：只诊断不动手——修复动作写成「建议工单」，
由人或 AI 编程会话决定是否执行。
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("vidnote.retro")


def _row_cost(row: dict) -> float:
    """单条用量流水 → 成本（¥），复用 client 三档计价。"""
    from vidnote.nlp.client import _OFF, _PEAK, _is_peak

    p = _PEAK if _is_peak(row["ts"]) else _OFF
    hit = row.get("cache_hit_tokens") or 0
    cin = (row.get("prompt_tokens") or 0) - hit
    return (hit * p["hit"] + cin * p["in"]
            + (row.get("completion_tokens") or 0) * p["out"]) / 1e6


def _usage_window(cfg, since: int) -> dict:
    """llm_usage.jsonl → 窗口内按 purpose 聚合（次数/token/成本）。"""
    path = cfg.paths.cache / "llm_usage.jsonl"
    by_purpose: dict[str, dict] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue  # 单行坏不炸报告
            if row.get("ts", 0) < since:
                continue
            d = by_purpose.setdefault(row.get("purpose", "?"),
                                      {"calls": 0, "in": 0, "out": 0, "cost": 0.0})
            d["calls"] += 1
            d["in"] += row.get("prompt_tokens") or 0
            d["out"] += row.get("completion_tokens") or 0
            d["cost"] += _row_cost(row)
    for d in by_purpose.values():
        d["cost"] = round(d["cost"], 4)
    return by_purpose


def _dir_stats(p: Path) -> tuple[int, float]:
    """目录 → (文件数, MB)。不存在返回 (0, 0)。"""
    if not p.exists():
        return 0, 0.0
    n, total = 0, 0
    for f in p.rglob("*"):
        if f.is_file():
            n += 1
            total += f.stat().st_size
    return n, round(total / 2**20, 1)


def _suggestions(task_counts: dict, sum_counts: dict, wav: tuple, usage: dict,
                 probe: dict | None = None) -> list[str]:
    """规则化建议工单：每条可执行、带命令。"""
    out: list[str] = []
    if probe and any(d["status"] == "fail" for d in probe["layers"].values()):
        bad = sorted(k for k, d in probe["layers"].items() if d["status"] == "fail")
        out.append(f"[P0] 依赖体检有失败层（{', '.join(bad)}）——先 `vidnote probe` 看明细"
                   "定位，别急着跑批")
    n_err = sum(n for (step, st), n in task_counts.items() if st == "error")
    if n_err:
        steps = sorted({step for (step, st), n in task_counts.items()
                        if st == "error" and n})
        out.append(f"[P1] task_state 有 **{n_err} 条 error**（step: {', '.join(steps)}）"
                   f"→ `vidnote extract --retry-errors` 重置后 `vidnote extract` 续跑")
    n_bad = sum_counts.get("degraded", 0) + sum_counts.get("refused", 0)
    if n_bad:
        out.append(f"[P2] summaries 有 **{n_bad} 条 degraded/refused**（幂等不自动重跑）"
                   f"→ 抽查 one_liner 定性；提示词改动后先 `vidnote eval` 金标准回归")
    if wav[0]:
        out.append(f"[P3] media 残留 **{wav[0]} 个 wav（{wav[1]} MB）**"
                   f"→ `vidnote clean media --yes`")
    if usage:
        total_cost = sum(d["cost"] for d in usage.values())
        out.append(f"[FYI] 窗口内 LLM 调用 {sum(d['calls'] for d in usage.values())} 次，"
                   f"≈¥{total_cost:.2f}（明细见下）——只记录，不构成工单")
    if not out:
        out.append("本周期无异常信号——没有待办工单。")
    return out


def build_retro(cfg, days: int = 7, console=None) -> Path:
    """聚合运行证据 → 迭代简报 markdown。返回报告路径。"""
    from vidnote.db.repo import open_repo

    _conn, repo = open_repo(cfg.paths.db)
    since = int(time.time()) - days * 86400
    now = datetime.now(timezone(timedelta(hours=8)))

    # ---- task_state：工序三态 + error 明细 ----
    task_counts: dict[tuple[str, str], int] = {}
    for r in repo.conn.execute(
            "SELECT step, status, COUNT(*) n FROM task_state GROUP BY step, status"):
        task_counts[(r["step"], r["status"])] = r["n"]
    err_rows = repo.conn.execute(
        """SELECT step, substr(error, 1, 80) msg, COUNT(*) n, MIN(aweme_id) sample_aid
           FROM task_state WHERE status='error'
           GROUP BY step, substr(error, 1, 80) ORDER BY n DESC LIMIT 8""").fetchall()

    # ---- summaries 三态 ----
    sum_counts = {r["status"]: r["n"] for r in repo.conn.execute(
        "SELECT status, COUNT(*) n FROM summaries GROUP BY status")}

    # ---- 覆盖率（每博主）----
    cov = repo.conn.execute(
        """SELECT v.sec_uid, COUNT(DISTINCT v.aweme_id) videos,
                  COUNT(DISTINCT t.aweme_id) transcribed
           FROM videos v LEFT JOIN transcripts t ON t.aweme_id = v.aweme_id
           GROUP BY v.sec_uid""").fetchall()

    # ---- 用量与体积 ----
    usage = _usage_window(cfg, since)
    wav_n = len(list(cfg.paths.media.glob("*.wav"))) if cfg.paths.media.exists() else 0
    wav_mb = round(sum(f.stat().st_size for f in cfg.paths.media.glob("*.wav")) / 2**20, 1)
    media_n, media_mb = _dir_stats(cfg.paths.media)
    detail_n = len(list((cfg.paths.cache / "detail").glob("*.json"))) \
        if (cfg.paths.cache / "detail").exists() else 0
    learn_n = len(list((cfg.paths.cache / "learn").glob("*.json"))) \
        if (cfg.paths.cache / "learn").exists() else 0

    wav = (wav_n, wav_mb)
    probe = None
    probe_path = cfg.paths.data / "probe-latest.json"
    if probe_path.exists():
        try:
            probe = json.loads(probe_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            log.warning("probe-latest.json 损坏，简报跳过依赖体检节")
    tips = _suggestions(task_counts, sum_counts, wav, usage, probe)

    # ---- 组装 markdown ----
    L: list[str] = []
    L.append(f"# 迭代简报 retro-{now:%Y-%m-%d %H:%M}（窗口 {days} 天）\n")
    L.append("## 建议工单\n")
    L.extend(f"- {t}" for t in tips)
    L.append("\n## 工序状态（task_state 全量）\n")
    L.append("| step | status | 条数 |")
    L.append("| --- | --- | --- |")
    for (step, st), n in sorted(task_counts.items()):
        L.append(f"| {step} | {st} | {n} |")
    if err_rows:
        L.append("\n### error 明细（top 8）\n")
        L.append("| step | 报错（前 80 字） | 条数 | 样本 aweme_id |")
        L.append("| --- | --- | --- | --- |")
        for r in err_rows:
            L.append(f"| {r['step']} | {r['msg']} | {r['n']} | {r['sample_aid']} |")
    L.append("\n## 摘要三态（summaries 全量）\n")
    L.append("| status | 条数 |")
    L.append("| --- | --- |")
    for st in ("structured", "degraded", "refused"):
        L.append(f"| {st} | {sum_counts.get(st, 0)} |")
    L.append("\n## 转写覆盖（每博主）\n")
    L.append("| sec_uid | 视频数 | 已转写 |")
    L.append("| --- | --- | --- |")
    for r in cov:
        L.append(f"| {r['sec_uid'][:24]}… | {r['videos']} | {r['transcribed']} |")
    L.append(f"\n## LLM 用量（近 {days} 天）\n")
    if usage:
        L.append("| purpose | 次数 | 输入 tok | 输出 tok | 成本 ¥ |")
        L.append("| --- | --- | --- | --- | --- |")
        for purpose, d in sorted(usage.items()):
            L.append(f"| {purpose} | {d['calls']} | {d['in']} | {d['out']} | {d['cost']} |")
    else:
        L.append(f"（近 {days} 天无调用记录）")
    L.append("\n## 数据体积\n")
    L.append(f"- media：{media_n} 文件 / {media_mb} MB（其中 wav {wav_n} 个 / {wav_mb} MB）")
    L.append(f"- cache：detail {detail_n} 个 / learn {learn_n} 个")
    if probe:
        from datetime import datetime as _dt

        L.append("\n## 依赖体检（最近一次 vidnote probe）\n")
        L.append(f"时间：{_dt.fromtimestamp(probe['ts']).strftime('%Y-%m-%d %H:%M')}\n")
        for layer, d in probe["layers"].items():
            mark = {"ok": "✅", "fail": "❌", "skip": "⚠️ 跳过"}.get(d["status"], d["status"])
            L.append(f"- {mark} **{layer}**：{d['msg']}")
    L.append("\n---\n\n*本报告由 `vidnote retro` 自动生成——只诊断不动手，工单执行由人/AI 决定。*")

    # ---- 落盘：仓库 docs 优先（进 git），否则 data ----
    out_dir = cfg.paths.root / "docs" / "迭代简报"
    if not (cfg.paths.root / "docs").exists():
        out_dir = cfg.paths.data / "迭代简报"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"retro-{now:%Y%m%d-%H%M%S}.md"
    path.write_text("\n".join(L) + "\n", encoding="utf-8")

    if console is not None:
        for t in tips:
            console.print(t)
        console.print(f"[bold]简报已生成：{path}[/bold]")
    return path
