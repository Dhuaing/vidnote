"""LLM 客户端（实现文档 B.13）：能力探测三档 + 结构化调用 + 重试/降级。

- 能力档位：json_schema > json_object > prompt_fallback（探测一次，7 天缓存）；
- chat_structured：3 次指数退避（限流/SDK 错）→ LLMSDKFailed；
- 拒答也是合法终态：(None, "refused")，调用方落 SummaryDegraded，不重试到死。
- 消费方约定：必须同时拿到 (data, mode)——data=None 时按 mode 落降级，不冒异常。
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path

from dva.config import require_llm_key

log = logging.getLogger("dva.llm")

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
            if data and data.get("ok") is True:
                cfg.paths.cache.mkdir(parents=True, exist_ok=True)
                cache.write_text(json.dumps({"mode": mode, "ts": int(time.time())}),
                                 encoding="utf-8")
                log.info("LLM 能力档位: %s", mode)
                return mode
        except Exception as exc:  # noqa: BLE001 —— 本档不支持 → 试下一档
            log.info("能力探测 %s 档失败: %s", mode, str(exc)[:120])
    raise LLMSDKFailed("三档能力探测全部失败（检查 DVA_LLM_KEY/base_url）")


class LLMClient:
    """OpenAI 兼容客户端。所有消费方经 chat_structured，拿 (data, mode)。"""

    def __init__(self, cfg, mode: str | None = None):
        from openai import OpenAI

        self.cfg = cfg
        self.o = OpenAI(base_url=cfg.llm_base_url, api_key=require_llm_key())
        self.mode = mode or probe_and_cache(cfg)

    def chat_structured(self, msgs: list[dict], schema: dict | None,
                        model: str | None = None) -> tuple[dict | None, str]:
        """消息 + JSON schema → (data, mode)。限流重试 3 次；拒答 (None,"refused")。"""
        model = model or self.cfg.llm_model
        for attempt in range(3):
            try:
                kwargs: dict = {}
                if self.mode == "json_schema" and schema:
                    kwargs["response_format"] = {"type": "json_schema", "json_schema": {
                        "name": "resp", "strict": True, "schema": schema}}
                elif self.mode == "json_object":
                    kwargs["response_format"] = {"type": "json_object"}
                resp = self.o.chat.completions.create(
                    model=model, messages=msgs, temperature=0.2, **kwargs)
                choice = resp.choices[0]
                content = choice.message.content
                finish = getattr(choice, "finish_reason", None) or ""
                if not content or not content.strip() or finish == "content_filter":
                    return None, "refused"  # 拒答：合法终态
                return extract_json_block(content), self.mode
            except LLMRefused:
                return None, "refused"
            except Exception as exc:  # noqa: BLE001 —— 限流/网络/SDK 错 → 退避重试
                log.warning("chat 失败（第 %d 次）: %s", attempt + 1, str(exc)[:150])
                _sleep(2 ** attempt * 5)
        raise LLMSDKFailed("重试 3 次耗尽")
