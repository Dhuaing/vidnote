"""Lease-fenced persistence of private upload artifacts."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert

from vidnote.adapters.db.core import (
    analysis_jobs, bloggers, knowledge_point_sources, knowledge_points, media_objects,
    ocr_frames, transcripts, users, videos, workspaces,
)
from vidnote.application.jobs import LeaseLost


def artifact_id(job_id: str, kind: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"vidnote:upload:{job_id}:{kind}"))


class UploadArtifacts:
    def __init__(self, engine):
        self.engine = engine

    @staticmethod
    def _authorized(job):
        return (
            select(analysis_jobs)
            .join(workspaces, analysis_jobs.c.workspace_id == workspaces.c.id)
            .join(users, workspaces.c.owner_user_id == users.c.id)
            .where(analysis_jobs.c.id == job["id"],
                   analysis_jobs.c.workspace_id == job["workspace_id"],
                   analysis_jobs.c.created_by == job["created_by"],
                   users.c.id == analysis_jobs.c.created_by,
                   users.c.status == "active", users.c.deleted_at.is_(None))
        )

    def authorize(self, job) -> bool:
        with self.engine.connect() as conn:
            return conn.execute(self._authorized(job)).first() is not None

    def _lock(self, conn, job):
        # Match admission/deletion's lock order: owner/workspace before job.
        # Taking all joined rows in one query could lock job first and deadlock
        # against deletion, which already holds the owner lock.
        owner = conn.execute(select(workspaces.c.owner_user_id).join(
            users, users.c.id == workspaces.c.owner_user_id).where(
                workspaces.c.id == job["workspace_id"], users.c.id == job["created_by"],
                users.c.status == "active", users.c.deleted_at.is_(None),
            ).with_for_update(of=[users, workspaces])).first()
        if owner is None:
            raise LeaseLost("artifact owner is no longer active")
        row = conn.execute(self._authorized(job).where(
            analysis_jobs.c.status == "running",
            analysis_jobs.c.attempts == job["attempts"],
            analysis_jobs.c.lease_until > func.clock_timestamp(),
        ).with_for_update(of=[analysis_jobs])).first()
        if row is None:
            raise LeaseLost("artifact write rejected")
        # Recheck the wall clock after acquiring locks: the lock wait itself may
        # have consumed the lease while no row changed to trigger a re-evaluation.
        if not conn.execute(select(analysis_jobs.c.id).where(
            analysis_jobs.c.id == job["id"], analysis_jobs.c.lease_until > func.clock_timestamp(),
        )).first():
            raise LeaseLost("lease expired while waiting for artifact locks")

    def has_media(self, job) -> bool:
        with self.engine.connect() as conn:
            return conn.execute(select(media_objects.c.id).where(
                media_objects.c.workspace_id == job["workspace_id"],
                media_objects.c.job_id == job["id"],
                media_objects.c.deleted_at.is_(None),
                media_objects.c.expires_at > func.now(),
            )).first() is not None

    def register_media(
        self,
        job,
        temporary: Path,
        *,
        store,
        extension: str = "mp4",
        mime: str = "video/mp4",
        size: int,
    ) -> dict:
        """Lease-fenced atomic registration of a fetched video into private storage."""
        ws, jid = job["workspace_id"], job["id"]
        oid = str(uuid4())
        now = datetime.now(timezone.utc)
        store.validate(temporary, extension=extension, mime=mime, size=size)
        key, target = store.destination(ws, jid, oid, extension)
        moved = False
        committed = False
        try:
            with self.engine.begin() as conn:
                self._lock(conn, job)
                existing = conn.execute(select(media_objects).where(
                    media_objects.c.workspace_id == ws,
                    media_objects.c.job_id == jid,
                    media_objects.c.deleted_at.is_(None),
                    media_objects.c.expires_at > func.now(),
                )).mappings().first()
                if existing is not None:
                    return dict(existing)
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                temporary.replace(target)
                moved = True
                row = conn.execute(media_objects.insert().values(
                    id=oid, workspace_id=ws, job_id=jid, object_key=key,
                    media_type=mime, size_bytes=size, created_at=now,
                    expires_at=now + timedelta(days=7),
                ).returning(*media_objects.c)).mappings().one()
            committed = True
            return dict(row)
        finally:
            if moved and not committed:
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    pass

    def media(self, job):
        with self.engine.connect() as conn:
            rows = conn.execute(select(media_objects).where(
                media_objects.c.workspace_id == job["workspace_id"],
                media_objects.c.job_id == job["id"],
                media_objects.c.deleted_at.is_(None), media_objects.c.expires_at > func.now(),
            )).mappings().all()
        if len(rows) != 1:
            raise ValueError("upload job requires exactly one live media object")
        return dict(rows[0])

    def extraction(self, job):
        with self.engine.connect() as conn:
            row = conn.execute(select(transcripts).where(
                transcripts.c.workspace_id == job["workspace_id"],
                transcripts.c.video_id == artifact_id(job["id"], "video"),
            )).mappings().one()
            ocr = conn.execute(select(ocr_frames.c.frames).where(
                ocr_frames.c.workspace_id == job["workspace_id"],
                ocr_frames.c.video_id == artifact_id(job["id"], "video"),
            )).scalar_one()
        return {"full_text": row["full_text"], "segments": row["segments"], "ocr": ocr}

    def has_extraction(self, job):
        with self.engine.connect() as conn:
            return conn.execute(select(transcripts.c.id).where(
                transcripts.c.workspace_id == job["workspace_id"],
                transcripts.c.video_id == artifact_id(job["id"], "video"),
            )).first() is not None

    def has_knowledge(self, job):
        with self.engine.connect() as conn:
            meta = conn.execute(select(videos.c.metadata).where(
                videos.c.workspace_id == job["workspace_id"],
                videos.c.id == artifact_id(job["id"], "video"),
            )).scalar_one_or_none()
        return bool(meta and meta.get("knowledge_complete"))

    def save_extraction(self, job, data):
        ws, jid = job["workspace_id"], job["id"]
        now = datetime.now(timezone.utc)
        bid, vid = artifact_id(jid, "blogger"), artifact_id(jid, "video")
        with self.engine.begin() as conn:
            self._lock(conn, job)
            conn.execute(insert(bloggers).values(
                id=bid, workspace_id=ws, source_key=f"upload:{jid}", display_name="上传视频",
                metadata={}, created_at=now).on_conflict_do_nothing())
            conn.execute(insert(videos).values(
                id=vid, workspace_id=ws, blogger_id=bid, source_key=f"upload:{jid}",
                source_label="V1", metadata={}, created_at=now).on_conflict_do_nothing())
            for table, values in (
                (transcripts, {"source": "asr", "full_text": data["full_text"], "segments": data["segments"]}),
                (ocr_frames, {"frames": data["ocr"]}),
            ):
                conn.execute(insert(table).values(
                    id=artifact_id(jid, table.name), workspace_id=ws, video_id=vid,
                    created_at=now, updated_at=now, **values,
                ).on_conflict_do_update(index_elements=[table.c.workspace_id, table.c.video_id],
                                        set_={**values, "updated_at": now}))
            conn.execute(media_objects.update().where(
                media_objects.c.workspace_id == ws, media_objects.c.job_id == jid,
                media_objects.c.deleted_at.is_(None),
            ).values(expires_at=now + timedelta(hours=24)))

    def save_knowledge(self, job, points, *, markdown, model):
        ws, jid = job["workspace_id"], job["id"]
        vid, now = artifact_id(jid, "video"), datetime.now(timezone.utc)
        with self.engine.begin() as conn:
            self._lock(conn, job)
            conn.execute(delete(knowledge_points).where(
                knowledge_points.c.workspace_id == ws, knowledge_points.c.video_id == vid))
            for i, point in enumerate(points):
                pid = artifact_id(jid, f"point:{i}")
                conn.execute(knowledge_points.insert().values(
                    id=pid, workspace_id=ws, video_id=vid, source_label="V1", model=model,
                    category=point.category, content=point.content, quote=point.quote,
                    difficulty=point.difficulty, status=point.status, source_t=point.source_t,
                    created_at=now, updated_at=now))
                conn.execute(knowledge_point_sources.insert().values(
                    workspace_id=ws, point_id=pid, video_id=vid, source_label="V1",
                    source_t=point.source_t, quote=point.quote))
            # Result belongs to this job's video; progress carries no private content.
            conn.execute(videos.update().where(videos.c.workspace_id == ws, videos.c.id == vid)
                         .values(metadata={"knowledge_complete": True, "manual_markdown": markdown}))
