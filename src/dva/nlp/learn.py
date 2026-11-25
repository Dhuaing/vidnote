"""《AI 编程一线实战手册》合成（dva learn）：从口播转写提取一线实战经验。

与账号级报告的区别：报告视角=博主（诊断账号，已于 2026-11-08 按用户需求移除），
本模块视角=学习者（学走经验）。产物四章：AI 编程设计（最重）/
需求理解与梳理（重）/问题→解法（重）/个人经验与判断（中）。

管线（diag_learn_notes.py 验证版转正）：
  map：转写分批 → 提取三类材料（A 设计经验/B 问题→解法/C 个人判断），结果落缓存
  reduce：两级半程合并（缓存）→ 终稿纯文本直连（JSON 包装超长截断即全废）
  续写：finish_reason=="length" 时从尾部上下文续写拼接（最多 2 轮）
  落盘：reports/{sec[:24]}/AI编程一线实战手册.md + learn_manuals 表
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
from pathlib import Path

log = logging.getLogger("dva.learn")


def _sleep(sec: float) -> None:
    time.sleep(sec)  # 测试注入点


def _fingerprint(value) -> str:
    """稳定内容指纹：缓存只在来源、Prompt、模型或结构版本变化时失效。"""
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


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

MANUAL_NAME = "AI编程一线实战手册.md"
# deepseek-flash 最大输出 393k——32k 绰绰有余（终稿约 1.5 万字≈2 万 tok，截断基本绝迹）
_MAX_TOKENS = 32768
_TEMPERATURE = 0.2
# 材料字符帽：flash 1M ctx 下 20 万字≈十几万 tok，绰绰有余；旧值 60000 会静默砍尾
_NOTES_CAP = 200_000
_CACHE_SCHEMA_VERSION = 2

# Qwen2.5-7B 等小模型在 json_object 强制模式下会「偷懒」输出空 {"markdown": ""}
# （DeepSeek 不受影响；裸调又输出纯 markdown 使 extract_json_block 失败）——
# 一句强制非空的 system 消息修掉（2026-11-16 硅基流动免费档实测 14s/批恢复正常）
_MAP_SYS = ("你是 JSON 输出引擎：markdown 键的值必须是完整正文长字符串，"
            "禁止输出空字符串、占位符或省略内容。")

LEARN_MAP = """你是 AI 工程实战经验的整理员。下面是抖音一位一线 AI 编程实战博主（带团队转AI的技术负责人）的若干条视频完整口播转写。
从中提取三类材料，供一线开发者学习：

【A 设计经验】AI 编程具体怎么设计/怎么做：方案与架构怎么定、权限怎么给、窗口怎么开、监督机制怎么搭、验收标准怎么定、SOP 与业务流程怎么设计拆解、完整的 vibe coding 工作步骤、编程思想。要具体到可直接照做。
【B 问题→解法】一线实战中真实遇到的问题：格式固定为「问题/症状 → 原因 → 具体解法 → 效果/验证」。如：Agent 跑偏、只聊不干、模型降智、需求理解偏差、系统兼容、上下文遗忘、并行失控等。
【C 个人判断】他以一线体感给出的观点和判断（带数字的优先），如效率度量、成本数字、选型原则。标注（个人经验）。

要求：
1. 只收具体干货，空泛正确的废话（如"要重视需求"没有做法）不收
2. 转写有语音识别错别字（"阿里佩"=支付宝、"ABD"=ADB、"是丢掉"=Studio），用正确术语表达
3. 每条末尾标来源 (V+序号)
4. 忽略纯生活/节日/硬件损耗/软著/账号找回内容

本次输入是{start}~{end}号视频。视频列表：
{videos}

输出 JSON {{"markdown": "..."}}"""

TOC_SPEC = """全书结构（固定，按此权重组织）：
  第一章 AI 编程怎么设计【最重】：方案设计与架构决策 / 权限与授权 / 多窗口协作 / 监督与纠偏机制 / 验收标准 / vibe coding 完整工作流步骤 / 编程思想
  第二章 需求理解与梳理【重】：怎么读需求 / 边界界定 / SOP 与业务流程拆解设计 / 需求交接（AI传AI）/ 真实数据验收
  第三章 问题→解法手册【重】：每条格式「症状 → 原因 → 具体解法 → 验证」，按主题分组
  第四章 个人经验与判断：一线体感、量化数字、选型原则（每条标注（个人经验））"""

LEARN_HALF = """你是 AI 工程实战经验整理员。把下面两批材料做第一轮合并：按【A设计经验/B问题解法/C个人判断】归类去重（同一方法多条视频讲过合并来源如 (V3,V44)），保留全部具体步骤/数字/工具名/来源，不要缩写内容。用中文 markdown。

{notes}
"""

LEARN_FINAL = """你是 AI 工程实战经验整理员。以下是一位一线 AI 编程博主 {total} 条视频的经验材料（已第一轮合并，两份）。
合成一本《AI 编程一线实战手册》：

{toc}

