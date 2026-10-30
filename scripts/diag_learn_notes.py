"""临时脚本：从转写库合成「学习笔记」——面向学习者的知识提取（跑完保留产出）。

与账号报告的区别：报告视角=博主（诊断账号），本脚本视角=学习者（学走经验）。
map：分批转写 → 每批提炼知识点（步骤/数字/避坑/工具，标 [Vn] 来源），结果落缓存。
reduce：两级合并（防输出截断）→ 按知识域分章 + 工具清单 + 争议对照。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "src")

from dva.config import load_config
from dva.db.repo import open_repo
from dva.nlp.client import LLMClient

SEC = "MS4wLjABAAAAHekEa4VUztBwIlXsJ4HiTooNvLgNSzvsoI3YW4FQbnwwlvgoxJz4kQMXZTYV3uk6"

cfg = load_config()
_conn, repo = open_repo(cfg.paths.db)
CACHE = cfg.paths.root / "data" / "cache"
CACHE.mkdir(parents=True, exist_ok=True)

rows = repo.conn.execute(
    """
    SELECT v.desc, v.digg_count, s.theme, s.one_liner, t.full_text
    FROM videos v
    JOIN summaries s ON s.aweme_id = v.aweme_id
    JOIN transcripts t ON t.aweme_id = v.aweme_id
    WHERE v.sec_uid = ? AND t.full_text != ''
    ORDER BY v.digg_count DESC
    """,
    (SEC,),
).fetchall()
print(f"有转写的摘要视频：{len(rows)} 条")

client = LLMClient(cfg, mode="json_object")

# ---- map：分批，结果落缓存（重跑不重复计费）----
BATCH = 19
batches = [rows[i:i + BATCH] for i in range(0, len(rows), BATCH)]
map_notes = []

MAP_PROMPT = """你是技术学习助手。下面是抖音技术博主{start}~{end}号视频的完整口播转写（附标题）。
任务：提取其中【可学习的经验/方法/技巧】，供程序员学习。要求：
1. 每条视频独立提炼：具体做法步骤、数字经验（多少表/多长时间/多少钱/多少人）、避坑点、提到的工具与模型名
2. 忽略纯生活/节日/祝福内容，但吐槽里含技术教训的要保留教训部分
3. 转写有语音识别错别字（如"阿里佩"=支付宝、"ABD"=ADB），你理解语义后用正确术语表达
4. 每个知识点末尾标注来源 (V+序号，如 (V3))
5. 用中文 markdown，直接给干货，不要客套

视频列表：
{videos}

输出 JSON {{"markdown": "..."}}"""

for bi, batch in enumerate(batches, 1):
    cache_file = CACHE / f"learn_map_{SEC[:12]}_{bi}.json"
    if cache_file.exists():
        map_notes.append(json.loads(cache_file.read_text(encoding="utf-8"))["markdown"])
        print(f"map {bi}/{len(batches)} ✓（缓存命中，不重复计费）")
        continue
    vid_list = "\n".join(
        f"[V{bi * BATCH + j - BATCH + 1}] 赞{r['digg_count']} 主题{r['theme']}：{(r['desc'] or '')[:50]}\n转写：{r['full_text'][:1600]}"
        for j, r in enumerate(batch, 1))
    msgs = [{"role": "user", "content": MAP_PROMPT.format(
        start=(bi - 1) * BATCH + 1, end=(bi - 1) * BATCH + len(batch), videos=vid_list)}]
    data, mode = client.chat_structured(msgs, None, purpose="map")
    if data and data.get("markdown"):
        cache_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        map_notes.append(data["markdown"])
        print(f"map {bi}/{len(batches)} ✓ ({len(data['markdown'])} 字，已缓存)")
    else:
        print(f"map {bi}/{len(batches)} ✗ mode={mode}")
        sys.exit(1)

# ---- reduce：两级合并（半程缓存 + 终稿纯文本输出防 JSON 截断）----
from openai import OpenAI

def _merge(parts: list[str], prompt: str, cache_name: str | None = None, **kw) -> str:
    if cache_name:
        cf = CACHE / cache_name
        if cf.exists():
            return cf.read_text(encoding="utf-8")
    notes = "\n\n---\n\n".join(parts)
    msgs = [{"role": "user", "content": prompt.format(notes=notes[:60000], **kw)}]
    # 终稿长文档走纯文本直连（JSON 包装在超长输出时截断即全废——文本截断只丢尾）
    resp = client.o.chat.completions.create(
        model=cfg.llm_model, messages=msgs, temperature=0.2, max_tokens=8192)
    from dva.nlp.client import _record_usage

    _record_usage(cfg, cfg.llm_model, getattr(resp, "usage", None), "reduce")
    md = resp.choices[0].message.content or ""
    if len(md.strip()) < 200:
        raise RuntimeError(f"合并失败：输出过短 ({len(md)} 字)")
    if cache_name:
        (CACHE / cache_name).write_text(md, encoding="utf-8")
    return md

REDUCE_HALF = """你是技术学习助手。把下面两批学习笔记做第一轮合并：只做去重（同一方法多条视频讲过合并来源如 (V3,V44)）和同主题归堆，保留全部具体数字/步骤/工具名/来源标注，不要缩写内容。用中文 markdown。

{notes}
"""
REDUCE_FINAL = """你是技术学习助手。以下是同一个技术博主{total}条视频的经验笔记（已第一轮合并，共两份）。
任务：合成一份【学习文档】：
1. 彻底去重后按知识域分章（建议：AI编程方法论与SOP / 需求理解与项目管理 / 模型选型与降智观察 / 工具与成本 / 合规与软著 / 硬件部署与运维，按实际内容调整）
2. 章内条目按 基础→进阶 排序；保留全部具体数字和工具名
3. 文末三张表：①工具/模型清单（名称+用途+博主评价）②争议/矛盾观点对照（博主前后说法不一的）③常见坑清单
4. 用中文 markdown，全文控制在 6000 字以内（宁可精炼不要注水）

{notes}
"""

half_a = _merge(map_notes[:2], REDUCE_HALF, cache_name=f"learn_half_a_{SEC[:12]}.md")
half_b = _merge(map_notes[2:], REDUCE_HALF, cache_name=f"learn_half_b_{SEC[:12]}.md")
md = _merge([half_a, half_b], REDUCE_FINAL, cache_name=f"learn_final_{SEC[:12]}.md", total=len(rows))

out = cfg.paths.root / "data" / "reports" / SEC[:20]
out.mkdir(parents=True, exist_ok=True)
dest = out / "学习笔记.md"
dest.write_text(md, encoding="utf-8")
print(f"\n✓ 学习笔记已生成：{dest}（{len(md)} 字）")
