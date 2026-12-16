"""Loopback-only, single-owner PostgreSQL upload UI/API; separate from legacy UI."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import logging
import os
from pathlib import Path
import secrets
import threading
from urllib.parse import urlsplit
from uuid import UUID, NAMESPACE_URL, uuid4, uuid5

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from sqlalchemy import select

from vidnote.adapters.db import JobRepository, UserRepository, create_schema, make_postgres_engine
from vidnote.adapters.db.core import workspaces
from vidnote.adapters.db.errors import ActiveJobExistsError, NotFoundError, RepositoryConflictError
from vidnote.adapters.db.upload_tasks import UploadTasks
from vidnote.adapters.media.private_store import MAX_UPLOAD_BYTES, TYPES, PrivateMediaStore, UploadRejected
from vidnote.account import AccountDeletionService, ConfirmationMismatch
from vidnote.abuse import AdmissionRejected, abuse_from_environment, ensure_policy_coherence
from vidnote.auth import AuthError, AuthRateLimited, AuthService, AuthSettings
from vidnote.extract.url_ingest import (
    MAX_COOKIES_BYTES,
    UrlIngestRejected,
    cookies_status_summary,
    delete_managed_cookies,
    discover_collection,
    extract_url_from_text,
    resolve_cookies_file,
    save_managed_cookies,
    url_ingest_policy_from_environment,
    validate_public_url,
)
from vidnote.ops import OpsService, ops_policy_from_environment, ops_tokens_from_environment
from vidnote.quota import QuotaExceeded, quota_from_environment
from vidnote.usage import GlobalBudgetExceeded, usage_from_environment
from vidnote.security import constant_time_equals, csrf_token

log = logging.getLogger(__name__)
ASSETS = Path(__file__).with_name("static") / "upload"
COOKIE = "vidnote_local_session"
AUTH_COOKIE = "vidnote_session"
PUBLIC_AUTH_PATHS = frozenset({
    # The SPA bootstraps from this endpoint; anonymous callers get mode + capabilities.
    "/api/session",
    # Machine-to-machine monitoring: the route itself enforces VIDNOTE_OPS_TOKEN.
    "/api/ops/status",
    "/api/auth/register",
    "/api/auth/login",
    "/api/auth/verify-email",
    "/api/auth/request-reset",
    "/api/auth/reset-password",
})


def summary(job):
    progress = job.get("progress") or {}
    payload = {
        "id": job["id"], "status": job["status"], "stage": job["stage"],
        "attempts": job["attempts"], "error_code": job["error_code"],
        "created_at": job["created_at"].isoformat(),
        "completed_stages": [s for s in progress.get("completed_stages", [])
                             if s in ("fetch", "extract", "knowledge")],
    }
    if progress.get("title"):
        payload["title"] = str(progress["title"])[:160]
    if job.get("source_type") and job["source_type"] != "upload":
        payload["source_type"] = job["source_type"]
    return payload


def create_app(engine, *, media_root: Path, workspace_id: str,
               origin: str = "http://127.0.0.1:8001", cleanup_interval: float = 5,
               model_provider: str = "已配置的模型服务",
               hosted_auth: AuthService | None = None,
               url_discoverer=None,
               url_validator=None,
               data_root: Path | None = None) -> FastAPI:
    parts = urlsplit(origin.strip())
    try:
        _ = parts.port
    except ValueError as exc:
        raise ValueError("origin contains an invalid port") from exc
    is_loopback = parts.hostname in ("127.0.0.1", "localhost")
    has_bad_parts = bool(parts.path or parts.query or parts.fragment or parts.username is not None or not parts.hostname)
    if hosted_auth is None:
        if not is_loopback or parts.scheme not in ("http", "https") or has_bad_parts:
            raise ValueError("local upload API requires an exact loopback origin")
    else:
        if has_bad_parts or parts.scheme not in ("http", "https") or (not is_loopback and parts.scheme != "https"):
            raise ValueError("hosted origin must be https://<host> or a loopback origin")
        if not is_loopback and hosted_auth.settings.dev_tokens:
            raise ValueError("dev_tokens must be disabled on non-loopback hosted origins")
    origin = f"{parts.scheme.lower()}://{parts.netloc.lower()}"
    quota = quota_from_environment(engine)
    usage_ledger_service = usage_from_environment(engine)
    abuse = abuse_from_environment(engine)
    if quota is not None:
        ensure_policy_coherence(
            monthly_minutes=quota.policy.monthly_minutes,
            reserve_minutes=quota.policy.reserve_minutes,
            max_active_jobs=abuse.policy.max_active_jobs,
        )
    ops = OpsService(engine, ops_policy_from_environment())
    ops_tokens = ops_tokens_from_environment()
    url_policy = url_ingest_policy_from_environment()
    discover_fn = url_discoverer or discover_collection
    validate_url_fn = url_validator or validate_public_url
    media_parent = media_root.resolve().parent
    default_data_root = media_parent if media_parent.name == "data" else (media_parent / "data")
    resolved_data_root = (data_root or default_data_root).resolve()
    discover_slots = threading.BoundedSemaphore(value=2)
    tasks = UploadTasks(engine, PrivateMediaStore(media_root), str(UUID(workspace_id)),
                        quota=quota, abuse=abuse)
    account_service = AccountDeletionService(engine, tasks.store)
    # Allow an inactive owner's already-requested deletions to resume after a
    # restart. Every user-facing API still checks that the owner is active.
    with engine.connect() as conn:
        if conn.execute(select(workspaces.c.id).where(workspaces.c.id == tasks.workspace_id)).first() is None:
            raise NotFoundError("工作区不存在")
    session, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    stop = threading.Event()

    def scoped_tasks(request: Request) -> UploadTasks:
        """Jobs are always addressed through the authenticated session's workspace."""
        if hosted_auth is None:
            return tasks
        workspace_id = getattr(request.state, "workspace_id", None)
        if not workspace_id:
            raise HTTPException(403, "WORKSPACE_REQUIRED")
        return UploadTasks(engine, tasks.store, workspace_id, quota=quota, abuse=abuse)

    def require_job_owner(request: Request, job: dict) -> dict:
        """Defence in depth: a job must belong to the session user, not just the workspace."""
        if hosted_auth is not None and job.get("created_by") != request.state.user["id"]:
            raise NotFoundError("任务不存在")
        return job

    FORBIDDEN_OWNER_KEYS = ("owner", "owner_id", "owner_user_id", "user_id", "created_by", "workspace_id")

    def cleanup():
        while not stop.wait(cleanup_interval):
            try:
                if hosted_auth is not None:
                    # Hosted runs one workspace per account; sweep all of them.
                    tasks.maintain_hosted()
                else:
                    tasks.maintain()
            except Exception:
                log.warning("UPLOAD_CLEANUP_PENDING")

    @asynccontextmanager
    async def lifespan(app):
        thread = threading.Thread(target=cleanup, name="vidnote-upload-cleanup", daemon=True)
        if cleanup_interval > 0:
            thread.start()
        try:
            yield
        finally:
            stop.set()
            if thread.ident is not None:
                thread.join(timeout=5)

    app = FastAPI(title="VidNote 自部署上传", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.tasks = tasks

    @app.middleware("http")
    async def boundary(request: Request, call_next):
        def reject(status, code, message):
            return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)
        if request.headers.get("host", "").lower() != parts.netloc.lower():
            return reject(421, "INVALID_HOST", "请通过配置的本机地址访问")
        incoming_origin = request.headers.get("origin")
        if incoming_origin is not None and incoming_origin != origin:
            return reject(403, "INVALID_ORIGIN", "请求来源无效")
        if request.url.path.startswith("/api/"):
            if hosted_auth is not None:
                # Authorization is derived from the session only; owner fields in the
                # URL are rejected instead of silently ignored.
                if any(key in request.query_params for key in FORBIDDEN_OWNER_KEYS):
                    return reject(400, "INVALID_PARAMETERS", "请求参数无效")
                token = request.cookies.get(AUTH_COOKIE, "")
                public = request.url.path in PUBLIC_AUTH_PATHS
                user = await run_in_threadpool(hosted_auth.authenticate, token)
                if user is not None:
                    workspace = await run_in_threadpool(hosted_auth.workspace_for, user["id"])
                    request.state.user = user
                    request.state.session_token = token
                    request.state.workspace_id = workspace["id"]
                    request.state.workspace = workspace
                elif not public:
                    return reject(401, "SESSION_REQUIRED", "请先登录学习空间")
                if request.method not in ("GET", "HEAD", "OPTIONS"):
                    if incoming_origin != origin:
                        return reject(403, "INVALID_ORIGIN", "请求来源无效")
                    if not public:
                        header_csrf = request.headers.get("x-csrf-token", "")
                        csrf_ok = False
                        for key in hosted_auth.settings.csrf_keys():
                            if constant_time_equals(header_csrf, csrf_token(key, token)):
                                csrf_ok = True
                        if not csrf_ok:
                            return reject(403, "CSRF_REJECTED", "请求校验失败，请刷新页面")
            else:
                if not secrets.compare_digest(request.cookies.get(COOKIE, "").encode(), session.encode()):
                    return reject(401, "SESSION_REQUIRED", "请刷新本地页面后重试")
                if request.method not in ("GET", "HEAD", "OPTIONS"):
                    if incoming_origin != origin or not secrets.compare_digest(request.headers.get("x-csrf-token", "").encode(), csrf.encode()):
                        return reject(403, "CSRF_REJECTED", "请求校验失败，请刷新页面")
        try:
            response = await call_next(request)
        except Exception:
            log.warning("UPLOAD_REQUEST_FAILED")
            response = reject(503, "REQUEST_FAILED", "服务暂不可用，请稍后重试")
        response.headers.update({
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        })
        if hosted_auth is not None and not is_loopback and parts.scheme == "https":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response

    @app.exception_handler(NotFoundError)
    async def not_found(request, exc):
        return JSONResponse({"error": {"code": "NOT_FOUND", "message": "任务或工作区不可用"}}, status_code=404)

    @app.exception_handler(ActiveJobExistsError)
    async def busy(request, exc):
        return JSONResponse({"error": {"code": "ACTIVE_JOB_EXISTS", "message": "已有任务正在处理，请等待或取消"}}, status_code=409)

    @app.exception_handler(RepositoryConflictError)
    async def task_conflict(request, exc):
        return JSONResponse({"error": {"code": "TASK_CONFLICT", "message": "任务创建失败，请重试"}}, status_code=409)

    @app.exception_handler(UploadRejected)
    async def invalid_upload(request, exc):
        return JSONResponse({"error": {"code": "INVALID_UPLOAD", "message": str(exc)}}, status_code=422)

    @app.exception_handler(UrlIngestRejected)
    async def invalid_url_ingest(request, exc):
        return JSONResponse(
            {"error": {"code": exc.code, "message": str(exc), "details": exc.details}},
            status_code=exc.status,
        )

    @app.exception_handler(QuotaExceeded)
    async def quota_exceeded(request, exc):
        return JSONResponse(
            {"error": {"code": "QUOTA_EXCEEDED", "message": str(exc), "details": exc.details}},
            status_code=429,
        )

    @app.exception_handler(AdmissionRejected)
    async def admission_rejected(request, exc):
        return JSONResponse(
            {"error": {"code": exc.code, "message": str(exc), "details": exc.details}},
            status_code=exc.status,
        )

    @app.exception_handler(GlobalBudgetExceeded)
    async def budget_exceeded(request, exc):
        return JSONResponse({"error": {"code": "GLOBAL_BUDGET_EXHAUSTED", "message": str(exc)}}, status_code=429)

    @app.exception_handler(AuthError)
    async def auth_failure(request, exc):
        headers = {"Retry-After": str(exc.retry_after)} if isinstance(exc, AuthRateLimited) else None
        return JSONResponse(
            {"error": {"code": exc.code, "message": str(exc)}},
            status_code=exc.status,
            headers=headers,
        )

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        return JSONResponse({"error": {"code": str(exc.detail), "message": {
            "UPLOAD_TOO_LARGE": "文件超过 200MB", "RESULT_NOT_READY": "结果尚未就绪",
            "UPLOAD_TIMEOUT": "上传超时，请重试", "UPLOAD_DISCONNECTED": "上传连接已中断",
            "INVALID_HEADERS": "上传参数无效", "REQUEST_FAILED": "服务暂不可用，请稍后重试",
            "CONFIRMATION_MISMATCH": "请完整输入账号邮箱以确认删除",
            "PAYLOAD_TOO_LARGE": "请求体过大，请精简输入后重试",
        }.get(str(exc.detail), "请求未完成")}}, status_code=exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def invalid_parameters(request, exc):
        return JSONResponse({"error": {"code": "INVALID_PARAMETERS", "message": "请求参数无效"}}, status_code=422)

    @app.exception_handler(Exception)
    async def failure(request, exc):
        log.warning("UPLOAD_REQUEST_FAILED")
        return JSONResponse({"error": {"code": "REQUEST_FAILED", "message": "服务暂不可用，请稍后重试"}}, status_code=503)

    @app.get("/")
    def index():
        response = FileResponse(ASSETS / "index.html")
        response.set_cookie(COOKIE, session, httponly=True, samesite="strict", secure=parts.scheme == "https", max_age=86400)
        return response

    @app.get("/app.js")
    def javascript():
        return FileResponse(ASSETS / "app.js", media_type="text/javascript")

    @app.get("/app.css")
    def stylesheet():
        return FileResponse(ASSETS / "app.css", media_type="text/css")

    @app.get("/favicon.ico")
    def favicon():
        return Response(status_code=204)

    @app.get("/healthz")
    def healthz():
        if hosted_auth is None:
            tasks.assert_available()
        else:
            # Hosted deployments have no single bootstrap workspace: probe the database.
            with engine.connect() as conn:
                conn.execute(select(1))
        return {"status": "ok"}

    async def _payload(request: Request, *, max_bytes: int = 128 * 1024) -> dict:
        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) > max_bytes:
                    raise HTTPException(413, "PAYLOAD_TOO_LARGE")
            except ValueError:
                raise HTTPException(422, "INVALID_PARAMETERS")
        chunks: list[bytes] = []
        received = 0
        try:
            async for chunk in request.stream():
                received += len(chunk)
                if received > max_bytes:
                    raise HTTPException(413, "PAYLOAD_TOO_LARGE")
                chunks.append(chunk)
        except ClientDisconnect:
            raise HTTPException(400, "UPLOAD_DISCONNECTED")
        try:
            data = json.loads(b"".join(chunks).decode("utf-8"))
        except Exception:
            raise HTTPException(422, "INVALID_PARAMETERS")
        if not isinstance(data, dict):
            raise HTTPException(422, "INVALID_PARAMETERS")
        return data

    if hosted_auth is not None:
        hosted_settings = hosted_auth.settings

        def with_session_cookie(response: Response, raw: str) -> Response:
            response.set_cookie(
                AUTH_COOKIE, raw, httponly=True, samesite="strict",
                secure=parts.scheme == "https",
                max_age=hosted_settings.session_ttl_seconds, path="/",
            )
            return response

        @app.post("/api/auth/register")
        async def auth_register(request: Request):
            # A pause also freezes account creation: no new workspace can add cost.
            await run_in_threadpool(abuse.ensure_open)
            data = await _payload(request)
            user, dev_token = await run_in_threadpool(
                hosted_auth.register,
                invite_code=str(data.get("invite_code", "")),
                email=str(data.get("email", "")),
                password=str(data.get("password", "")),
            )
            body = {"message": "注册成功", "user": {"email": user["email"]}}
            if dev_token:
                body["dev_token"] = dev_token
            return JSONResponse(body, status_code=201)

        @app.post("/api/auth/login")
        async def auth_login(request: Request):
            data = await _payload(request)
            client_ip = request.client.host if request.client else ""
            raw, user = await run_in_threadpool(
                hosted_auth.login,
                email=str(data.get("email", "")),
                password=str(data.get("password", "")),
                client_ip=client_ip,
            )
            response = JSONResponse({
                "user": {"email": user["email"]},
                "csrf_token": csrf_token(hosted_settings.secret_key, raw),
            })
            return with_session_cookie(response, raw)

        @app.post("/api/auth/logout")
        async def auth_logout(request: Request):
            await run_in_threadpool(hosted_auth.logout, request.state.session_token)
            response = JSONResponse({"message": "已退出登录"})
            response.delete_cookie(AUTH_COOKIE, path="/")
            return response

        @app.post("/api/auth/verify-email")
        async def auth_verify_email(request: Request):
            data = await _payload(request)
            user = await run_in_threadpool(
                hosted_auth.verify_email, token=str(data.get("token", ""))
            )
            return {"message": "邮箱已验证", "user": {"email": user["email"]}}

        @app.post("/api/auth/request-reset")
        async def auth_request_reset(request: Request):
            data = await _payload(request)
            dev_token = await run_in_threadpool(
                hosted_auth.request_password_reset, email=str(data.get("email", ""))
            )
            body = {"message": "如果该邮箱已注册，重置链接已生成。"}
            if dev_token:
                body["dev_token"] = dev_token
            return body

        @app.delete("/api/account")
        async def delete_account(request: Request):
            data = await _payload(request)
            try:
                result = await run_in_threadpool(
                    account_service.delete,
                    user=request.state.user,
                    confirm_email=str(data.get("confirm_email", "")),
                )
            except ConfirmationMismatch:
                raise HTTPException(400, "CONFIRMATION_MISMATCH")
            response = JSONResponse({"message": "账号与全部数据已删除", **result})
            response.delete_cookie(AUTH_COOKIE, path="/")
            return response

        @app.post("/api/auth/reset-password")
        async def auth_reset_password(request: Request):
            data = await _payload(request)
            user = await run_in_threadpool(
                hosted_auth.reset_password,
                token=str(data.get("token", "")),
                password=str(data.get("password", "")),
            )
            return {"message": "密码已更新，请重新登录", "user": {"email": user["email"]}}

        @app.get("/api/ops/status")
        def ops_status(request: Request):
            """Aggregate operational metrics for monitoring; token-gated, no PII."""
            if not ops_tokens:
                raise HTTPException(404, "NOT_FOUND")
            incoming = request.headers.get("x-ops-token", "")
            authorized = False
            for candidate in ops_tokens:
                if constant_time_equals(incoming, candidate):
                    authorized = True
            if not authorized:
                return JSONResponse(
                    {"error": {"code": "OPS_UNAUTHORIZED", "message": "监控访问未授权"}},
                    status_code=401,
                )
            report = ops.report()
            # Uptime checks can rely on HTTP status: only critical alerts are 503.
            return JSONResponse(
                report, status_code=503 if report["status"] == "critical" else 200
            )

    @app.get("/api/session")
    def local_session(request: Request):
        paused = abuse.paused()
        is_hosted = hosted_auth is not None
        collection_cap = url_policy.collection_cap(hosted=is_hosted) if url_policy.enabled else None
        if hosted_auth is not None:
            user = getattr(request.state, "user", None)
            if user is None:
                return {
                    "mode": "hosted",
                    "model_provider": "平台模型服务",
                    "user": None,
                    "workspace": None,
                    "capabilities": {
                        "accounts": True,
                        "usage": quota is not None,
                        "delete_account": True,
                        "submissions_paused": paused,
                        "url_ingest": url_policy.enabled,
                        "collection_max_videos": collection_cap,
                        "cookies_manager": False,
                    },
                }
            token = request.state.session_token
            workspace = request.state.workspace
            return {
                "mode": "hosted",
                "model_provider": "平台模型服务",
                "user": {
                    "id": user["id"],
                    "email": user["email"],
                    "email_verified": user["email_verified_at"] is not None,
                },
                "workspace": {"id": workspace["id"], "name": workspace["name"]},
                "csrf_token": csrf_token(hosted_auth.settings.secret_key, token),
                "capabilities": {
                    "accounts": True,
                    "usage": quota is not None,
                    "delete_account": True,
                    "submissions_paused": paused,
                    "url_ingest": url_policy.enabled,
                    "collection_max_videos": collection_cap,
                    "cookies_manager": False,
                },
            }
        tasks.assert_available()
        return {
            "csrf_token": csrf,
            "model_provider": model_provider,
            "capabilities": {
                "submissions_paused": paused,
                "url_ingest": url_policy.enabled,
                "collection_max_videos": collection_cap,
                "cookies_manager": url_policy.enabled,
            },
        }

    if hosted_auth is None:
        @app.get("/api/settings/cookies")
        def get_cookies_status():
            if not url_policy.enabled:
                raise HTTPException(404, "NOT_FOUND")
            return cookies_status_summary(data_root=resolved_data_root, allow_managed=True)

        @app.put("/api/settings/cookies")
        async def put_cookies(request: Request):
            if not url_policy.enabled:
                raise HTTPException(404, "NOT_FOUND")
            max_body_bytes = MAX_COOKIES_BYTES * 2 + 16384
            declared = request.headers.get("content-length")
            if declared is not None:
                try:
                    if int(declared) > max_body_bytes:
                        raise UrlIngestRejected(
                            "Cookie 文件超过 512 KiB 上限，请仅导出所需视频平台的 Cookie。",
                            code="COOKIES_TOO_LARGE",
                            status=413,
                        )
                except ValueError:
                    raise HTTPException(422, "INVALID_PARAMETERS")
            chunks: list[bytes] = []
            received = 0
            try:
                async for chunk in request.stream():
                    received += len(chunk)
                    if received > max_body_bytes:
                        raise UrlIngestRejected(
                            "Cookie 文件超过 512 KiB 上限，请仅导出所需视频平台的 Cookie。",
                            code="COOKIES_TOO_LARGE",
                            status=413,
                        )
                    chunks.append(chunk)
            except ClientDisconnect:
                raise HTTPException(400, "UPLOAD_DISCONNECTED")
            try:
                data = json.loads(b"".join(chunks).decode("utf-8"))
            except Exception:
                raise HTTPException(422, "INVALID_PARAMETERS")
            if not isinstance(data, dict) or not isinstance(data.get("content"), str):
                raise UrlIngestRejected("请提供 Netscape 格式的 cookies.txt 文本。", code="INVALID_COOKIES", status=422)
            return await run_in_threadpool(save_managed_cookies, resolved_data_root, data["content"])

        @app.delete("/api/settings/cookies")
        async def remove_cookies():
            if not url_policy.enabled:
                raise HTTPException(404, "NOT_FOUND")
            return await run_in_threadpool(delete_managed_cookies, resolved_data_root)

    @app.get("/api/usage")
    def usage(request: Request):
        if quota is None:
            raise HTTPException(404, "NOT_FOUND")
        workspace_id = scoped_tasks(request).workspace_id
        payload = quota.summary(workspace_id=workspace_id)
        user = getattr(request.state, "user", None)
        if user is not None:
            payload.update(abuse.snapshot(workspace_id=workspace_id, owner_id=user["id"]))
        if usage_ledger_service is not None:
            payload["llm"] = usage_ledger_service.summary(workspace_id=workspace_id)
            if usage_ledger_service.policy.global_budget_microunits:
                payload["global_budget_microunits"] = usage_ledger_service.policy.global_budget_microunits
                payload["global_spent_microunits"] = usage_ledger_service.global_spend()
        return payload

    @app.get("/api/jobs")
    def list_jobs(request: Request):
        return {"jobs": [summary(j) for j in scoped_tasks(request).list()]}

    @app.post("/api/uploads")
    async def upload(request: Request):
        extension = request.headers.get("x-file-extension", "").lower()
        mime = request.headers.get("content-type", "").split(";")[0].lower()
        try:
            request_key = str(UUID(request.headers.get("idempotency-key", "")))
            declared = int(request.headers.get("content-length", "0"))
        except (ValueError, TypeError):
            raise HTTPException(422, "INVALID_HEADERS")
        if extension not in TYPES or mime != TYPES[extension] or declared < 0:
            raise HTTPException(422, "INVALID_HEADERS")
        if declared > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "UPLOAD_TOO_LARGE")
        scoped = scoped_tasks(request)
        await run_in_threadpool(scoped.assert_available)
        await run_in_threadpool(abuse.ensure_open)
        if usage_ledger_service is not None:
            await run_in_threadpool(usage_ledger_service.ensure_budget)
        temporary, stream = tasks.store.temporary()
        size = 0
        try:
            async with asyncio.timeout(1800):
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_UPLOAD_BYTES:
                        raise HTTPException(413, "UPLOAD_TOO_LARGE")
                    await run_in_threadpool(stream.write, chunk)
                await run_in_threadpool(stream.flush)
                await run_in_threadpool(os.fsync, stream.fileno())
                stream.close()
                tasks.store.validate(temporary, extension=extension, mime=mime, size=size)
                job, created = await run_in_threadpool(scoped.accept, temporary,
                    extension=extension, mime=mime, size=size, request_key=request_key)
                return JSONResponse(summary(job), status_code=202 if created else 200)
        except TimeoutError:
            raise HTTPException(408, "UPLOAD_TIMEOUT")
        except ClientDisconnect:
            raise HTTPException(400, "UPLOAD_DISCONNECTED")
        finally:
            stream.close()
            temporary.unlink(missing_ok=True)

    @app.post("/api/links")
    async def submit_link(request: Request):
        if not url_policy.enabled:
            raise HTTPException(404, "NOT_FOUND")
        data = await _payload(request)
        raw_text = str(data.get("text") or data.get("url") or "").strip()
        mode = str(data.get("mode") or "single").strip().lower()
        if mode not in ("single", "collection"):
            raise UrlIngestRejected(
                "采集模式仅支持 single（单条视频）或 collection（主页/合集）。",
                code="INVALID_PARAMETERS",
                status=422,
            )

        raw_idem = (
            request.headers.get("idempotency-key")
            or str(data.get("idempotency_key") or "")
        ).strip()
        if raw_idem:
            try:
                request_key = str(UUID(raw_idem))
            except ValueError as exc:
                raise UrlIngestRejected("幂等键格式无效。", code="INVALID_HEADERS", status=422) from exc
        else:
            request_key = str(uuid4())

        extracted = extract_url_from_text(raw_text)
        clean_url = await run_in_threadpool(validate_url_fn, extracted)

        scoped = scoped_tasks(request)
        await run_in_threadpool(scoped.assert_available)
        await run_in_threadpool(abuse.ensure_open)
        if usage_ledger_service is not None:
            await run_in_threadpool(usage_ledger_service.ensure_budget)

        is_hosted = hosted_auth is not None
        if mode == "single":
            host = urlsplit(clean_url).hostname or "视频链接"
            fallback_title = str(data.get("title") or "").strip()[:160] or f"链接视频 · {host}"
            job, created = await run_in_threadpool(
                scoped.accept_url,
                url=clean_url,
                title=fallback_title,
                mode="single",
                request_key=request_key,
                enforce_active_slot=True,
            )
            item = summary(job)
            return JSONResponse(
                {**item, "mode": "single", "job": item, "jobs": [item],
                 "admitted": 1, "total_discovered": 1},
                status_code=202 if created else 200,
            )

        # Collection / profile mode: Hosted has a strict hard cap; Self-Hosted defaults to unlimited.
        cap = url_policy.collection_cap(hosted=is_hosted)
        raw_max = data.get("max_videos")
        requested_max: int | None = None
        if raw_max is not None and str(raw_max).strip() != "":
            try:
                requested_max = int(raw_max)
            except (TypeError, ValueError) as exc:
                raise UrlIngestRejected("采集条数上限必须为正整数。", code="INVALID_PARAMETERS", status=422) from exc
            if requested_max < 1:
                raise UrlIngestRejected("采集条数上限必须大于 0。", code="INVALID_PARAMETERS", status=422)
            if cap is not None and requested_max > cap:
                raise UrlIngestRejected(
                    f"公网托管模式单次主页/合集最多采集 {cap} 条视频。",
                    code="COLLECTION_LIMIT_EXCEEDED",
                    status=422,
                    details={"max_videos": cap},
                )
        effective_max = requested_max if requested_max is not None else cap
        # Reject exhausted/busy Hosted users before spawning a 45s yt-dlp discovery child.
        await run_in_threadpool(scoped.preflight_admission, enforce_active_slot=is_hosted)

        cookies_path, _ = resolve_cookies_file(
            data_root=resolved_data_root,
            allow_managed=(not is_hosted),
        )
        if not discover_slots.acquire(blocking=False):
            raise UrlIngestRejected(
                "当前正在解析其他合集链接，请稍候几秒后重试。",
                code="DISCOVERY_BUSY",
                status=429,
            )
        try:
            entries = await run_in_threadpool(
                discover_fn,
                clean_url,
                max_videos=effective_max,
                timeout=url_policy.discover_timeout_seconds,
                cookies_file=cookies_path,
            )
        finally:
            discover_slots.release()
        if effective_max is not None:
            entries = entries[:effective_max]

        admitted_jobs: list[dict] = []
        created_any = False
        skipped_by_limit = 0
        limit_message = ""
        for idx, entry in enumerate(entries):
            entry_url = str(entry.get("url") or "").strip()
            entry_title = str(entry.get("title") or "").strip()[:160] or (
                f"合集视频 #{idx + 1} · {urlsplit(entry_url).hostname or '链接'}"
            )
            child_key = f"{request_key}:{idx}"
            try:
                if usage_ledger_service is not None:
                    await run_in_threadpool(usage_ledger_service.ensure_budget)
                job, created = await run_in_threadpool(
                    scoped.accept_url,
                    url=entry_url,
                    title=entry_title,
                    mode="collection",
                    request_key=child_key,
                    # Hosted enforces active-job slots & all caps; self-hosted allows full queue.
                    enforce_active_slot=is_hosted,
                )
            except (AdmissionRejected, QuotaExceeded, GlobalBudgetExceeded) as exc:
                if not admitted_jobs:
                    raise
                skipped_by_limit = len(entries) - len(admitted_jobs)
                limit_message = str(exc)
                break
            admitted_jobs.append(summary(job))
            created_any = created_any or created

        return JSONResponse(
            {
                "mode": "collection",
                "job": admitted_jobs[0],
                "jobs": admitted_jobs,
                "admitted": len(admitted_jobs),
                "total_discovered": len(entries),
                "max_videos": cap,
                "skipped_by_limit": skipped_by_limit,
                "limit_message": limit_message,
            },
            status_code=202 if created_any else 200,
        )

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: UUID, request: Request):
        scoped = scoped_tasks(request)
        return summary(require_job_owner(request, scoped.get(str(job_id))))

    def ready(request: Request, job_id):
        scoped = scoped_tasks(request)
        require_job_owner(request, scoped.get(str(job_id)))
        try:
            return scoped.result(str(job_id))
        except ValueError:
            raise HTTPException(409, "RESULT_NOT_READY")

    @app.get("/api/jobs/{job_id}/result")
    def result(job_id: UUID, request: Request):
        return ready(request, job_id)

    @app.get("/api/jobs/{job_id}/export")
    def export(job_id: UUID, request: Request):
        return PlainTextResponse(ready(request, job_id)["markdown"], headers={"Content-Disposition": 'attachment; filename="learning-manual.md"'})

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel(job_id: UUID, request: Request):
        scoped = scoped_tasks(request)
        require_job_owner(request, scoped.get(str(job_id)))
        JobRepository(engine).cancel_owned(workspace_id=scoped.workspace_id, job_id=str(job_id))
        if quota is not None:
            quota.release(workspace_id=scoped.workspace_id, job_id=str(job_id))
        return summary(scoped.get(str(job_id)))

    @app.delete("/api/jobs/{job_id}")
    def remove(job_id: UUID, request: Request):
        scoped = scoped_tasks(request)
        require_job_owner(request, scoped.get(str(job_id)))
        scoped.begin_delete(str(job_id))
        if quota is not None:
            quota.release(workspace_id=scoped.workspace_id, job_id=str(job_id))
        try:
            done = scoped.finish_delete(str(job_id))
        except OSError:
            done = False
        return Response(status_code=204) if done else JSONResponse({"status": "deleting"}, status_code=202)

    return app


