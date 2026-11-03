"""账号级报告编排（实现文档 B.15）：map（分批归纳）→ reduce（7 节大纲）→ render 落盘。"""

from __future__ import annotations

import json
import logging

log = logging.getLogger("dva.report")


def _open_repo(db_path):
    from dva.db.repo import open_repo

    return open_repo(db_path)


def build_report(cfg, sec_uid: str, console=None) -> Path:
    """账号全量：summaries 分批 SYS_MAP 归纳 → SYS_REDUCE 出 7 节报告 → render 落盘。"""
    from dva.nlp.client import LLMClient, LLMSDKFailed
    from dva.nlp.prompts import SYS_MAP, SYS_REDUCE
    from dva.report.render import render

    console = console or _quiet()
    _conn, repo = _open_repo(cfg.paths.db)
    stats = repo.stats_for_report(sec_uid)
    summaries = _load_summaries(repo, sec_uid)
    if not summaries:
        raise RuntimeError("无 structured 摘要——先跑 dva summarize")

    client = LLMClient(cfg)
    # map：按 cfg.llm_batch 分批；单批失败落占位不炸全报告（失败批 >1/3 才中止）
    maps: list[dict] = []
    failed: list[int] = []
    batch_size = max(1, cfg.llm_batch)
    for i in range(0, len(summaries), batch_size):
        chunk = summaries[i:i + batch_size]
        try:
            data, mode = client.chat_structured(
                [{"role": "system", "content": SYS_MAP.format(n=len(chunk))},
                 {"role": "user", "content": json.dumps(chunk, ensure_ascii=False)}],
                None, model=cfg.llm_model_report, purpose="map")
        except LLMSDKFailed as exc:
            log.exception("map 第 %d 批失败：%s", i // batch_size + 1, exc)
            failed.append(i)
            maps.append({"batch": i, "raw": f"（本批归纳失败：{str(exc)[:120]}）"})
            continue
        maps.append(data or {"batch": i, "raw": "（本批归纳降级）"})
    if failed:
        if not maps or len(failed) * 3 > len(maps):
            raise RuntimeError(
                f"map 失败批过多（{len(failed)}/{len(maps)}）——中止报告生成，稍后重跑")
        log.warning("map 失败 %d/%d 批——报告带缺口生成", len(failed), len(maps))
        console.print(f"[yellow]map 失败 {len(failed)}/{len(maps)} 批——"
                      "报告带缺口生成（失败批内容缺失）[/yellow]")

    # reduce：7 节大纲，数字只引 stats
    data, mode = client.chat_structured(
        [{"role": "system", "content": SYS_REDUCE},
         {"role": "user", "content": json.dumps(
             {"batches": maps, "stats": stats}, ensure_ascii=False)}],
        None, model=cfg.llm_model_report, purpose="reduce")
    if not data or not data.get("markdown"):
        log.warning("reduce 降级（mode=%s）——报告为骨架+统计表", mode)
        markdown = "## 报告生成降级\n\n（模型未返回可用 markdown，以下为本地统计）"
    else:
        markdown = data["markdown"]

    out_dir = cfg.paths.reports / sec_uid[:24]
    path = render(markdown, stats, out_dir)
    repo.save_report(sec_uid, cfg.llm_model_report, len(summaries),
                     markdown, path)
    console.print(f"[bold]报告已生成：{path}[/bold]")
    return path


def _load_summaries(repo, sec_uid: str) -> list[dict]:
    rows = repo.conn.execute(
        """
        SELECT s.aweme_id, s.theme, s.content_type, s.one_liner, s.key_points,
               s.entities, s.hook_analysis, v.desc, v.digg_count, v.create_time
        FROM summaries s JOIN videos v ON v.aweme_id = s.aweme_id
        WHERE v.sec_uid = ? AND s.status = 'structured'
        ORDER BY v.digg_count DESC
        """,
        (sec_uid,),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        for k in ("key_points", "entities"):
            try:
                d[k] = json.loads(d[k]) if d[k] else []
            except (ValueError, TypeError):
                d[k] = []
        out.append(d)
    return out


def _quiet():
    from rich.console import Console

    return Console()
