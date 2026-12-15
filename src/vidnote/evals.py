"""vidnote eval：提示词/模型改动的金标准回归——改了什么，跑一测就知道有没有变坏。

- 金标准集选择：现有 degraded/refused 优先（回归最容易发生在难样本上），
  其余按赞高补足；集规模可控（默认 15）；
- **只测不落库**：summarize_video 是纯 LLM 调用，不碰 summaries 表——
  评测绝不污染生产数据；
- 产物 data/evals/eval-<ts>.json + latest.json（上一轮对比 → structured 率 delta）。

用法：改提示词/模型/截断策略 → `vidnote eval` → structured 率不降才许提交。
会真实调用 LLM（花钱），故显式触发不自动跑。

另含知识条目金标准（实现文档 K.8，P13）：
- `init_golden_template`：生成人工标注模板（视频抽样 → keywords 登记）；
- `run_golden_eval`：人工标注 vs 管线提取比对 → 召回率/编造率/漏报清单。
  召回 <80% 退出码 1——提取质量的回归门禁。
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from vidnote.nlp.client import LLMClient          # 模块级：测试注入点（monkeypatch）
from vidnote.nlp.summarize import summarize_video

log = logging.getLogger("vidnote.evals")

_HARD = ("degraded", "refused")

_GOLDEN_PASS_LINE = 0.8   # P13 判定线：召回 ≥80%


def _open_repo(db_path):
    from vidnote.db.repo import open_repo

    return open_repo(db_path)


def pick_golden(repo, size: int = 15) -> list[dict]:
    """金标准集：degraded/refused 全收（帽 = size 的一半）+ 赞高 structured 补足。"""
    rows = repo.conn.execute(
        """SELECT v.aweme_id, v.digg_count, v.description, v.hashtags, s.status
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
        meta = {"aweme_id": aid, "description": r["description"] or "", "hashtags": hashtags}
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


# ---- 知识条目金标准（实现文档 K.8，P13）------------------------------------

def _golden_path(cfg, sec_uid: str) -> Path:
    return cfg.paths.data / "evals" / f"golden_{sec_uid[:24]}.json"


