"""dva eval：提示词/模型改动的金标准回归——改了什么，跑一测就知道有没有变坏。

- 金标准集选择：现有 degraded/refused 优先（回归最容易发生在难样本上），
  其余按赞高补足；集规模可控（默认 15）；
- **只测不落库**：summarize_video 是纯 LLM 调用，不碰 summaries 表——
  评测绝不污染生产数据；
- 产物 data/evals/eval-<ts>.json + latest.json（上一轮对比 → structured 率 delta）。

用法：改提示词/模型/截断策略 → `dva eval` → structured 率不降才许提交。
会真实调用 LLM（花钱），故显式触发不自动跑。
"""

from __future__ import annotations

import json
import logging
import time

from dva.nlp.client import LLMClient          # 模块级：测试注入点（monkeypatch）
from dva.nlp.summarize import summarize_video

log = logging.getLogger("dva.evals")

_HARD = ("degraded", "refused")


def _open_repo(db_path):
    from dva.db.repo import open_repo

    return open_repo(db_path)


def pick_golden(repo, size: int = 15) -> list[dict]:
    """金标准集：degraded/refused 全收（帽 = size 的一半）+ 赞高 structured 补足。"""
    rows = repo.conn.execute(
        """SELECT v.aweme_id, v.digg_count, v.desc, v.hashtags, s.status
           FROM videos v
           JOIN transcripts t ON t.aweme_id = v.aweme_id
           JOIN summaries s ON s.aweme_id = v.aweme_id
           ORDER BY CASE WHEN s.status IN ('degraded', 'refused') THEN 0 ELSE 1 END,
                    v.digg_count DESC""").fetchall()
    hard = [dict(r) for r in rows if r["status"] in _HARD][: size // 2 or 1]
    easy = [dict(r) for r in rows if r["status"] == "structured"][: size - len(hard)]
    return hard + easy


def run_eval(cfg, size: int = 15, console=None) -> dict:
    """对金标准集 fresh 跑 summarize_video（不落库）→ 三态统计 + 与上轮对比。"""
    _conn, repo = _open_repo(cfg.paths.db)
    picks = pick_golden(repo, size)
    if not picks:
        raise RuntimeError("库内无可评测样本（需要 transcripts + summaries）")

    client = LLMClient(cfg)
    results: dict[str, str] = {}
    latency: list[float] = []
    for r in picks:
        aid = r["aweme_id"]
        try:
            hashtags = json.loads(r["hashtags"]) if r["hashtags"] else []
        except json.JSONDecodeError:
            hashtags = []
        meta = {"aweme_id": aid, "desc": r["desc"] or "", "hashtags": hashtags}
        t0 = time.perf_counter()
        status, _obj = summarize_video(client, meta, repo.get_transcript(aid),
                                       repo.get_ocr(aid), cfg)
        latency.append(time.perf_counter() - t0)
        results[aid] = status

    stats = {s: sum(1 for v in results.values() if v == s)
             for s in ("structured", "degraded", "refused")}
    rate = stats["structured"] / len(picks)
    out = {"ts": int(time.time()), "size": len(picks),
           "structured_rate": round(rate, 4), "stats": stats,
           "latency_avg_s": round(sum(latency) / len(latency), 1),
           "results": results}

    ev_dir = cfg.paths.data / "evals"
    ev_dir.mkdir(parents=True, exist_ok=True)
    latest = ev_dir / "latest.json"
    out["delta_structured_rate"] = None
    if latest.exists():
        try:
            prev = json.loads(latest.read_text(encoding="utf-8"))
            out["delta_structured_rate"] = round(rate - prev["structured_rate"], 4)
        except (json.JSONDecodeError, KeyError, OSError):
            log.warning("上轮 eval 结果读取失败（损坏），跳过对比")

    (ev_dir / f"eval-{out['ts']}.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    latest.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")

    if console is not None:
        for aid, st in results.items():
            console.print(f"  {aid} → {st}")
        d = out["delta_structured_rate"]
        trend = "（首轮，无对比）" if d is None else f"（对比上轮 {d:+.1%}）"
        console.print(f"[bold]金标准 structured 率 {rate:.1%} {trend}"
                      f"——不劣化才许提交[/bold]")
    return out
