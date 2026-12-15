"""《创作者经验学习手册》合成（vidnote learn）：从内容中提取可学习、可溯源的经验。

不预设创作者所属行业或固定章节。模型从视频材料中归纳主题，覆盖实践流程、问题解决、
决策依据、团队与产品经验、个人判断等跨行业知识；最终目录按当前材料的主题生成。

管线（diag_learn_notes.py 验证版转正）：
  map：转写分批 → 提取跨行业经验条目，结果落缓存
  reduce：两级半程合并（缓存）→ 终稿纯文本直连（JSON 包装超长截断即全废）
  续写：finish_reason=="length" 时从尾部上下文续写拼接（最多 2 轮）
  落盘：reports/{sec[:24]}/创作者经验学习手册.md + learn_manuals 表
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

from vidnote.domain.knowledge import (
    CAT_ORDER as _CAT_ORDER,
    FALLBACK_TITLE,
    GENERIC_TOC,
    MANUAL_NAME,
    assign_chapters as _domain_assign_chapters,
    extract_points_for_video as _domain_extract_points,
    fingerprint as _fingerprint,
    merge_points as _domain_merge_points,
    normalize_chapter_title as _norm_chapter_title,
    parse_vrange as _parse_vrange,
    plan_toc as _domain_plan_toc,
    render_manual,
    safe_filename as _safe_filename,
)

if TYPE_CHECKING:
    from vidnote.db.ports import LearningRepository

log = logging.getLogger("vidnote.learn")


def _sleep(sec: float) -> None:
    time.sleep(sec)  # 测试注入点


class FileKnowledgeCache:
    """Local filesystem adapter implementing ``vidnote.domain.knowledge.KnowledgeCache``."""

    def __init__(self, cache_dir: Path) -> None:
        self._dir = cache_dir

    def _path(self, key: str) -> Path:
        return self._dir / f"{key}.json"

    def get(self, key: str):
        cf = self._path(key)
        if not cf.exists():
            return None
        try:
            return json.loads(cf.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            log.warning("缓存损坏，重建（%s）：%s", cf.name, exc)
            cf.unlink(missing_ok=True)
            return None

    def set(self, key: str, value) -> None:
        _atomic_write(self._path(key), json.dumps(value, ensure_ascii=False))

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)


def _atomic_write(path: Path, content: str) -> None:
    """同目录临时文件 + replace，避免进程中断留下半截正式缓存。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent,
                prefix=f".{path.name}.", suffix=".tmp", delete=False) as f:
            tmp_name = f.name
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    finally:
        if tmp_name and os.path.exists(tmp_name):
            os.unlink(tmp_name)

MANUAL_NAME = "创作者经验学习手册.md"
# 留足终稿输出空间；不同模型的实际上限由服务端决定，截断时走续写流程。
_MAX_TOKENS = 32768
_TEMPERATURE = 0.2
# 对输入材料设统一字符帽，避免合并阶段意外构造过大的请求。
_NOTES_CAP = 200_000
_CACHE_SCHEMA_VERSION = 3

_MAP_SYS = ("你是严谨的经验知识抽取器。只依据用户提供的视频材料提取内容，"
            "按要求返回 JSON；markdown 字段必须包含实际提取到的条目，不得为空。")

LEARN_MAP = """你是跨行业经验整理员。下面是同一位创作者的若干条视频口播转写。创作者的行业、岗位和表达习惯未知；不要预设领域，不要只筛某一个行业的话题。目标是整理出读者能学习和复用的真实经验。

从中提取三类材料：创作者明确分享的经验、创作者的个人判断，以及为了便于学习而做的编辑归纳。每条经验可涉及以下方面，但不限制于这些类型：
- 流程与实践：事情如何推进、具体步骤、协作方式、工具或方法
- 问题与解决：问题/症状 → 已说明的原因 → 采取的做法 → 结果或验证
- 决策与权衡：当时的目标、选择、考虑因素、取舍及后果
- 产品、团队与管理：需求判断、用户价值、组织协作、带人和交付经验
- 个人经验与判断：创作者明确表达的原则、观察、数字和适用条件
- 其他值得学习的行业知识或经验

每条尽量写清：经验要点、发生背景、具体做法或推理、结果/验证、适用条件或局限、来源。
材料未说明的原因、效果或条件要写“原视频未说明”，不得自行补全。区分创作者明确说法、个人体感和你为方便阅读所做的归纳；不能把归纳包装成创作者原话或事实。不同视频观点冲突时分别保留并标明来源，不要强行统一。

要求：
1. 优先保留具体做法、案例、数字、判断依据和失败教训；空泛口号不单独收录。
2. 只在上下文足以确认时纠正语音识别错词；专有名词不确定时保留原文并标注“疑似”。
3. 每条经验末尾保留对应来源编号，格式如 (V3,V44)；编号必须来自本次输入。
4. 不因与其他条目不相关而删除有学习价值的材料；明显与经验分享无关的内容可以略过。
5. 不要为了填满上述类型而编造条目。结果用清楚、精炼的中文 Markdown。

本次输入是{start}~{end}号视频。视频列表：
{videos}

输出 JSON {{"markdown": "..."}}"""