def init_golden_template(cfg, sec_uid: str, size: int = 20, console=None,
                         force: bool = False) -> Path:
    """生成人工标注模板：抽 size 条视频（有条目视频 70% + 空集视频 30%）。

    抽样逻辑：召回测量主要落在"有条目"的视频上；空集视频用于验证"无干货判定"
    是否误伤真实干货（标了关键词但管线输出 0 条 → recall 直接扣分）。
    """
    gp = _golden_path(cfg, sec_uid)
    if gp.exists() and not force:
        raise RuntimeError(f"金标准文件已存在: {gp}（覆盖请加 --force）")
    _conn, repo = _open_repo(cfg.paths.db)
    rows = repo.conn.execute(
        """SELECT v.aweme_id, v.description, t.full_text
           FROM videos v
           JOIN transcripts t ON t.aweme_id = v.aweme_id
           JOIN summaries s ON s.aweme_id = v.aweme_id
           WHERE v.sec_uid = ?
           ORDER BY v.digg_count DESC, v.aweme_id ASC""", (sec_uid,)).fetchall()
    if not rows:
        raise RuntimeError("库内无可用样本（需要 transcripts + summaries）")

    with_points, empty = [], []
    for r in rows:
        r = dict(r)
        n = len([p for p in repo.points_for_video(r["aweme_id"])
                 if p["status"] in ("active", "unverified")])
        (with_points if n else empty).append((n, r))
    with_points.sort(key=lambda x: (-x[0], x[1]["aweme_id"]))

    quota_main = min(len(with_points), size - min(len(empty), size // 3))
    quota_main = max(quota_main, size - len(empty))
    picked = [r for _n, r in with_points[:quota_main]]
    picked += [r for _n, r in empty[:size - len(picked)]]
    picked = picked[:size]

    items = [{"aweme_id": r["aweme_id"], "description": (r["description"] or "")[:60],
              "hint": (r["full_text"] or "")[:120], "points": None}
             for r in picked]
    doc = {"version": 1, "sec_uid": sec_uid, "size": len(items),
           "note": "人工标注：每个视频登记『应提取』的知识点——keywords 写关键词（1~3 个，"
                   "词面出现的字面即可）。points 保持 null = 未标注（评测跳过）；"
                   "明确无干货的视频改为 []（其提取条目会按 extra 计入待复核）",
           "items": items}
    gp.parent.mkdir(parents=True, exist_ok=True)
    gp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    if console:
        console.print(f"[bold]标注模板已生成：{gp}[/bold]")
        console.print("操作：看每条的 hint/转写原文 → 在 points 里登记 "
                      '{"category": "A|B|C", "keywords": ["关键词"]}（无干货留空）')
    return gp


def run_golden_eval(cfg, sec_uid: str, console=None) -> dict:
    """人工标注 vs 管线提取比对（P13）→ 召回率 / 编造率 / 漏报清单。

    口径约定：
    - 召回 = 标注点中被提取条目（content/quote 含任一 keyword）覆盖的比例；
    - 编造率 = 提取条目中"未被标注覆盖且 quote 校验未通过"（unverified）的比例
      ——无中生有的硬证据；
    - 有转写支持但未被标注覆盖的条目列为 extra_review（多为标注遗漏），只列出
      供人工复核，不计惩罚——标注遗漏与管线编造必须分开。
    """
    gp = _golden_path(cfg, sec_uid)
    if not gp.exists():
        raise RuntimeError(
            f"金标准文件不存在: {gp}——先跑 vidnote eval-golden {sec_uid[:16]}… --init 生成模板并人工标注")
    doc = json.loads(gp.read_text(encoding="utf-8"))
    items = doc.get("items", [])
    if not any(it.get("points") for it in items):
        raise RuntimeError(
            "标注为空——在 golden 文件 items[].points 登记标准答案后再评测"
            "（null=未标注跳过；[]=明确无干货，其提取条目计入待复核）")
    _conn, repo = _open_repo(cfg.paths.db)

    from vidnote.nlp.points import _norm

    covered = total = 0
    extracted_total = extra_unverified = 0
    missed: list[dict] = []
    extra_review: list[dict] = []
    per_video: list[dict] = []
    for it in items:
        aid = it["aweme_id"]
        if it.get("points") is None:
            continue                      # null = 未标注，整条跳过
        gpts = it.get("points") or []     # [] = 明确无干货：提取条目全部按 extra 计
        extracted = [p for p in repo.points_for_video(aid)
                     if p["status"] in ("active", "unverified")]
        extracted_total += len(extracted)
        hay = [(p["id"], _norm((p["content"] or "") + " " + (p["quote"] or "")))
               for p in extracted]
        hit_ids: set[int] = set()
        for gpt in gpts:
            total += 1
            kws = [_norm(k) for k in (gpt.get("keywords") or []) if _norm(k)]
            hit_ids_k = {pid for pid, text in hay
                         if any(k in text for k in kws)}
            if hit_ids_k:
                covered += 1
                hit_ids |= hit_ids_k
            else:
                missed.append({"aweme_id": aid[:12] + "…",
                               "category": gpt.get("category"),
                               "keywords": gpt.get("keywords")})
        for p in extracted:
            if p["id"] in hit_ids:
                continue
            if p["status"] == "unverified":
                extra_unverified += 1
            elif len(extra_review) < 50:
                extra_review.append({"aweme_id": aid[:12] + "…", "id": p["id"],
                                     "content": (p["content"] or "")[:80]})
        per_video.append({"aweme_id": aid[:12] + "…",
                          "golden": len(it["points"]), "extracted": len(extracted)})

    recall = covered / total if total else 0.0
    fab_rate = extra_unverified / extracted_total if extracted_total else 0.0
    out = {"ts": int(time.time()), "sec_uid": sec_uid, "videos": len(items),
           "golden_points": total, "extracted_points": extracted_total,
           "covered": covered, "recall": round(recall, 4),
           "pass": recall >= _GOLDEN_PASS_LINE,
           "fabrication_rate": round(fab_rate, 4),
           "extra_unverified": extra_unverified,
           "extra_review_count": len(extra_review),
           "missed": missed, "extra_review": extra_review,
           "per_video": per_video}

    ev_dir = cfg.paths.data / "evals"
    ev_dir.mkdir(parents=True, exist_ok=True)
    (ev_dir / f"golden-eval-{out['ts']}.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    (ev_dir / "golden-latest.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")

    if console:
        for m in missed[:10]:
            console.print(f"  [red]漏报[/red] {m['aweme_id']} "
                          f"{m.get('category') or '?'} keywords={m['keywords']}")
        if len(missed) > 10:
            console.print(f"  … 其余 {len(missed) - 10} 条见报告 json")
        verdict = "[green]✅ 过线[/green]" if out["pass"] else "[red]❌ 未过线（<80%）[/red]"
        console.print(f"[bold]金标准召回 {recall:.1%} {verdict} ｜ "
                      f"编造率 {fab_rate:.1%}（unverified {extra_unverified}）｜ "
                      f"待复核 {len(extra_review)} 条（多为标注遗漏）[/bold]")
    return out
