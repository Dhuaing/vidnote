"""FastAPI 层（T9.1，见 docs/开源与UI方案.md）：薄转发库函数 + 内存 job 模型。

- 所有 POST = 启动后台线程跑库函数，返回 job_id；进度走 GET /api/jobs/{id}
  （console 注入 ring buffer）或轮询 task_state（GET status）；
- 刻意不上任务队列：单用户本地场景，进程重启丢 job 状态无所谓——
  task_state 在 SQLite，任务幂等续跑，UI 重开即见真实进度；
- 浏览器类 job（discover/extract）在接受请求前取得 .dva.lock，被持有 → 409（物理约束：
  profile 独占，拒绝而非排队）；锁由后台 job 的 finally 释放。
"""

from __future__ import annotations

import itertools
import logging
import threading
import time
from collections import deque
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from dva.static import STATIC_DIR

log = logging.getLogger("dva.api")

_job_seq = itertools.count(1)
JOBS: dict[str, "Job"] = {}
_JOBS_LOCK = threading.RLock()
_MAX_RETAINED_JOBS = 100
_MAX_JOB_LINES = 200


def _prune_jobs() -> None:
    """只淘汰已结束任务；运行中的任务不会因保留上限而丢失。"""
    finished = sorted(
        (j for j in JOBS.values() if j.status in ("done", "error")),
        key=lambda j: j.finished_at or j.created_at,
    )
    while len(JOBS) >= _MAX_RETAINED_JOBS and finished:
        JOBS.pop(finished.pop(0).id, None)


class Job:
    """内存 job：线程句柄 + 有界进度 ring buffer + 终态结果。"""

    def __init__(self, kind: str):
        self.id = f"j{next(_job_seq)}"
        self.kind = kind
        self.status = "running"          # running / done / error
        self.lines = deque(maxlen=_MAX_JOB_LINES)
        self.result: Any = None
        self.error = ""
        self.created_at = time.time()
        self.finished_at: float | None = None
        self.thread: threading.Thread | None = None
        self._lock = threading.RLock()
        with _JOBS_LOCK:
            _prune_jobs()
            JOBS[self.id] = self

    def console(self):
        job = self

        class _C:
            def print(self, *a, **k):
                line = " ".join(str(x) for x in a)[-500:]
                with job._lock:
                    job.lines.append(line)

        return _C()

    def finish(self, status: str, *, result: Any = None, error: str = "") -> None:
        with self._lock:
            self.status = status
            self.result = result
            self.error = error
            self.finished_at = time.time()

    def summary(self) -> dict:
        with self._lock:
            return {"id": self.id, "kind": self.kind, "status": self.status,
                    "lines": list(self.lines)[-50:], "result": self.result,
                    "error": self.error, "created_at": self.created_at,
                    "finished_at": self.finished_at}


def _spawn(job: Job, fn, *args, **kwargs) -> None:
    def run():
        try:
            result = fn(*args, **kwargs)
            job.finish("done", result=result)
        except Exception as exc:  # noqa: BLE001 —— job 终态 error，不炸进程
            log.exception("job %s 异常", job.id)
            job.finish("error", error=str(exc)[:300])

    thread = threading.Thread(target=run, name=f"dva-{job.kind}-{job.id}", daemon=True)
    job.thread = thread
    try:
        thread.start()
    except Exception as exc:
        job.finish("error", error=f"后台线程启动失败: {str(exc)[:250]}")
        raise


# ---- 请求模型 ------------------------------------------------------------

class TargetReq(BaseModel):
    target: str                       # 主页链接或 sec_uid
    max_videos: int = 0               # 0 = 默认上限


class ExtractReq(BaseModel):
    target: str
    steps: str = "captions,asr,ocr"
    parallel: bool = False
    limit: int = 0


class SummarizeReq(BaseModel):
    target: str
    video_limit: int = 0


class PointStatusReq(BaseModel):
    status: str                       # 白名单：active / dropped（见端点内校验）


