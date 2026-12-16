"""Transactional upload admission, private reads and recoverable deletion."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import shutil
from uuid import uuid4
import time
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from vidnote.adapters.db.core import (
    analysis_jobs, bloggers, job_admissions, knowledge_points, media_objects, users, videos, workspaces,
)
from vidnote.adapters.db.errors import NotFoundError, RepositoryConflictError
from vidnote.adapters.db.job_artifacts import artifact_id


WEB_SOURCE_TYPES = ("upload", "url")


class UploadTasks:
    def __init__(self, engine, store, workspace_id: str, *, quota=None, abuse=None):
        self.engine, self.store, self.workspace_id = engine, store, workspace_id
        self.quota = quota
        self.abuse = abuse
        self._last_sweep = 0.0
        self._hosted_cache: dict[str, UploadTasks] = {}

    def owner(self, conn, *, lock=False):
        stmt = select(workspaces.c.owner_user_id).join(users, users.c.id == workspaces.c.owner_user_id).where(
            workspaces.c.id == self.workspace_id, users.c.status == "active", users.c.deleted_at.is_(None))
        if lock:
            stmt = stmt.with_for_update(of=[users, workspaces])
        owner = conn.execute(stmt).scalar_one_or_none()
        if owner is None:
            raise NotFoundError("工作区不可用")
        return owner

    def accept(self, temporary, *, extension, mime, size, request_key):
        jid, oid, now = str(uuid4()), str(uuid4()), datetime.now(timezone.utc)
        key, target = self.store.destination(self.workspace_id, jid, oid, extension)
        moved = False
        committed = False
        try:
            with self.engine.begin() as conn:
                owner = self.owner(conn, lock=True)
                existing = conn.execute(select(analysis_jobs).where(
                    analysis_jobs.c.workspace_id == self.workspace_id,
                    analysis_jobs.c.idempotency_key == request_key)).mappings().one_or_none()
                if existing is not None:
                    return dict(existing), False
                # Reserve before inserting so a denial leaves no job or media row.
                reserved = self.quota.reserve(conn, workspace_id=self.workspace_id, now=now) if self.quota else 0
                # Abuse caps run under the same owner lock as the insert, so
                # concurrent admissions cannot exceed the configured slots.
                # Monthly quota is checked first: when both are exhausted the
                # user sees the hard allowance, not a transient concurrency cap.
                if self.abuse is not None:
                    self.abuse.check_admission(
                        conn, workspace_id=self.workspace_id, owner_id=owner, now=now,
                        reserve_seconds=reserved,
                    )
                job = conn.execute(analysis_jobs.insert().values(
                    id=jid, workspace_id=self.workspace_id, created_by=owner, source_type="upload",
                    status="queued", stage="queued", progress={}, idempotency_key=request_key,
                    attempts=0, quota_reserved=reserved, created_at=now, updated_at=now,
                ).returning(*analysis_jobs.c)).mappings().one()
                # Append-only admission log: daily/monthly caps must survive the
                # user deleting the task (and therefore its analysis_jobs row).
                conn.execute(job_admissions.insert().values(
                    id=str(uuid4()), workspace_id=self.workspace_id, owner_id=owner,
                    job_id=jid, created_at=now))
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                temporary.replace(target)
                moved = True
                conn.execute(media_objects.insert().values(
                    id=oid, workspace_id=self.workspace_id, job_id=jid, object_key=key,
                    media_type=mime, size_bytes=size, created_at=now, expires_at=now + timedelta(days=7)))
                if self.quota:
                    self.quota.record(conn, workspace_id=self.workspace_id, job_id=jid,
                                      reserved_seconds=reserved, now=now)
            committed = True
            return dict(job), True
        except IntegrityError as exc:
            # The only remaining unique constraint here is the idempotency key:
            # a concurrent duplicate submission should return that job, not fail.
            with self.engine.connect() as conn:
                existing = conn.execute(select(analysis_jobs).where(
                    analysis_jobs.c.workspace_id == self.workspace_id,
                    analysis_jobs.c.idempotency_key == request_key)).mappings().one_or_none()
            if existing is not None:
                return dict(existing), False
            # Do not misreport foreign-key/object-key failures as "job busy".
            raise RepositoryConflictError("任务创建失败，请重试") from exc
        finally:
            # Commit failure leaves no API-visible job; clear the moved file.
            # A process crash in this window is handled by orphan cleanup below.
            if moved and not committed:
                try:
                    with self.engine.connect() as conn:
                        registered = conn.execute(select(media_objects.c.id).where(media_objects.c.id == oid)).first()
                    if not registered:
                        target.unlink(missing_ok=True)
                except Exception:
                    pass  # Ambiguous commit: preserve bytes until orphan reconciliation.

    def accept_url(
        self,
        *,
        url: str,
        title: str = "",
        mode: str = "single",
        request_key: str,
        enforce_active_slot: bool = True,
    ):
        jid, now = str(uuid4()), datetime.now(timezone.utc)
        progress = {"source_url": url, "ingest_mode": mode}
        if title:
            progress["title"] = title[:160]
        try:
            with self.engine.begin() as conn:
                owner = self.owner(conn, lock=True)
                existing = conn.execute(select(analysis_jobs).where(
                    analysis_jobs.c.workspace_id == self.workspace_id,
                    analysis_jobs.c.idempotency_key == request_key)).mappings().one_or_none()
                if existing is not None:
                    return dict(existing), False
                reserved = self.quota.reserve(conn, workspace_id=self.workspace_id, now=now) if self.quota else 0
                if self.abuse is not None:
                    self.abuse.check_admission(
                        conn, workspace_id=self.workspace_id, owner_id=owner, now=now,
                        reserve_seconds=reserved,
                        enforce_active_slot=enforce_active_slot,
                    )
                job = conn.execute(analysis_jobs.insert().values(
                    id=jid, workspace_id=self.workspace_id, created_by=owner, source_type="url",
                    status="queued", stage="queued", progress=progress, idempotency_key=request_key,
                    attempts=0, quota_reserved=reserved, created_at=now, updated_at=now,
                ).returning(*analysis_jobs.c)).mappings().one()
                conn.execute(job_admissions.insert().values(
                    id=str(uuid4()), workspace_id=self.workspace_id, owner_id=owner,
                    job_id=jid, created_at=now))
                if self.quota:
                    self.quota.record(conn, workspace_id=self.workspace_id, job_id=jid,
                                      reserved_seconds=reserved, now=now)
            return dict(job), True
        except IntegrityError as exc:
            with self.engine.connect() as conn:
                existing = conn.execute(select(analysis_jobs).where(
                    analysis_jobs.c.workspace_id == self.workspace_id,
                    analysis_jobs.c.idempotency_key == request_key)).mappings().one_or_none()
            if existing is not None:
                return dict(existing), False
            raise RepositoryConflictError("任务创建失败，请重试") from exc

    def assert_available(self):
        with self.engine.connect() as conn:
            return self.owner(conn)

    def preflight_admission(self, *, enforce_active_slot: bool = True) -> None:
        """Read-only admission check before expensive collection discovery."""
        now = datetime.now(timezone.utc)
        with self.engine.connect() as conn:
            owner = self.owner(conn, lock=False)
            reserved = self.quota.reserve(conn, workspace_id=self.workspace_id, now=now) if self.quota else 0
            if self.abuse is not None:
                self.abuse.check_admission(
                    conn, workspace_id=self.workspace_id, owner_id=owner, now=now,
                    reserve_seconds=reserved,
                    enforce_active_slot=enforce_active_slot,
                )

    def get(self, job_id):
        with self.engine.connect() as conn:
            self.owner(conn)
            row = conn.execute(select(analysis_jobs).where(
                analysis_jobs.c.workspace_id == self.workspace_id,
                analysis_jobs.c.source_type.in_(WEB_SOURCE_TYPES), analysis_jobs.c.id == job_id,
            )).mappings().one_or_none()
        if row is None:
            raise NotFoundError("任务不存在")
        return dict(row)

    def list(self):
        with self.engine.connect() as conn:
            self.owner(conn)
            rows = conn.execute(select(analysis_jobs).where(
                analysis_jobs.c.workspace_id == self.workspace_id,
                analysis_jobs.c.source_type.in_(WEB_SOURCE_TYPES),
            ).order_by(analysis_jobs.c.created_at.desc()).limit(200)).mappings().all()
        return [dict(row) for row in rows]

    def result(self, job_id):
        job = self.get(job_id)
        if job["status"] != "succeeded" or job["stage"] == "deleting":
            raise ValueError("结果尚未就绪")
        with self.engine.connect() as conn:
            meta = conn.execute(select(videos.c.metadata).where(
                videos.c.workspace_id == self.workspace_id, videos.c.id == artifact_id(job_id, "video"),
            )).scalar_one_or_none()
            points = conn.execute(select(knowledge_points.c.content, knowledge_points.c.quote,
                knowledge_points.c.source_t, knowledge_points.c.source_label).where(
                    knowledge_points.c.workspace_id == self.workspace_id,
                    knowledge_points.c.video_id == artifact_id(job_id, "video"),
                    knowledge_points.c.status == "active",
                ).order_by(knowledge_points.c.created_at, knowledge_points.c.id)).mappings().all()
        if not meta or not meta.get("knowledge_complete"):
            raise ValueError("结果尚未就绪")
        return {"markdown": meta["manual_markdown"], "points": [dict(p) for p in points]}

    def begin_delete(self, job_id):
        with self.engine.begin() as conn:
            self.owner(conn, lock=True)
            row = conn.execute(select(analysis_jobs).where(
                analysis_jobs.c.workspace_id == self.workspace_id, analysis_jobs.c.id == job_id,
                analysis_jobs.c.source_type.in_(WEB_SOURCE_TYPES),
            ).with_for_update()).mappings().one_or_none()
            if row is None:
                raise NotFoundError("任务不存在")
            if row["stage"] != "deleting":
                now = datetime.now(timezone.utc)
                deadline = row["lease_until"]
                if deadline is not None and row["status"] in ("running", "cancelled"):
                    # A lease about to expire is not proof the media child has
                    # already observed cancellation. Allow one full stop grace.
                    deadline = max(deadline, now + timedelta(seconds=60))
                elif row["status"] != "running":
                    deadline = None
                conn.execute(analysis_jobs.update().where(analysis_jobs.c.id == job_id).values(
                    status="cancelled", stage="deleting", updated_at=now, lease_until=deadline))

    def finish_delete(self, job_id):
        with self.engine.begin() as conn:
            row = conn.execute(select(analysis_jobs).where(
                analysis_jobs.c.workspace_id == self.workspace_id, analysis_jobs.c.id == job_id,
                analysis_jobs.c.stage == "deleting",
            ).with_for_update()).mappings().one_or_none()
            if row is None:
                return True
            if row["lease_until"] and row["lease_until"] > datetime.now(timezone.utc):
                return False
            self.store.remove_job_files(self.workspace_id, job_id)
            conn.execute(delete(bloggers).where(bloggers.c.workspace_id == self.workspace_id,
                                               bloggers.c.id == artifact_id(job_id, "blogger")))
            conn.execute(delete(analysis_jobs).where(analysis_jobs.c.id == job_id))
        return True

    def maintain(self):
        # Internal cleanup continues even if the owner was disabled after deletion.
        with self.engine.connect() as conn:
            pending = conn.execute(select(analysis_jobs.c.id).where(
                analysis_jobs.c.workspace_id == self.workspace_id, analysis_jobs.c.stage == "deleting",
            ).limit(100)).scalars().all()
        for jid in pending:
            try:
                self.finish_delete(jid)
            except OSError:
                pass  # Keep the tombstone and retry; never report successful deletion.
        with self.engine.begin() as conn:
            expired = conn.execute(select(media_objects).where(
                media_objects.c.workspace_id == self.workspace_id, media_objects.c.deleted_at.is_(None),
                media_objects.c.expires_at <= func.now(),
            ).limit(100).with_for_update(skip_locked=True)).mappings().all()
            for item in expired:
                job = conn.execute(select(analysis_jobs.c.status, analysis_jobs.c.lease_until).where(
                    analysis_jobs.c.id == item["job_id"])).mappings().one_or_none()
                if job and job["status"] in ("running", "cancelled") and job["lease_until"] and job["lease_until"] > datetime.now(timezone.utc):
                    continue
                try:
                    self.store.remove_job_files(self.workspace_id, item["job_id"])
                except OSError:
                    continue
                conn.execute(media_objects.update().where(media_objects.c.id == item["id"])
                             .values(deleted_at=datetime.now(timezone.utc)))
        self.store.clear_stale_incoming()
        if time.monotonic() - self._last_sweep > 60:
            self.reconcile_orphans()
            self._last_sweep = time.monotonic()

    def reconcile_orphans(self):
        now = time.time()
        for base in (self.store.root, self.store.root / ".work"):
            is_work = base == self.store.root / ".work"
            parent = base / self.workspace_id
            if not parent.is_dir() or parent.is_symlink():
                continue
            for directory in parent.iterdir():
                try:
                    jid = str(UUID(directory.name))
                    if not directory.is_dir() or directory.is_symlink():
                        continue
                    mtime = directory.stat().st_mtime
                    with self.engine.connect() as conn:
                        row = conn.execute(select(analysis_jobs.c.status).where(
                            analysis_jobs.c.id == jid
                        )).mappings().one_or_none()
                    if row is None and mtime < now - 7 * 86400:
                        self.store.remove_job_files(self.workspace_id, jid)
                    elif is_work and row is not None and row["status"] in ("failed", "cancelled", "succeeded") and mtime < now - 3600:
                        shutil.rmtree(directory, ignore_errors=True)
                except (ValueError, OSError):
                    continue

    def maintain_hosted(self):
        """Sweep every workspace with a tombstone or expired media.

        Hosted deployments create one workspace per account, so the bootstrap
        instance alone would never clean real tenants. Instances are cached so
        each workspace keeps its own orphan-sweep throttle.
        """
        with self.engine.connect() as conn:
            pending = set(conn.execute(
                select(analysis_jobs.c.workspace_id)
                .where(analysis_jobs.c.stage == "deleting").distinct()
            ).scalars().all())
            expired = set(conn.execute(
                select(media_objects.c.workspace_id)
                .where(media_objects.c.deleted_at.is_(None),
                       media_objects.c.expires_at <= func.now()).distinct()
            ).scalars().all())
        for workspace_id in {str(ws) for ws in pending | expired}:
            task = self._workspace_tasks(workspace_id)
            try:
                task.maintain()
            except OSError:
                continue
        self.store.clear_stale_incoming()
        if time.monotonic() - self._last_sweep > 300:
            self._reconcile_deleted_workspaces()
            self._last_sweep = time.monotonic()

    def _reconcile_deleted_workspaces(self) -> None:
        """Sweep orphan media/.work trees left after active-job account deletion."""
        now = time.time()
        for base in (self.store.root, self.store.root / ".work"):
            if not base.is_dir() or base.is_symlink():
                continue
            for entry in base.iterdir():
                try:
                    ws_id = str(UUID(entry.name))
                    if not entry.is_dir() or entry.is_symlink() or entry.stat().st_mtime >= now - 300:
                        continue
                    with self.engine.connect() as conn:
                        exists = conn.execute(select(workspaces.c.id).where(workspaces.c.id == ws_id)).first()
                    if not exists:
                        self.store.remove_workspace_tree(ws_id)
                except (ValueError, OSError):
                    continue

    def _workspace_tasks(self, workspace_id: str) -> "UploadTasks":
        # Bounded by the number of workspaces (invite-only beta scale); if the
        # tenant count grows, evict idle entries or move cleanup to a dedicated
        # maintenance job that enumerates workspaces instead of caching them.
        cached = self._hosted_cache.get(workspace_id)
        if cached is None:
            cached = UploadTasks(self.engine, self.store, workspace_id,
                                 quota=self.quota, abuse=self.abuse)
            self._hosted_cache[workspace_id] = cached
        return cached
