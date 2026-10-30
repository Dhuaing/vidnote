"""FastAPI 层（T9.1，见 docs/开源与UI方案.md）：薄转发库函数 + 内存 job 模型。

- 所有 POST = 启动后台线程跑库函数，返回 job_id；进度走 GET /api/jobs/{id}
  （console 注入 ring buffer）或轮询 task_state（GET status）；
- 刻意不上任务队列：单用户本地场景，进程重启丢 job 状态无所谓——
  task_state 在 SQLite，任务幂等续跑，UI 重开即见真实进度；
- 浏览器类 job（discover/extract）开跑前查 .dva.lock，被持有 → 409（物理约束：
  profile 独占，拒绝而非排队）。
"""

from __future__ import annotations

import itertools
import logging
import threading
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from dva.static import STATIC_DIR

log = logging.getLogger("dva.api")

_job_seq = itertools.count(1)
JOBS: dict[str, "Job"] = {}


class Job:
    """内存 job：线程句柄 + 进度行 ring buffer + 终态结果。"""

    def __init__(self, kind: str):
        self.id = f"j{next(_job_seq)}"
        self.kind = kind
        self.status = "running"          # running / done / error
        self.lines: list[str] = []
        self.result: Any = None
        self.error = ""
        JOBS[self.id] = self

    def console(self):
        job = self

        class _C:
            def print(self, *a, **k):
                job.lines.append(" ".join(str(x) for x in a)[-500:])

        return _C()

    def summary(self) -> dict:
        return {"id": self.id, "kind": self.kind, "status": self.status,
                "lines": self.lines[-50:], "result": self.result,
                "error": self.error}