def initialize(engine):
    from datetime import datetime, timezone
    from sqlalchemy.dialects.postgresql import insert
    create_schema(engine)
    repo = UserRepository(engine)
    owner = repo.get_by_email("selfhosted@localhost.invalid") or repo.create(
        email="selfhosted@localhost.invalid", password_hash="!local-only!")
    workspace_id = str(uuid5(NAMESPACE_URL, f"vidnote:local-workspace:{owner['id']}"))
    with engine.begin() as conn:
        conn.execute(insert(workspaces).values(id=workspace_id, owner_user_id=owner["id"],
            name="我的学习空间", created_at=datetime.now(timezone.utc)).on_conflict_do_nothing())
    return workspace_id


def resolve_local_workspace_id(engine) -> str:
    owner = UserRepository(engine).get_by_email("selfhosted@localhost.invalid")
    if owner is None or owner.get("status") != "active" or owner.get("deleted_at") is not None:
        raise NotFoundError("本地默认工作区尚未初始化")
    workspace_id = str(uuid5(NAMESPACE_URL, f"vidnote:local-workspace:{owner['id']}"))
    with engine.connect() as conn:
        exists = conn.execute(
            select(workspaces.c.id).where(
                workspaces.c.id == workspace_id,
                workspaces.c.owner_user_id == owner["id"],
            )
        ).first()
    if exists is None:
        raise NotFoundError("本地默认工作区尚未初始化")
    return workspace_id