def create_app(cfg=None) -> FastAPI:
    """工厂：测试注入 tmp cfg；生产 cfg=None → load_config()。"""
    app = FastAPI(title="dva", version="0.1.0")
    app.state.cfg = cfg

    # ---- 威胁建模 F2（docs/威胁建模.md）：Host 校验 ----
    # 服务虽只绑 127.0.0.1，但浏览器同源策略挡不住 DNS rebinding
    # （恶意网页把域名解析到 127.0.0.1 即同源读接口）。校验 Host 白名单兜底。
    @app.middleware("http")
    async def _host_allowlist(request, call_next):
        host = (request.headers.get("host") or "").split(":")[0].lower()
        if host not in ("127.0.0.1", "localhost"):
            from fastapi.responses import JSONResponse

            return JSONResponse({"detail": f"非法 Host: {host or '(缺)'}"},
                                status_code=421)
        return await call_next(request)

    def _cfg():
        from dva.config import load_config

        return app.state.cfg or load_config()

    def _resolve(target: str) -> str:
        from dva.browser.profile import resolve_target

        return resolve_target(target)

    def _acquire_lock(cfg):
        from dva.pipeline.lock import SingleInstanceLock

        lock = SingleInstanceLock(cfg.paths.root / ".dva.lock")
        if not lock.acquire():
            raise HTTPException(409, "另一个 dva 浏览器任务正在运行（profile 独占）")
        return lock

    # ---- job 型端点 --------------------------------------------------------

    @app.post("/api/bloggers")
    def discover(req: TargetReq):
        from dva.browser.post_list import open_profile_and_collect
        from dva.browser.session import close_session, open_session

        cfg = _cfg()
        lock = _acquire_lock(cfg)
        try:
            sec_uid = _resolve(req.target)
            max_v = req.max_videos or cfg.max_videos_per_run

            def run():
                ctx = None
                try:
                    ctx = open_session(cfg)
                    profile, metas = open_profile_and_collect(
                        ctx, sec_uid, cfg, max_v, job.console())
                    from dva.db.repo import open_repo

                    conn, repo = open_repo(cfg.paths.db)
                    try:
                        if profile:
                            repo.upsert_blogger(profile)
                        return {"collected": len(metas), "total": repo.video_count(sec_uid)}
                    finally:
                        conn.close()
                finally:
                    try:
                        if ctx is not None:
                            close_session(ctx)
                    finally:
                        lock.release()

            job = Job("discover")
            _spawn(job, run)
            return {"job_id": job.id, "sec_uid": sec_uid}
        except Exception:
            lock.release()
            raise

    @app.post("/api/extract")
    def extract(req: ExtractReq):
        cfg = _cfg()
        lock = _acquire_lock(cfg)
        try:
            sec_uid = _resolve(req.target)
            steps = tuple(s.strip() for s in req.steps.split(",") if s.strip())

            def run():
                try:
                    if req.parallel:
                        from dva.pipeline.parallel import run_extract_parallel

                        return run_extract_parallel(cfg, sec_uid, steps=steps,
                                                    limit=req.limit, console=job.console(),
                                                    lock=lock)
                    from dva.pipeline.state import run_extract

                    return run_extract(cfg, sec_uid, steps=steps, limit=req.limit,
                                       console=job.console(), lock=lock)
                finally:
                    lock.release()

            job = Job("extract")
            _spawn(job, run)
            return {"job_id": job.id, "sec_uid": sec_uid}
        except Exception:
            lock.release()
            raise

    @app.post("/api/summarize")
    def summarize(req: SummarizeReq):
        import os

        if not os.environ.get("DVA_LLM_KEY"):
            raise HTTPException(400, "DVA_LLM_KEY 未设置")
        from dva.nlp.summarize import run_summarize

        cfg = _cfg()
        sec_uid = _resolve(req.target)
        job = Job("summarize")
        _spawn(job, run_summarize, cfg, sec_uid,
               req.video_limit, job.console())
        return {"job_id": job.id, "sec_uid": sec_uid}

    @app.post("/api/learn")
    def learn(req: TargetReq):
        import os

        if not os.environ.get("DVA_LLM_KEY"):
            raise HTTPException(400, "DVA_LLM_KEY 未设置")
        from dva.nlp.learn import build_manual

        cfg = _cfg()
        sec_uid = _resolve(req.target)
        job = Job("learn")
        _spawn(job, build_manual, cfg, sec_uid, job.console())
        return {"job_id": job.id, "sec_uid": sec_uid}

    @app.post("/api/kb")
    def kb(req: TargetReq):
        import os

        if not os.environ.get("DVA_LLM_KEY"):
            raise HTTPException(400, "DVA_LLM_KEY 未设置")
        from dva.nlp.learn import build_kb_manual

        cfg = _cfg()
        sec_uid = _resolve(req.target)
        job = Job("kb")
        _spawn(job, build_kb_manual, cfg, sec_uid, job.console())
        return {"job_id": job.id, "sec_uid": sec_uid}

    # ---- 查询型端点 --------------------------------------------------------

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str):
        with _JOBS_LOCK:
            job = JOBS.get(job_id)
        if not job:
            raise HTTPException(404, "job 不存在（服务重启会丢——进度看 /status）")
        return job.summary()

    @app.get("/api/bloggers")
    def bloggers():
        from dva.db.repo import open_repo

        conn, repo = open_repo(_cfg().paths.db)
        try:
            return repo.bloggers()
        finally:
            conn.close()

    @app.get("/api/bloggers/{sec_uid}/status")
    def blogger_status(sec_uid: str):
        from dva.db.repo import open_repo

        conn, repo = open_repo(_cfg().paths.db)
        try:
            return {"steps": repo.status_stats(sec_uid),
                    "video_total": repo.video_count(sec_uid),
                    "summary_total": repo.summary_count(sec_uid)}
        finally:
            conn.close()

    @app.get("/api/bloggers/{sec_uid}/videos")
    def blogger_videos(sec_uid: str, limit: int = 50, offset: int = 0):
        from dva.db.repo import open_repo

        conn, repo = open_repo(_cfg().paths.db)
        try:
            return repo.videos_with_summary(sec_uid, limit=limit, offset=offset)
        finally:
            conn.close()

    @app.get("/api/bloggers/{sec_uid}/learn")
    def blogger_learn(sec_uid: str):
        from dva.db.repo import open_repo

        conn, repo = open_repo(_cfg().paths.db)
        try:
            row = repo.latest_learn(sec_uid)
            if not row:
                raise HTTPException(404, "尚无手册——先跑 summarize + learn")
            return {"markdown": row["manual_md"], "generated_at": row["generated_at"],
                    "model": row["model"]}
        finally:
            conn.close()

    @app.get("/api/usage")
    def usage():
        from dva.nlp.client import usage_summary

        return usage_summary(_cfg())

    # ---- 知识库端点（实现文档 K.5，T-K3.1）---------------------------------

    def _point_view(p: dict) -> dict:
        """条目 → API 视图（UI 卡片所需最小字段集）。"""
        return {"id": p["id"], "category": p["category"], "content": p["content"],
                "quote": p.get("quote") or "", "source_t": p.get("source_t"),
                "source_label": p.get("source_label") or "",
                "aweme_id": p.get("aweme_id") or "",
                "difficulty": p.get("difficulty") or "",
                "status": p["status"], "chapter": p.get("chapter")}

    @app.get("/api/bloggers/{sec_uid}/kb")
    def blogger_kb(sec_uid: str):
        from dva.db.repo import open_repo
        from dva.nlp.learn import FALLBACK_TITLE, load_toc_plan

        cfg = _cfg()
        conn, repo = open_repo(cfg.paths.db)
        try:
            points = repo.points_for(sec_uid)          # 仅 active（K.1 渲染约定）
            plan = load_toc_plan(cfg, sec_uid)
            chapters, used = [], set()
            for ch in (plan or {}).get("chapters", []):
                entries = [p for p in points if p.get("chapter") == ch["title"]]
                used |= {p["id"] for p in entries}
                chapters.append({"title": ch["title"],
                                 "weight": ch.get("weight") or "中",
                                 "goal": ch.get("goal") or "",
                                 "count": len(entries),
                                 "points": [_point_view(p) for p in entries]})
            unclassified = [_point_view(p) for p in points if p["id"] not in used]
            return {"title": (plan or {}).get("title") or FALLBACK_TITLE,
                    "chapters": chapters, "unclassified": unclassified,
                    "plan_found": plan is not None}
        finally:
            conn.close()

    @app.get("/api/bloggers/{sec_uid}/points/search")
    def kb_points_search(sec_uid: str, kw: str = "", limit: int = 50):
        from dva.db.repo import open_repo

        if not (kw or "").strip():
            raise HTTPException(422, "kw 不能为空")
        conn, repo = open_repo(_cfg().paths.db)
        try:
            return repo.search_points(sec_uid, kw, limit=limit)
        finally:
            conn.close()

    @app.post("/api/points/{point_id}/status")
    def kb_point_status(point_id: int, req: PointStatusReq):
        from dva.db.repo import open_repo

        if req.status not in ("active", "dropped"):
            raise HTTPException(422, "status 仅允许 active/dropped")
        conn, repo = open_repo(_cfg().paths.db)
        try:
            repo.set_point_status(point_id, req.status)
            return {"id": point_id, "status": req.status}
        except ValueError as exc:
            raise HTTPException(404, str(exc))
        finally:
            conn.close()

    from fastapi.staticfiles import StaticFiles

    app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True),
              name="ui")  # 必须最后挂——/api 路由优先匹配
    return app


def main(port: int = 8000) -> None:  # dva serve 入口
    import uvicorn

    uvicorn.run(create_app(), host="127.0.0.1", port=port)