def _spawn(job: Job, fn, *args, **kwargs) -> None:
    def run():
        try:
            job.result = fn(*args, **kwargs)
            job.status = "done"
        except Exception as exc:  # noqa: BLE001 —— job 终态 error，不炸进程
            log.exception("job %s 异常", job.id)
            job.status, job.error = "error", str(exc)[:300]

    threading.Thread(target=run, daemon=True).start()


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

    def _check_lock(cfg):
        from dva.pipeline.lock import SingleInstanceLock

        lock = SingleInstanceLock(cfg.paths.root / ".dva.lock")
        if lock.held():
            raise HTTPException(409, "另一个 dva 浏览器任务正在运行（profile 独占）")

    # ---- job 型端点 --------------------------------------------------------

    @app.post("/api/bloggers")
    def discover(req: TargetReq):
        from dva.browser.post_list import open_profile_and_collect
        from dva.browser.session import close_session, open_session

        cfg = _cfg()
        _check_lock(cfg)
        sec_uid = _resolve(req.target)
        max_v = req.max_videos or cfg.max_videos_per_run

        def run():
            ctx = open_session(cfg)
            try:
                profile, metas = open_profile_and_collect(
                    ctx, sec_uid, cfg, max_v, job.console())
                from dva.db.repo import open_repo

                _conn, repo = open_repo(cfg.paths.db)
                if profile:
                    repo.upsert_blogger(profile)
                return {"collected": len(metas), "total": repo.video_count(sec_uid)}
            finally:
                close_session(ctx)

        job = Job("discover")
        _spawn(job, run)
        return {"job_id": job.id, "sec_uid": sec_uid}

    @app.post("/api/extract")
    def extract(req: ExtractReq):
        cfg = _cfg()
        _check_lock(cfg)
        sec_uid = _resolve(req.target)
        steps = tuple(s.strip() for s in req.steps.split(",") if s.strip())

        def run():
            if req.parallel:
                from dva.pipeline.parallel import run_extract_parallel

                return run_extract_parallel(cfg, sec_uid, steps=steps,
                                            limit=req.limit, console=job.console())
            from dva.pipeline.state import run_extract

            return run_extract(cfg, sec_uid, steps=steps, limit=req.limit,
                               console=job.console())

        job = Job("extract")
        _spawn(job, run)
        return {"job_id": job.id, "sec_uid": sec_uid}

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

    @app.post("/api/report")
    def report(req: TargetReq):
        import os

        if not os.environ.get("DVA_LLM_KEY"):
            raise HTTPException(400, "DVA_LLM_KEY 未设置")
        from dva.nlp.report import build_report

        cfg = _cfg()
        sec_uid = _resolve(req.target)
        job = Job("report")
        _spawn(job, build_report, cfg, sec_uid, job.console())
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

    # ---- 查询型端点 --------------------------------------------------------

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str):
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(404, "job 不存在（服务重启会丢——进度看 /status）")
        return job.summary()

    @app.get("/api/bloggers")
    def bloggers():
        from dva.db.repo import open_repo

        _conn, repo = open_repo(_cfg().paths.db)
        rows = repo.conn.execute(
            "SELECT sec_uid, nickname, aweme_count FROM bloggers").fetchall()
        return [{"sec_uid": r["sec_uid"], "nickname": r["nickname"],
                 "aweme_count": r["aweme_count"]} for r in rows]

    @app.get("/api/bloggers/{sec_uid}/status")
    def blogger_status(sec_uid: str):
        from dva.db.repo import open_repo

        _conn, repo = open_repo(_cfg().paths.db)
        n_sum = repo.conn.execute(
            """
            SELECT COUNT(*) FROM summaries s JOIN videos v ON v.aweme_id = s.aweme_id
            WHERE v.sec_uid = ?
            """,
            (sec_uid,),
        ).fetchone()[0]
        return {"steps": repo.status_stats(sec_uid),
                "video_total": repo.video_count(sec_uid),
                "summary_total": n_sum}

    @app.get("/api/bloggers/{sec_uid}/videos")
    def blogger_videos(sec_uid: str, limit: int = 50, offset: int = 0):
        from dva.db.repo import open_repo

        _conn, repo = open_repo(_cfg().paths.db)
        rows = repo.conn.execute(
            """
            SELECT v.aweme_id, v.desc, v.digg_count, v.aweme_type,
                   COALESCE(s.status, '') AS summary_status,
                   COALESCE(s.theme, '') AS theme, COALESCE(s.one_liner, '') AS one_liner
            FROM videos v LEFT JOIN summaries s ON s.aweme_id = v.aweme_id
            WHERE v.sec_uid = ? ORDER BY v.digg_count DESC LIMIT ? OFFSET ?
            """,
            (sec_uid, limit, offset),
        ).fetchall()
        return [dict(r) for r in rows]

    @app.get("/api/bloggers/{sec_uid}/report")
    def blogger_report(sec_uid: str):
        from dva.db.repo import open_repo

        _conn, repo = open_repo(_cfg().paths.db)
        row = repo.conn.execute(
            """
            SELECT report_md, generated_at, model FROM blogger_reports
            WHERE sec_uid = ? ORDER BY generated_at DESC LIMIT 1
            """,
            (sec_uid,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "尚无报告——先跑 summarize + report")
        return {"markdown": row["report_md"], "generated_at": row["generated_at"],
                "model": row["model"]}

    @app.get("/api/bloggers/{sec_uid}/learn")
    def blogger_learn(sec_uid: str):
        from dva.db.repo import open_repo

        _conn, repo = open_repo(_cfg().paths.db)
        row = repo.conn.execute(
            """
            SELECT manual_md, generated_at, model FROM learn_manuals
            WHERE sec_uid = ? ORDER BY generated_at DESC LIMIT 1
            """,
            (sec_uid,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "尚无手册——先跑 summarize + learn")
        return {"markdown": row["manual_md"], "generated_at": row["generated_at"],
                "model": row["model"]}

    @app.get("/api/usage")
    def usage():
        from dva.nlp.client import usage_summary

        return usage_summary(_cfg())

    from fastapi.staticfiles import StaticFiles

    app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True),
              name="ui")  # 必须最后挂——/api 路由优先匹配
    return app


def main(port: int = 8000) -> None:  # dva serve 入口
    import uvicorn

    uvicorn.run(create_app(), host="127.0.0.1", port=port)