LEARN_HALF = """你是跨行业经验知识编辑。把下面两组视频经验材料做第一轮合并（语义合并）：
- 合并实质相同的经验，合并来源编号；保留有意义的不同背景、做法、数字与结果。
- 按材料自然形成的主题组织，不使用预设行业目录。
- 保留具体步骤、工具、决策依据、适用条件、限制和失败教训，不要缩写到失去可操作性。
- 不新增原材料没有支持的结论；材料冲突时分别说明并保留来源。
- 区分创作者明确观点、个人体感与编辑归纳。每条保留来源编号（如 V3,V44）。
用简洁中文 Markdown。

{notes}
"""

LEARN_FINAL = """你是跨行业经验知识编辑。以下是同一位创作者 {total} 条有转写视频的经验材料，已完成第一轮合并。请合成一本《创作者经验学习手册》，让读者无需逐条看完视频，也能学习创作者分享的经验。

目录由材料本身决定：先识别反复出现且有学习价值的主题，再据此拟定简洁目录。不要套用固定行业目录，也不要因为创作者所属行业（如能从材料判断）而删掉其他经验。

要求：
1. 覆盖材料中有价值的流程做法、问题解决、决策权衡、产品/团队/管理经验、个人判断及其他重要主题；可按材料实际情况增删或合并章节。
2. 同一经验只集中讲一次；多条视频讲过的内容合并来源。观点变化或冲突时按来源分别呈现，不强行调和。
3. 问题解决条目尽量按“背景/症状 → 创作者说明的原因 → 做法 → 结果/验证 → 适用条件”组织。材料未说明的部分明确标注，不推测。
4. 保留数字、案例、工具和决策依据的原始语境；创作者的个人体感标明“个人经验/观点”，不要写成普遍事实。
5. 每个具体经验条目都要有来源编号（V+序号），只能使用输入中出现过的编号。不得制造经历、因果关系、结果或引用。
6. 语言清楚、便于学习和查找；删去空话但保留关键细节。根据材料量决定篇幅，不凑字数。

{notes}
"""

LEARN_CONT = """你正在续写《创作者经验学习手册》。以下是已有正文的最后部分：

{tail}

任务：从中断处继续写，衔接已有条目编号与文风，写到材料自然结束为止。只写后续内容，不要重复已有正文。用中文 markdown，直接输出正文。"""

LEARN_REPAIR = """以下是《创作者经验学习手册》全文。创作者本次有 {total} 条可用视频，合法来源编号是 V1~V{total}，
但文中出现了超出范围的来源标注（如 V{vmax}）——这些条目不可溯源，多为模型编造的泛泛内容。

任务：
1. 来源编号全部落在 V1~V{total} 范围内的条目：原样保留，一个字不改
2. 来源编号超出范围的条目：若其内容在 V1~V{total} 的其他条目中已覆盖 → 直接删除；
   若看起来有价值但无法溯源 → 同样删除（宁可少一条，不可留假来源）
3. 不新增任何内容，不改动合法条目

输出修订后的完整 markdown 全文（不要输出解释）：

{notes}"""


# ---- 知识条目提取（实现文档 K.2，T-K1.2）---------------------------------

_POINTS_BREAKER = 5   # 连续 N 条 degraded → 中止本轮（LLM 疑似不可用，复用 summarize 熔断）


def extract_points_cached(client, row: dict, full_text: str, ocrs: list, cache: Path,
                          model_identity: dict, sec_uid: str) -> tuple[str, list, bool]:
    """单视频条目提取（per-video 内容寻址缓存），委托纯领域服务。"""
    return _domain_extract_points(
        client,
        row,
        full_text,
        ocrs,
        sec_uid=sec_uid,
        model_identity=model_identity,
        cache=FileKnowledgeCache(cache),
    )