要求：
1. 所有材料归入对应章节，A类进第一/二章，B类进第三章，C类进第四章；重复的合并来源
2. 同一判断/规律只出现一次——后文严禁复述前文已写过的条目
3. 章内条目按 基础→进阶 排序；保留全部具体数字和工具名
4. 每条必须具体可用：有做法/有步骤/有数字；空泛废话直接删除
5. 用中文 markdown，全文 6000~9000 字，宁可精炼不注水

{notes}
"""

LEARN_CONT = """你在续写一本《AI 编程一线实战手册》。以下是已有正文的最后部分：

{tail}

任务：从中断处继续写，衔接已有条目编号与文风，写到材料自然结束为止。只写后续内容，不要重复已有正文。用中文 markdown，直接输出正文。"""

LEARN_REPAIR = """以下是一本《AI 编程一线实战手册》全文。该博主实际只有 {total} 条视频，合法来源编号是 V1~V{total}，
但文中出现了超出范围的来源标注（如 V{vmax}）——这些条目不可溯源，多为模型编造的泛泛内容。

任务：
1. 来源编号全部落在 V1~V{total} 范围内的条目：原样保留，一个字不改
2. 来源编号超出范围的条目：若其内容在 V1~V{total} 的其他条目中已覆盖 → 直接删除；
   若看起来有价值但无法溯源 → 同样删除（宁可少一条，不可留假来源）
3. 不新增任何内容，不改动合法条目

输出修订后的完整 markdown 全文（不要输出解释）：

{notes}"""


def build_manual(cfg, sec_uid: str, console=None) -> Path:
    """全量合成：map（缓存）→ 两级 reduce（终稿纯文本+续写）→ 落盘落库。

    LLM 后端分层（2026-11-16）：免费档（硅基流动 Qwen2.5-7B）过金标准（15/15）后
    可当 summarize 默认，但 learn map 实测提炼质量明显低于 deepseek-flash
    （材料空泛复述、数字全丢，reduce 无法补救）——learn 固定走
    model_learn/base_url_learn（默认 deepseek-flash），key 优先 DVA_LLM_KEY_LEARN。
    """
    from dataclasses import replace

    from dva.config import require_llm_key
    from dva.nlp.client import LLMClient, _record_usage

    console = console or _quiet()
    _conn, repo = _open_repo(cfg.paths.db)
    rows = _load_rows(repo, sec_uid)
    if not rows:
        raise RuntimeError("无可用转写——先跑 dva extract（需要 transcripts+summaries）")

    lcfg = replace(cfg, llm_model=cfg.llm_model_learn or cfg.llm_model,
                   llm_base_url=cfg.llm_base_url_learn or cfg.llm_base_url)
    lkey = require_llm_key("DVA_LLM_KEY_LEARN")
    client = LLMClient(lcfg, mode="json_object", api_key=lkey)
    cache = cfg.paths.cache / "learn"
    cache.mkdir(parents=True, exist_ok=True)

    # ---- map：分批提取三类材料（内容寻址缓存）----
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
            f"主题{r['theme']}：{(r['desc'] or '')[:50]}\n转写：{r['full_text'][:1600]}"
            for j, r in enumerate(batch, 1))
        msgs = [{"role": "system", "content": _MAP_SYS},
                {"role": "user", "content": LEARN_MAP.format(
            start=(bi - 1) * batch_size + 1,
            end=(bi - 1) * batch_size + len(batch), videos=vid_list)}]
        data, mode = client.chat_structured(msgs, None, purpose="map")
        if not (data and data.get("markdown")):
            raise RuntimeError(f"map 第 {bi} 批失败（mode={mode}）")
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
            log.warning("learn 终稿调用失败（第 %d 次）：%s —— %ds 后重试",
                        attempt + 1, last, wait)
            _sleep(wait)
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
    md, reason = _plain(LEARN_FINAL.format(
        notes=("\n\n---\n\n".join(halves))[:_NOTES_CAP],
        total=len(rows), toc=TOC_SPEC))
    if len(md.strip()) < 200:
        raise RuntimeError(f"合并失败：输出过短（{len(md)} 字，finish={reason}）")
    # 输出打满上限被截断（finish=length）→ 从尾部上下文续写拼接（纯文本截断只丢尾，可续）
    for _ in range(2):
        if reason != "length":
            break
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


def _load_rows(repo, sec_uid: str) -> list[dict]:
    """有转写且有摘要的视频，按赞排序（赞高≈信息密度高的排在批次前面）。"""
    rows = repo.conn.execute(
        """
        SELECT v.aweme_id, v.desc, v.digg_count, s.theme, t.full_text
        FROM videos v
        JOIN summaries s ON s.aweme_id = v.aweme_id
        JOIN transcripts t ON t.aweme_id = v.aweme_id
        WHERE v.sec_uid = ? AND t.full_text != '' AND s.status = 'structured'
        ORDER BY v.digg_count DESC, v.aweme_id ASC
        """,
        (sec_uid,),
    ).fetchall()
    return [dict(r) for r in rows]


def _open_repo(db_path):
    from dva.db.repo import open_repo

    return open_repo(db_path)


def _quiet():
    from rich.console import Console

    return Console()
