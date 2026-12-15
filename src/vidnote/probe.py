"""依赖活体体检（vidnote probe）：六层逐层冒烟——坏了知道坏在哪层。

对抗外部依赖脆弱（docs/迭代流程.md P2）：抖音 web 接口/风控/ASR/OCR/LLM
都不可控，「解决」= 把故障诊断时间从小时压到分钟——每层独立 ✓/✗/skip +
报错原文，产物 data/probe-latest.json，并入 retro 简报。

层级（自下而上）：
  net       浏览器打开 douyin.com（Chrome/profile/登录态/网络）
  intercept detail API 响应捕获得到（拦截器还认得接口）
  contract  真实响应能解析出 VideoMeta + 播放地址（字段形状没漂移）
  asr       引擎加载 + 固定样例转写（ctranslate2/faster-whisper）
  ocr       引擎加载 + 固定样例识别（rapidocr）
  llm       能力探针（OpenAI 兼容链路）

设计原则：只诊断不动手；skip ≠ ok（缺前置的层显式标注，不许静默绿灯）。
"""

from __future__ import annotations

import json
import logging
import time

log = logging.getLogger("vidnote.probe")

_OK, _FAIL, _SKIP = "ok", "fail", "skip"


def _wrap(fn, *args) -> tuple[str, str, float]:
    """跑一层：异常即 fail（截断 200 字），返回 (status, msg, 耗时s)。"""
    t0 = time.perf_counter()
    try:
        status, msg = fn(*args)
    except Exception as exc:  # noqa: BLE001 —— 层内任何异常 = 该层 fail
        log.debug("probe 层异常", exc_info=True)
        return _FAIL, str(exc)[:200], time.perf_counter() - t0
    return status, msg, time.perf_counter() - t0


# ---- 各层实现（status, msg）----------------------------------------------

def _probe_net(ctx) -> tuple[str, str]:
    from vidnote.browser.stealth import open_stealth_page

    page = open_stealth_page(ctx)
    page.goto("https://www.douyin.com/", wait_until="domcontentloaded",
              timeout=45_000)
    title = page.title() or ""
    if "抖音" in title or "douyin" in title.lower():
        return _OK, f"首页可达（title={title[:40]}）"
    return _FAIL, f"页面疑似风控/异常页（title={title[:60]}）"


def _probe_intercept(ctx, aid: str) -> tuple[str, str]:
    from vidnote.browser.aweme_detail import fresh_detail

    detail = fresh_detail(ctx, aid)
    if detail:
        return _OK, f"拦截到 detail 响应（aweme={aid}）"
    return _FAIL, "未拦截到 detail 响应——接口路径/风控页变化？"


def _probe_contract(detail: dict) -> tuple[str, str]:
    """纯函数：真实响应 → 模型契约还成立吗（字段漂移检测）。"""
    from vidnote.extract.downloader import resolve_stream_urls
    from vidnote.models import parse_detail

    try:
        meta = parse_detail(detail)
    except Exception as exc:  # noqa: BLE001 —— 解析抛错即漂移
        return _FAIL, f"解析漂移: {str(exc)[:160]}"
    if not meta or not meta.aweme_id:
        return _FAIL, "解析结果为空/缺 aweme_id（字段漂移）"
    lowbr, fb = resolve_stream_urls(detail)
    if not (lowbr or fb):
        return _FAIL, "解析成功但无播放地址（play_addr 结构漂移）"
    return _OK, f"契约成立：aweme={meta.aweme_id}，播放地址齐整"


def _probe_asr(cfg) -> tuple[str, str]:
    import wave

    from vidnote.extract.asr import transcribe

    wav = cfg.paths.cache / "probe_silence.wav"
    wav.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(wav), "wb") as w:  # 1 秒 16k mono 静音
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 16000)
    t = transcribe(wav, "probe", cfg)  # 引擎加载是主要风险点（模型/运行库/OOM 回落）
    return _OK, f"引擎可用（model={cfg.asr_model}，静音转写 {len(t.full_text)} 字）"


def _probe_ocr(cfg) -> tuple[str, str]:
    from PIL import Image

    from vidnote.extract.ocr_frames import _engine_fn

    img = cfg.paths.cache / "probe_ocr.png"
    img.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (160, 48), "white").save(img)  # 纯色样例：验链路，不验准确率
    result = _engine_fn(cfg)(str(img))
    n = len(getattr(result, "txts") or [])
    return _OK, f"引擎可用（识别出 {n} 段文本）"