def run_points(cfg, sec_uid: str, limit: int = 0, console=None) -> dict:
    """逐条提取知识条目（T-K1.2）：增量幂等（has_points 查库判定）+ per-video 缓存。

    structured/empty 落 knowledge_points（empty 无行，靠缓存免空烧）；
    degraded（LLM 异常/解析重试耗尽）不缓存，重跑自动续传；连续 _POINTS_BREAKER
    条 degraded 熔断中止。返回五态计数 structured/empty/refused/degraded/skipped。
    """
    from dataclasses import replace

    from vidnote.config import require_llm_key
    from vidnote.nlp.client import LLMSDKFailed, LLMClient

    console = console or _quiet()
    _conn, repo = _open_repo(cfg.paths.db)
    rows = _load_rows(repo, sec_uid)
    if limit > 0:
        rows = rows[:limit]
    stats = {"structured": 0, "empty": 0, "refused": 0, "degraded": 0, "skipped": 0}
    if not rows:
        console.print("[yellow]无可用转写——先跑 vidnote extract + summarize[/yellow]")
        return stats

    lcfg = replace(cfg, llm_model=cfg.llm_model_learn or cfg.llm_model,
                   llm_base_url=cfg.llm_base_url_learn or cfg.llm_base_url)
    lkey = require_llm_key("VIDNOTE_LLM_KEY_LEARN")
    client = LLMClient(lcfg, mode="json_object", api_key=lkey)
    model_identity = {"model": lcfg.llm_model, "base_url": lcfg.llm_base_url,
                      "mode": client.mode}
    cache = cfg.paths.cache / "learn"
    cache.mkdir(parents=True, exist_ok=True)

    total = len(rows)
    consec = 0
    for i, r in enumerate(rows, 1):
        aid = str(r.get("aweme_id") or "")
        if repo.has_points(aid):
            stats["skipped"] += 1
            continue
        t = repo.get_transcript(aid) or {}
        full = str(t.get("full_text") or "")
        ocrs = repo.get_ocr(aid)
        from_cache = False
        try:
            status, pts, from_cache = extract_points_cached(
                client, r, full, ocrs, cache, model_identity, sec_uid)
        except LLMSDKFailed as exc:
            consec += 1
            log.warning("points %s 提取失败（连续 %d）：%s", aid, consec, str(exc)[:120])
            from_cache = False
            if consec >= _POINTS_BREAKER:
                stats["degraded"] += 1
                console.print(f"[red]连续 {consec} 条提取失败——疑似 LLM 不可用，"
                              "本轮中止（重跑续传）[/red]")
                break
            status, pts = "degraded", []
        else:
            consec = 0
        if status == "structured" and pts:
            repo.add_points(sec_uid, aid, f"V{i}", pts, full,
                            t.get("segments") or [], lcfg.llm_model)
        stats[status] = stats.get(status, 0) + 1
        console.print(f"  [{i}/{total}] {aid[:12]}… → {status}"
                      f"{'（缓存）' if from_cache else ''}（{len(pts)} 条）")
        _sleep(0.3)
    return stats


# ---- 条目库版手册（实现文档 K.3/K.4，T-K2.1/T-K2.2）------------------------

def plan_toc(client, rows: list[dict], cache: Path, sec_uid: str,
             console=None) -> dict | None:
    """目录规划（T-K2.2/K.4 前置），委托纯领域服务并落本地文件缓存。"""
    def _on_planned(plan: dict) -> None:
        if console:
            console.print(f"目录规划 ✓：《{plan['title']}》（{len(plan['chapters'])} 章）")

    return _domain_plan_toc(
        client,
        rows,
        sec_uid=sec_uid,
        cache=FileKnowledgeCache(cache),
        on_planned=_on_planned,
    )


def _assign_chapters(repo: LearningRepository, sec_uid: str, plan: dict | None,
                     rows: list[dict]) -> None:
    """目录 → 条目回填（K.4），委托纯领域服务。"""
    _domain_assign_chapters(repo, sec_uid, plan, rows)