def probe_health(*, port: int, origin: str, timeout: float = 5.0, allow_public_https: bool = False) -> int:
    import json
    import urllib.request

    parts = urlsplit(origin.strip())
    try:
        _ = parts.port
    except ValueError:
        return 1
    is_loopback = parts.hostname in ("127.0.0.1", "localhost")
    if not parts.netloc or parts.path or parts.query or parts.fragment or parts.username is not None:
        return 1
    if not is_loopback:
        if not allow_public_https or parts.scheme != "https":
            return 1
    elif parts.scheme not in ("http", "https"):
        return 1
    req = urllib.request.Request(
        f"http://127.0.0.1:{int(port)}/healthz",
        headers={"Host": parts.netloc.lower()},
        method="GET",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            if resp.status != 200:
                return 1
            body = json.loads(resp.read().decode("utf-8"))
            return 0 if body.get("status") == "ok" else 1
    except Exception:
        return 1


def main(argv=None):
    parser = argparse.ArgumentParser(description="VidNote loopback-only upload beta")
    parser.add_argument("--init", action="store_true", help="explicitly create development schema/local owner")
    parser.add_argument("--healthcheck", action="store_true", help="probe local /healthz HTTP endpoint")
    parser.add_argument("--use-local-workspace", action="store_true",
                        help="use initialized local workspace when VIDNOTE_WORKSPACE_ID is unset")
    parser.add_argument("--host", default=os.environ.get("VIDNOTE_BIND_HOST", "127.0.0.1"),
                        help="bind address (127.0.0.1 on host; 0.0.0.0 inside loopback-mapped container)")
    parser.add_argument("--origin", default="", help="exact loopback origin (default http://127.0.0.1:<port>)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("VIDNOTE_PORT", "8001")))
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--create-invite", nargs="?", const="", default=None,
                         help="create one invite code in hosted mode and print it once")
    actions.add_argument("--pause", action="store_true",
                         help="hosted: stop accepting new jobs (workers stop claiming)")
    actions.add_argument("--resume", action="store_true",
                         help="hosted: resume accepting new jobs")
    actions.add_argument("--status", action="store_true",
                         help="hosted: print the pause switch and abuse limits")
    actions.add_argument("--ops", action="store_true",
                         help="print operational metrics and alerts as JSON (exit 3 on alerts)")
    parser.add_argument("--invite-uses", type=int, default=1,
                        help="how many accounts a new invite code may create (default 1)")
    parser.add_argument("--actor", default="cli",
                        help="audit actor recorded by --pause/--resume (default cli)")
    args = parser.parse_args(argv)
    origin = args.origin or os.environ.get("VIDNOTE_ORIGIN", "").strip() or f"http://127.0.0.1:{args.port}"
    hosted_enabled = os.environ.get("VIDNOTE_HOSTED_ACCOUNTS", "").strip().lower() in ("1", "true", "yes", "on")
    if args.healthcheck:
        return probe_health(port=args.port, origin=origin, allow_public_https=hosted_enabled)
    if args.host not in ("127.0.0.1", "0.0.0.0"):
        log.error("UPLOAD_SERVER_STARTUP_FAILED: unsupported bind host")
        return 1
    engine = None
    try:
        from sqlalchemy.engine import make_url
        from vidnote.config import load_config, read_secret, resolve_database_url

        url = resolve_database_url()
        if not url:
            raise RuntimeError("VIDNOTE_DATABASE_URL is required")
        options = str(make_url(url).query.get("options", "")) + " -cstatement_timeout=10000"
        engine = make_postgres_engine(url, pool_pre_ping=True, hide_parameters=True,
                                      connect_args={"connect_timeout": 10, "options": options})
        if args.init:
            print(f"VIDNOTE_WORKSPACE_ID={initialize(engine)}")
            return 0
        if args.ops:
            report = OpsService(engine, ops_policy_from_environment()).report()
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 3 if report["alerts"] else 0
        hosted = None
        if hosted_enabled:
            secret = read_secret("VIDNOTE_SECRET_KEY")
            if len(secret) < 32:
                raise RuntimeError("VIDNOTE_HOSTED_ACCOUNTS requires VIDNOTE_SECRET_KEY (>= 32 chars)")
            previous_secret = read_secret("VIDNOTE_SECRET_KEY_PREVIOUS")
            origin_is_loopback = urlsplit(origin.strip()).hostname in ("127.0.0.1", "localhost")
            raw_dev_tokens = (os.environ.get("VIDNOTE_AUTH_DEV_TOKENS") or "").strip()
            dev_tokens = (raw_dev_tokens != "0") if raw_dev_tokens else origin_is_loopback
            hosted = AuthService(
                engine,
                AuthSettings(
                    secret_key=secret,
                    previous_secret_key=previous_secret,
                    session_ttl_seconds=int(os.environ.get("VIDNOTE_SESSION_TTL_SECONDS", "604800")),
                    dev_tokens=dev_tokens,
                ),
            )
        if args.create_invite is not None:
            if hosted is None:
                raise RuntimeError("--create-invite requires VIDNOTE_HOSTED_ACCOUNTS=1")
            if args.invite_uses < 1:
                raise RuntimeError("--invite-uses must be positive")
            print(f"VIDNOTE_INVITE_CODE={hosted.create_invite(note=args.create_invite, max_uses=args.invite_uses)}")
            print(f"VIDNOTE_INVITE_USES={args.invite_uses}")
            return 0
        if args.pause or args.resume or args.status:
            if hosted is None:
                raise RuntimeError("abuse controls require VIDNOTE_HOSTED_ACCOUNTS=1")
            guard = abuse_from_environment(engine)
            actor = (args.actor or "").strip() or "cli"
            if args.pause:
                guard.set_paused(True, actor=actor)
                print("VIDNOTE_SUBMISSIONS_PAUSED=1")
            elif args.resume:
                guard.set_paused(False, actor=actor)
                print("VIDNOTE_SUBMISSIONS_PAUSED=0")
            else:
                policy = guard.policy
                print(f"VIDNOTE_SUBMISSIONS_PAUSED={int(guard.paused())}")
                print(f"VIDNOTE_PAUSE_MESSAGE={policy.pause_message}")
                print(f"VIDNOTE_MAX_ACTIVE_JOBS={policy.max_active_jobs}")
                print(f"VIDNOTE_DAILY_JOB_LIMIT={policy.daily_job_limit}")
                print(f"VIDNOTE_DAILY_MEDIA_MINUTES={policy.daily_media_minutes}")
                print(f"VIDNOTE_MONTHLY_JOB_LIMIT={policy.monthly_job_limit}")
            return 0
        root = Path(os.environ.get("VIDNOTE_ROOT", ".")).resolve()
        workspace_id = os.environ.get("VIDNOTE_WORKSPACE_ID", "").strip()
        if not workspace_id:
            if not args.use_local_workspace:
                raise RuntimeError("VIDNOTE_WORKSPACE_ID is required")
            workspace_id = resolve_local_workspace_id(engine)
        app = create_app(engine, media_root=Path(os.environ.get("VIDNOTE_MEDIA_ROOT", str(root / "data" / "private_media"))),
                         workspace_id=workspace_id, origin=origin,
                         model_provider=urlsplit(load_config(root).llm_base_url).hostname or "已配置的模型服务",
                         hosted_auth=hosted,
                         data_root=Path(os.environ.get("VIDNOTE_DATA_ROOT", str(root / "data"))).resolve())
        import uvicorn
        uvicorn.run(app, host=args.host, port=args.port, access_log=False)
        return 0
    except Exception:
        log.error("UPLOAD_SERVER_STARTUP_FAILED: check database, schema and VIDNOTE_WORKSPACE_ID")
        return 1
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
