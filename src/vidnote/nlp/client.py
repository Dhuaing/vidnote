"""LLM 客户端（实现文档 B.13）：能力探测三档 + 结构化调用 + 重试/降级。

- 能力档位：json_schema > json_object > prompt_fallback（探测一次，7 天缓存）；
- chat_structured：3 次指数退避（请求错误/无效 JSON/字段校验失败）→ LLMSDKFailed；
- 拒答也是合法终态：(None, "refused")，调用方落 SummaryDegraded，不重试到死。
- 消费方约定：拒答返回 (None, "refused")；无效响应重试耗尽后抛 LLMSDKFailed，由消费方落降级或停止。
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path

from vidnote.config import require_llm_key

log = logging.getLogger("vidnote.llm")

CAP_ORDER = ("json_schema", "json_object", "prompt_fallback")
_CAPS_TTL = 7 * 86400

_FENCE_RE = re.compile(r"```(?:json)?\s*(.+?)```", re.S)


class LLMSDKFailed(RuntimeError):
    """重试耗尽仍失败（配置/网络/限流）。"""


class LLMRefused(RuntimeError):
    """模型安全策略拒答（合法终态，不重试）。"""


def _sleep(sec: float) -> None:
    time.sleep(sec)  # 测试注入点


def extract_json_block(txt: str | None) -> dict | None:
    """```json 围栏 → 优先；否则全文/首尾大括号截取；解析失败 → None。"""
    if not txt:
        return None
    m = _FENCE_RE.search(txt)
    cand = m.group(1) if m else txt
    try:
        return json.loads(cand)
    except (json.JSONDecodeError, TypeError):
        i, j = cand.find("{"), cand.rfind("}")
        if 0 <= i < j:
            try:
                return json.loads(cand[i:j + 1])
            except json.JSONDecodeError:
                pass
    return None


def probe_and_cache(cfg, force: bool = False) -> str:
    """探测能力档位并缓存（data/cache/llm_caps.json，7 天 TTL）。探测失败上抛（配置问题要响）。"""
    cache: Path = cfg.paths.cache / "llm_caps.json"
    if not force and cache.exists():
        try:
            caps = json.loads(cache.read_text("utf-8"))
            if time.time() - caps.get("ts", 0) < _CAPS_TTL and caps.get("mode") in CAP_ORDER:
                return caps["mode"]
        except (json.JSONDecodeError, OSError):
            log.warning("llm_caps.json 损坏，重新探测")

    from openai import OpenAI

    client = OpenAI(base_url=cfg.llm_base_url, api_key=require_llm_key())
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}},
              "required": ["ok"], "additionalProperties": False}
    for mode in CAP_ORDER:
        try:
            kwargs: dict = {}
            if mode == "json_schema":
                kwargs["response_format"] = {"type": "json_schema", "json_schema": {
                    "name": "probe", "strict": True, "schema": schema}}
            elif mode == "json_object":
                kwargs["response_format"] = {"type": "json_object"}
            resp = client.chat.completions.create(
                model=cfg.llm_model, temperature=0,
                messages=[{"role": "user", "content": '返回 {"ok": true} 的 JSON'}],
                **kwargs)
            data = extract_json_block(resp.choices[0].message.content)
            _record_usage(cfg, cfg.llm_model, getattr(resp, "usage", None), "probe")
            if data and data.get("ok") is True:
                cfg.paths.cache.mkdir(parents=True, exist_ok=True)
                cache.write_text(json.dumps({"mode": mode, "ts": int(time.time())}),
                                 encoding="utf-8")
                log.info("LLM 能力档位: %s", mode)
                return mode
        except Exception as exc:  # noqa: BLE001 —— 本档不支持 → 试下一档
            log.info("能力探测 %s 档失败: %s", mode, str(exc)[:120])
    raise LLMSDKFailed("三档能力探测全部失败（检查 VIDNOTE_LLM_KEY/base_url）")


class LLMClient:
    """OpenAI 兼容客户端。所有消费方经 chat_structured，拿 (data, mode)。"""

    def __init__(self, cfg, mode: str | None = None, api_key: str | None = None):
        from openai import OpenAI

        self.cfg = cfg
        self.o = OpenAI(base_url=cfg.llm_base_url, api_key=api_key or require_llm_key())
        self.mode = mode or probe_and_cache(cfg)
        # Hosted usage ledger hook: receives one dict per billable call.
        self.usage_sink = None

    def chat_structured(self, msgs: list[dict], schema: dict | None,
                        model: str | None = None, purpose: str = "video",
                        max_tokens: int | None = None,
                        required_nonempty: tuple[str, ...] = ()) -> tuple[dict | None, str]:
        """消息 + JSON schema → (data, mode)。请求/JSON/字段校验失败均重试 3 次。

        被内容安全策略拒绝时返回 (None, "refused")；required_nonempty 用于要求指定
        字段为非空字符串，避免把语法正确但无有效内容的 JSON 当作成功结果。

        purpose：用途标记（probe/video/map/reduce），随 usage 记账（P9/P13）。
        max_tokens：长输出场景显式抬高（默认 4k，长文档合并会被截断）。
        """
        model = model or self.cfg.llm_model
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                kwargs: dict = {}
                if max_tokens:
                    kwargs["max_tokens"] = max_tokens
                if self.mode == "json_schema" and schema:
                    kwargs["response_format"] = {"type": "json_schema", "json_schema": {
                        "name": "resp", "strict": True, "schema": schema}}
                elif self.mode == "json_object":
                    kwargs["response_format"] = {"type": "json_object"}
                resp = self.o.chat.completions.create(
                    model=model, messages=msgs, temperature=0.2, **kwargs)
                _record_usage(self.cfg, model, getattr(resp, "usage", None), purpose,
                              getattr(self, "usage_sink", None))
                choice = resp.choices[0]
                message = choice.message
                content = message.content
                finish = getattr(choice, "finish_reason", None) or ""
                if finish == "content_filter" or getattr(message, "refusal", None):
                    return None, "refused"  # 拒答：合法终态
                if not content or not content.strip():
                    raise ValueError(f"模型返回空内容（finish={finish or 'unknown'}）")
                data = extract_json_block(content)
                if data is None:
                    raise ValueError(
                        f"响应无法解析为 JSON（字符数={len(content)}，finish={finish or 'unknown'}）")
                if not isinstance(data, dict):
                    raise ValueError("响应 JSON 顶层不是对象")
                for field in required_nonempty:
                    value = data.get(field)
                    if not isinstance(value, str) or not value.strip():
                        raise ValueError(f"响应缺少非空字符串字段 {field!r}")
                return data, self.mode
            except LLMRefused:
                return None, "refused"
            except Exception as exc:  # noqa: BLE001 —— 限流/网络/SDK 错 → 退避重试
                last_error = exc
                log.warning("chat 失败（第 %d/3 次）: %s", attempt + 1, str(exc)[:150])
                if attempt < 2:
                    _sleep(2 ** attempt * 5)
        raise LLMSDKFailed(f"重试 3 次耗尽；最后错误：{last_error}") from last_error


def _cost_microunits(cfg, model: str, row: dict) -> int:
    """同一套三档计价，换算成 1e-6 元；免费档模型记 0。"""
    if model in _FREE_MODELS:
        return 0
    if any((cfg.llm_price_hit, cfg.llm_price_in, cfg.llm_price_out)):
        p = {"hit": cfg.llm_price_hit or cfg.llm_price_in,
             "in": cfg.llm_price_in, "out": cfg.llm_price_out}
    else:
        p = _PEAK if _is_peak(int(row.get("ts") or 0)) else _OFF
    hit = int(row.get("cache_hit_tokens") or 0)
    miss = max(0, int(row.get("prompt_tokens") or 0) - hit)
    out = int(row.get("completion_tokens") or 0)
    yuan = hit / 1e6 * p["hit"] + miss / 1e6 * p["in"] + out / 1e6 * p["out"]
    return int(round(yuan * 1e6))


def _record_usage(cfg, model: str, usage, purpose: str, sink=None) -> None:
    """P9/P13 用量记账：逐调用追加 data/cache/llm_usage.jsonl。

    只记 token（价格会变，成本换算放读取侧）；usage 缺失（部分兼容端）跳过不记账。
    缓存命中 token（DeepSeek prompt_cache_hit_tokens）单记——计价差 50~100 倍。
    """
    if usage is None or not getattr(usage, "prompt_tokens", None):
        return
    row = {"ts": int(time.time()), "model": model, "purpose": purpose,
           "prompt_tokens": int(usage.prompt_tokens),
           "cache_hit_tokens": int(getattr(usage, "prompt_cache_hit_tokens", 0) or 0),
           "completion_tokens": int(usage.completion_tokens or 0)}
    row["cost_microunits"] = _cost_microunits(cfg, model, row)
    if sink is not None:
        try:
            sink(dict(row))
        except Exception:  # noqa: BLE001 —— 记账失败绝不打断模型主流程
            log.warning("usage sink 记录失败（不影响主流程）")
    try:
        cfg.paths.cache.mkdir(parents=True, exist_ok=True)
        with (cfg.paths.cache / "llm_usage.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        log.warning("usage 记账写盘失败（不影响主流程）")


# DeepSeek flash 牌价（2026-10 官方文档，¥/M）：高峰=工作日 9-12/14-18（北京时间），
# 空闲时段（含周末全天）一律半价。价格可能变动，可在 data/config.toml 覆盖。
_PEAK = {"hit": 0.04, "in": 2.0, "out": 8.0}
_OFF = {"hit": 0.02, "in": 1.0, "out": 4.0}

# 免费档模型（单价 ¥0）：硅基流动常驻免费名单（2026-11 快照，openrouter :free 同理）。
# 用途：usage_summary 成本换算跳过计价——免费调用被按 DeepSeek 牌价折算会虚报成本。
# 名单会变（模型下线/转付费），换模型时对照 siliconflow.cn/pricing 更新。
_FREE_MODELS = frozenset({
    "Qwen/Qwen2.5-7B-Instruct", "Qwen/Qwen3-8B", "Qwen/Qwen2-7B-Instruct",
    "THUDM/GLM-4-9B-0414", "THUDM/GLM-Z1-9B-0414", "THUDM/glm-4-9b-chat",
    "tencent/Hunyuan-MT-7B", "deepseek-ai/DeepSeek-R1-0528-Qwen3-8B",
    "deepseek-ai/DeepSeek-R1-Distill-Qwen-7B", "internlm/internlm2_5-7b-chat",
})


def _is_peak(ts: int) -> bool:
    """调用时刻（Unix 秒）是否 DeepSeek 高峰时段（北京时间工作日 9-12/14-18）。"""
    from datetime import datetime, timezone, timedelta

    local = datetime.fromtimestamp(ts, tz=timezone(timedelta(hours=8)))
    if local.weekday() >= 5:  # 周末全天空闲价
        return False
    h = local.hour + local.minute / 60
    return (9 <= h < 12) or (14 <= h < 18)


def usage_summary(cfg) -> dict:
    """聚合 llm_usage.jsonl → 按 (model, purpose) 汇总 token；估算成本（¥）。

    三档计价：缓存命中输入 / 缓存未命中输入 / 输出，高峰时段按调用时刻逐行判定
    （空闲半价）。config.toml [llm] price_hit/price_in/price_out 设非零值 = 平价
    不分档（旧口径）。旧流水行无 cache_hit_tokens 按 0（全未命中，保守）。
    """
    path = cfg.paths.cache / "llm_usage.jsonl"
    prices_flat = any((cfg.llm_price_hit, cfg.llm_price_in, cfg.llm_price_out))
    agg: dict[tuple[str, str], dict[str, int]] = {}
    cost_by: dict[tuple[str, str], float] = {}
    if path.exists():
        for line in path.read_text("utf-8").splitlines():
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            k = (r.get("model") or "?", r.get("purpose") or "?")
            a = agg.setdefault(k, {"calls": 0, "prompt_tokens": 0, "cache_hit_tokens": 0,
                                   "completion_tokens": 0})
            a["calls"] += 1
            a["prompt_tokens"] += int(r.get("prompt_tokens") or 0)
            a["cache_hit_tokens"] += int(r.get("cache_hit_tokens") or 0)
            a["completion_tokens"] += int(r.get("completion_tokens") or 0)
            if prices_flat:  # 平价：命中与未命中同价（用户显式指定）
                p = {"hit": cfg.llm_price_hit or cfg.llm_price_in,
                     "in": cfg.llm_price_in, "out": cfg.llm_price_out}
            else:
                p = _PEAK if _is_peak(int(r.get("ts") or 0)) else _OFF
            hit = int(r.get("cache_hit_tokens") or 0)
            miss = int(r.get("prompt_tokens") or 0) - hit
            out = int(r.get("completion_tokens") or 0)
            if r.get("model") in _FREE_MODELS:
                cost = 0.0   # 免费档模型：单价 ¥0，不按 DeepSeek 牌价折算（避免虚报）
            else:
                cost = (hit / 1e6 * p["hit"] + miss / 1e6 * p["in"]
                        + out / 1e6 * p["out"])
            cost_by[k] = cost_by.get(k, 0.0) + cost
    rows = []
    for (model, purpose), a in sorted(agg.items()):
        rows.append({"model": model, "purpose": purpose, **a,
                     "cost_yuan": round(cost_by.get((model, purpose), 0.0), 4)})
    return {"rows": rows,
            "total_calls": sum(a["calls"] for a in agg.values()),
            "total_prompt": sum(a["prompt_tokens"] for a in agg.values()),
            "total_cache_hit": sum(a["cache_hit_tokens"] for a in agg.values()),
            "total_completion": sum(a["completion_tokens"] for a in agg.values()),
            "total_cost_yuan": round(sum(r["cost_yuan"] for r in rows), 4)}