def merge_points(client, repo: LearningRepository, sec_uid: str, cfg, batch_size: int = 100,
                 console=None) -> dict:
    """条目归并（K.3），委托纯领域服务并注入本地文件缓存。"""
    console = console or _quiet()
    cache = cfg.paths.cache / "learn"
    cache.mkdir(parents=True, exist_ok=True)
    model_identity = {
        "model": client.cfg.llm_model,
        "base_url": client.cfg.llm_base_url,
        "mode": client.mode,
    }
    stats = _domain_merge_points(
        client,
        repo,
        sec_uid,
        model_name=client.cfg.llm_model,
        model_identity=model_identity,
        cache=FileKnowledgeCache(cache),
        batch_size=batch_size,
    )
    if stats["merged"]:
        console.print(f"归并 ✓：{stats['merged']} 条并入 {stats['new']} 条合并条目")
    return stats


def build_kb_manual(cfg, sec_uid: str, console=None) -> Path:
    """条目库版手册（T-K2.2）：增量提取 → 动态目录 → 章节回填 → 归并 → 纯函数渲染。

    与 build_manual（map-reduce 散文版）并存，供 T-K2.3 并排对比；
    全链路增量幂等：重跑只处理新视频，渲染/归并走缓存。
    """
    from dataclasses import replace

    from vidnote.config import require_llm_key
    from vidnote.nlp.client import LLMClient

    console = console or _quiet()
    run_points(cfg, sec_uid, console=console)                    # 增量提取（幂等）
    _conn, repo = _open_repo(cfg.paths.db)
    rows = _load_rows(repo, sec_uid)
    if not rows:
        raise RuntimeError("无可用转写——先跑 vidnote extract（需要 transcripts+summaries）")

    lcfg = replace(cfg, llm_model=cfg.llm_model_learn or cfg.llm_model,
                   llm_base_url=cfg.llm_base_url_learn or cfg.llm_base_url)
    lkey = require_llm_key("VIDNOTE_LLM_KEY_LEARN")
    client = LLMClient(lcfg, mode="json_object", api_key=lkey)
    cache = cfg.paths.cache / "learn"
    cache.mkdir(parents=True, exist_ok=True)

    plan = plan_toc(client, rows, cache, sec_uid, console)
    _assign_chapters(repo, sec_uid, plan, rows)
    merge_points(client, repo, sec_uid, cfg, console=console)
    points = repo.points_for(sec_uid)                            # 仅 active
    title = (plan or {}).get("title") or FALLBACK_TITLE
    md = render_manual(points, plan, title=title)
    out_dir = cfg.paths.reports / sec_uid[:24]
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{_safe_filename(title)}.md"
    _atomic_write(path, md)
    repo.save_learn(sec_uid, lcfg.llm_model, len(rows), md, path)
    console.print(f"[bold]知识库手册已生成：{path}（{len(md)} 字）[/bold]")
    return path