def _probe_llm(cfg) -> tuple[str, str]:
    from vidnote.config import require_llm_key
    from vidnote.nlp.client import LLMClient

    try:
        require_llm_key()
    except RuntimeError:
        return _SKIP, "未设置 VIDNOTE_LLM_KEY（llm 功能未配置，不算依赖故障）"
    client = LLMClient(cfg)  # __init__ 即能力探针（三档全败会抛）
    return _OK, f"能力档位 mode={client.mode}"


# ---- 编排 ----------------------------------------------------------------

def _open_repo(db_path):
    from vidnote.db.repo import open_repo

    return open_repo(db_path)[1]  # 只要 repo；conn 由 repo.conn 携带


def _pick_probe_video(repo) -> str | None:
    """挑一条最新非图集视频做拦截/契约层的靶子；库空返回 None。"""
    try:
        row = repo.conn.execute(
            """SELECT v.aweme_id FROM videos v
               WHERE COALESCE(v.aweme_type, 0) != 68
               ORDER BY v.create_time DESC LIMIT 1""").fetchone()
        return row["aweme_id"] if row else None
    except Exception:  # noqa: BLE001 —— 库坏不挡 probe
        log.debug("probe 挑靶视频失败", exc_info=True)
        return None


def run_probe(cfg, console=None) -> dict:
    """六层逐层体检 → data/probe-latest.json。任何 fail = 命令 exit 1。"""
    from vidnote.browser.session import close_session, open_session

    results: dict[str, dict] = {}

    # 本地重计算层（不依赖浏览器，先跑——坏了不影响看浏览器层）
    for name, fn in (("asr", _probe_asr), ("ocr", _probe_ocr), ("llm", _probe_llm)):
        status, msg, dt = _wrap(fn, cfg)
        results[name] = {"status": status, "msg": msg, "s": round(dt, 1)}

    # 浏览器三层
    ctx = None
    try:
        aid = None
        try:
            repo = _open_repo(cfg.paths.db)
            aid = _pick_probe_video(repo)
        except Exception:  # noqa: BLE001 —— 库坏只影响拦截/契约两层的靶子
            log.debug("probe 开库失败", exc_info=True)
        ctx = open_session(cfg)
        status, msg, dt = _wrap(_probe_net, ctx)
        results["net"] = {"status": status, "msg": msg, "s": round(dt, 1)}
        if aid:
            status, msg, dt = _wrap(_probe_intercept, ctx, aid)
            results["intercept"] = {"status": status, "msg": msg, "s": round(dt, 1)}
            # contract 层：intercept 成功才有真响应可验
            if results["intercept"]["status"] == _OK:
                from vidnote.browser.aweme_detail import fresh_detail
                detail = fresh_detail(ctx, aid)
                status, msg, dt = _wrap(_probe_contract, detail or {})
            else:
                status, msg, dt = _SKIP, "拦截层未通过，无响应可验", 0.0
            results["contract"] = {"status": status, "msg": msg, "s": round(dt, 1)}
        else:
            for name in ("intercept", "contract"):
                results[name] = {"status": _SKIP, "msg": "库内无视频——先 vidnote discover",
                                 "s": 0.0}
    except Exception as exc:  # noqa: BLE001 —— open_session 挂 = 浏览器层全灭
        results.setdefault("net", {"status": _FAIL, "msg": str(exc)[:200], "s": 0.0})
        for name in ("intercept", "contract"):
            results.setdefault(name, {"status": _SKIP, "msg": "浏览器层未通过", "s": 0.0})
    finally:
        if ctx is not None:
            close_session(ctx)

    out = {"ts": int(time.time()), "layers": results,
           "any_fail": any(v["status"] == _FAIL for v in results.values())}
    out_path = cfg.paths.data / "probe-latest.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")

    if console is not None:
        from rich.table import Table

        table = Table(title="vidnote probe · 依赖活体体检")
        table.add_column("层")
        table.add_column("状态")
        table.add_column("耗时s", justify="right")
        table.add_column("说明", overflow="fold")
        for layer, d in results.items():
            mark = {"ok": "[green]✓[/green]", "fail": "[red]✗[/red]",
                    "skip": "[yellow]−[/yellow]"}[d["status"]]
            table.add_row(layer, mark, f"{d['s']}", d["msg"])
        console.print(table)
        if out["any_fail"]:
            console.print("[red]有失败层——先修该层，别跑批[/red]")
    return out


def _quiet():
    from rich.console import Console

    return Console()