def load_toc_plan(cfg, sec_uid: str) -> dict | None:
    """API 侧读取最近的目录规划缓存（kb_toc_{sec[:24]}_*.json 取 mtime 最新）。

    无缓存/损坏/结构无效 → None（端点返回无目录形态，前端按未归类呈现）。
    """
    cache = cfg.paths.cache / "learn"
    if not cache.exists():
        return None
    candidates = sorted(cache.glob(f"kb_toc_{sec_uid[:24]}_*.json"),
                        key=lambda p: p.stat().st_mtime, reverse=True)
    for cf in candidates[:1]:
        try:
            plan = json.loads(cf.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None
        if plan.get("title") and isinstance(plan.get("chapters"), list) \
                and plan["chapters"]:
            # 与 plan_toc 缓存读取路径同规则：章名归一化（DB 里的 chapter 是归一化值）
            for c in plan["chapters"]:
                c["title"] = _norm_chapter_title(c["title"])
            return plan
    return None


def build_manual(cfg, sec_uid: str, console=None) -> Path:
    """全量合成：map（缓存）→ 两级 reduce（终稿纯文本+续写）→ 落盘落库。

    learn 使用 model_learn/base_url_learn 配置；密钥优先 VIDNOTE_LLM_KEY_LEARN，未设置时
    回落到 VIDNOTE_LLM_KEY。每批成功后写入内容寻址缓存，失败批次可单独重试。
    """
    from dataclasses import replace

    from vidnote.config import require_llm_key
    from vidnote.nlp.client import LLMSDKFailed, LLMClient, _record_usage

    console = console or _quiet()
    _conn, repo = _open_repo(cfg.paths.db)
    rows = _load_rows(repo, sec_uid)
    if not rows:
        raise RuntimeError("无可用转写——先跑 vidnote extract（需要 transcripts+summaries）")

    lcfg = replace(cfg, llm_model=cfg.llm_model_learn or cfg.llm_model,
                   llm_base_url=cfg.llm_base_url_learn or cfg.llm_base_url)
    lkey = require_llm_key("VIDNOTE_LLM_KEY_LEARN")
    client = LLMClient(lcfg, mode="json_object", api_key=lkey)
    cache = cfg.paths.cache / "learn"
    cache.mkdir(parents=True, exist_ok=True)

    # ---- map：分批提取经验条目（内容寻址缓存）----
    # 每批独立指纹：只让来源内容、顺序、模型或 Prompt 变化的批次失效。
    batch_size = 19
    batches = [rows[i:i + batch_size] for i in range(0, len(rows), batch_size)]
    model_identity = {"model": lcfg.llm_model, "base_url": lcfg.llm_base_url,
                      "mode": client.mode, "temperature": _TEMPERATURE,
                      "max_tokens": _MAX_TOKENS}
    map_notes: list[str] = []
    for bi, batch in enumerate(batches, 1):
        batch_key = _fingerprint({
            "schema": _CACHE_SCHEMA_VERSION,
            "rows": batch,
            "model": model_identity,
            "system": _MAP_SYS,
            "prompt": LEARN_MAP,
        })[:20]
        cf = cache / f"learn_map_{sec_uid[:24]}_{batch_key}.json"
        cached = None
        if cf.exists():
            try:
                cached = json.loads(cf.read_text(encoding="utf-8"))["markdown"]
            except (json.JSONDecodeError, KeyError, OSError) as exc:
                # 缓存损坏（半截写入/断电）：删除重建，不崩全流程
                log.warning("learn map 缓存损坏，重建（%s）：%s", cf.name, exc)
                cf.unlink(missing_ok=True)
        if cached is not None:
            map_notes.append(cached)
            console.print(f"map {bi}/{len(batches)} ✓（缓存）")
            continue
        vid_list = "\n".join(
            f"[V{(bi - 1) * batch_size + j}] ID{r['aweme_id']} 赞{r['digg_count']} "
            f"主题{r['theme']}：{(r['description'] or '')[:50]}\n转写：{r['full_text'][:1600]}"
            for j, r in enumerate(batch, 1))
        msgs = [{"role": "system", "content": _MAP_SYS},
                {"role": "user", "content": LEARN_MAP.format(
            start=(bi - 1) * batch_size + 1,
            end=(bi - 1) * batch_size + len(batch), videos=vid_list)}]
        console.print(f"map {bi}/{len(batches)} 调用模型（本批未缓存）…")
        try:
            data, mode = client.chat_structured(
                msgs, None, purpose="map", required_nonempty=("markdown",))
        except LLMSDKFailed as exc:
            raise RuntimeError(
                f"map 第 {bi}/{len(batches)} 批调用失败；该批未写入缓存，重跑会重试本批。{exc}") from exc
        if not (data and data.get("markdown")):
            detail = "模型拒答或没有返回可用数据" if mode == "refused" else "响应未提供有效 markdown"
            raise RuntimeError(
                f"map 第 {bi}/{len(batches)} 批失败（mode={mode}）：{detail}；"
                "该批未写入缓存，修复后重跑会从此批继续。")
        _atomic_write(cf, json.dumps(data, ensure_ascii=False))
        map_notes.append(data["markdown"])
        console.print(f"map {bi}/{len(batches)} ✓（{len(data['markdown'])} 字，已缓存）")

    # ---- reduce：两级半程合并 + 终稿纯文本（防 JSON 截断）+ 续写 ----
    def _plain(prompt: str) -> tuple[str, str]:
        """纯文本直连：3 次指数退避（终稿是最贵调用，网络抖动即全断太亏）。"""
        last: Exception | None = None
        for attempt in range(3):
            try:
                resp = client.o.chat.completions.create(
                    model=lcfg.llm_model, messages=[{"role": "user", "content": prompt}],
                    temperature=_TEMPERATURE, max_tokens=_MAX_TOKENS)
                _record_usage(lcfg, lcfg.llm_model, getattr(resp, "usage", None), "reduce")
                content = resp.choices[0].message.content or ""
                reason = resp.choices[0].finish_reason or ""
                if content.strip():
                    return content, reason
                last = RuntimeError(f"空响应（finish={reason}）")
            except Exception as exc:  # noqa: BLE001
                last = exc
            wait = 5 * 2 ** attempt
            if attempt < 2:
                log.warning("learn 终稿调用失败（第 %d/3 次）：%s —— %ds 后重试",
                            attempt + 1, last, wait)
                _sleep(wait)
            else:
                log.error("learn 终稿调用失败（第 3/3 次）：%s", last)
        raise RuntimeError(f"learn 终稿调用重试耗尽: {last}") from last

    def _merge(parts: list[str], template: str, cache_name: str | None = None, **kw) -> str:
        if cache_name:
            cf = cache / cache_name
            if cf.exists():
                txt = cf.read_text(encoding="utf-8")
                if len(txt.strip()) >= 200:
                    return txt
                log.warning("learn 合并缓存损坏（过短），重建（%s）", cf.name)
                cf.unlink(missing_ok=True)
        notes = "\n\n---\n\n".join(parts)
        console.print("合并经验材料，调用模型…")
        md, reason = _plain(template.format(notes=notes[:_NOTES_CAP], **kw))
        if len(md.strip()) < 200:
            raise RuntimeError(f"合并失败：输出过短（{len(md)} 字，finish={reason}）")
        if cache_name:
            _atomic_write(cache / cache_name, md)
        return md

    # ---- reduce：≤2 批直接进终稿；否则按体量均衡切成两半各自合并（防单侧过载）----
    if len(map_notes) <= 2:
        halves = map_notes
    else:
        total = sum(len(n) for n in map_notes)
        acc, cut = 0, 1
        for i, n in enumerate(map_notes):
            acc += len(n)
            if acc * 2 >= total:        # 累计过半 → 在此切（i 前闭，i+1 起）
                cut = i + 1
                break
        half_a_key = _fingerprint({"schema": _CACHE_SCHEMA_VERSION,
                                   "parts": map_notes[:cut], "prompt": LEARN_HALF,
                                   "model": model_identity})[:20]
        half_b_key = _fingerprint({"schema": _CACHE_SCHEMA_VERSION,
                                   "parts": map_notes[cut:], "prompt": LEARN_HALF,
                                   "model": model_identity})[:20]
        halves = [_merge(map_notes[:cut], LEARN_HALF,
                         cache_name=f"learn_half_a_{sec_uid[:24]}_{half_a_key}.md"),
                  _merge(map_notes[cut:], LEARN_HALF,
                         cache_name=f"learn_half_b_{sec_uid[:24]}_{half_b_key}.md")]
    console.print("生成经验学习手册终稿，调用模型…")
    md, reason = _plain(LEARN_FINAL.format(
        notes=("\n\n---\n\n".join(halves))[:_NOTES_CAP],
        total=len(rows)))
    if len(md.strip()) < 200:
        raise RuntimeError(f"合并失败：输出过短（{len(md)} 字，finish={reason}）")
    # 输出打满上限被截断（finish=length）→ 从尾部上下文续写拼接（纯文本截断只丢尾，可续）
    for _ in range(2):
        if reason != "length":
            break
        console.print("终稿达到输出上限，调用模型续写…")
        cont, reason = _plain(LEARN_CONT.format(tail=md[-3000:]))
        md += cont
        log.info("learn 终稿截断，已续写 %d 字", len(cont))

    # 来源范围校验：reduce 有时会给条目标出 V1~V74 之外的假来源（不可溯源）→ 修复一轮
    vmax = _max_source(md)
    if vmax > len(rows):
        log.warning("终稿含越界来源（max=V%d > V%d），触发修复轮", vmax, len(rows))
        md, reason = _plain(LEARN_REPAIR.format(notes=md, total=len(rows), vmax=vmax))
        md = md.strip()
    out_dir = cfg.paths.reports / sec_uid[:24]
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / MANUAL_NAME
    _atomic_write(path, md.strip() + "\n")
    repo.save_learn(sec_uid, lcfg.llm_model, len(rows), md, path)
    console.print(f"[bold]手册已生成：{path}（{len(md)} 字）[/bold]")
    return path


def _max_source(md: str) -> int:
    """文中最大的来源编号（V<n>），半角/全角括号都识别，无标注返回 0。"""
    import re

    return max((int(m) for m in re.findall(r"[（(]V(\d+)", md)), default=0)


def _load_rows(repo: LearningRepository, sec_uid: str) -> list[dict]:
    """有转写且有摘要的视频，按赞排序（赞高≈信息密度高的排在批次前面）。"""
    return repo.learn_source_rows(sec_uid)


def _open_repo(db_path):
    from vidnote.db.repo import open_repo

    return open_repo(db_path)


def _quiet():
    from rich.console import Console

    return Console()
