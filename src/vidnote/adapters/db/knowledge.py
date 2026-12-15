"""PostgreSQL Core repositories for bloggers, videos, transcripts, OCR, and knowledge points."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Sequence
from uuid import uuid4

from sqlalchemy import and_, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from vidnote.adapters.db.core import (
    bloggers,
    knowledge_point_sources,
    knowledge_points,
    ocr_frames,
    transcripts,
    videos,
)
from vidnote.adapters.db.errors import NotFoundError, RepositoryConflictError, row_dict, utcnow

_VALID_DIFFICULTIES = frozenset({"入门", "进阶", "高级"})
_LABEL_NUM_RE = re.compile(r"^V(\d+)$")


def _next_source_label(existing_labels: Sequence[str]) -> str:
    max_num = 0
    for lbl in existing_labels:
        m = _LABEL_NUM_RE.match((lbl or "").strip())
        if m:
            max_num = max(max_num, int(m.group(1)))
    return f"V{max_num + 1}"


def _escape_like(kw: str) -> str:
    return kw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class BloggerVideoRepository:
    """Workspace-scoped PostgreSQL Core repository for creator/video/knowledge assets."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def upsert_blogger(
        self,
        *,
        workspace_id: str,
        source_key: str,
        display_name: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = utcnow()
        blogger_id = str(uuid4())
        meta = dict(metadata or {})
        stmt = (
            pg_insert(bloggers)
            .values(
                id=blogger_id,
                workspace_id=workspace_id,
                source_key=source_key,
                display_name=display_name,
                metadata=meta,
                created_at=now,
            )
            .on_conflict_do_update(
                index_elements=[bloggers.c.workspace_id, bloggers.c.source_key],
                set_={"display_name": display_name, "metadata": meta},
            )
            .returning(*bloggers.c)
        )
        with self._engine.begin() as conn:
            row = conn.execute(stmt).mappings().one()
        return dict(row)

    def get_blogger(self, *, workspace_id: str, source_key: str) -> dict[str, Any] | None:
        query = select(bloggers).where(
            bloggers.c.workspace_id == workspace_id,
            bloggers.c.source_key == source_key,
        )
        with self._engine.connect() as conn:
            row = conn.execute(query).mappings().one_or_none()
        return row_dict(row)

    def upsert_video(
        self,
        *,
        workspace_id: str,
        blogger_id: str,
        source_key: str,
        metadata: dict[str, Any] | None = None,
        source_label: str | None = None,
    ) -> dict[str, Any]:
        """Upsert a video and assign a deterministic V<n> label on first insert."""
        now = utcnow()
        meta = dict(metadata or {})
        try:
            with self._engine.begin() as conn:
                existing = conn.execute(
                    select(videos).where(
                        videos.c.workspace_id == workspace_id,
                        videos.c.source_key == source_key,
                    )
                ).mappings().one_or_none()
                if existing is not None:
                    row = conn.execute(
                        videos.update()
                        .where(videos.c.workspace_id == workspace_id, videos.c.id == existing["id"])
                        .values(metadata=meta)
                        .returning(*videos.c)
                    ).mappings().one()
                    return dict(row)

                label = source_label
                if not label:
                    existing_labels = conn.execute(
                        select(videos.c.source_label).where(
                            videos.c.workspace_id == workspace_id,
                            videos.c.blogger_id == blogger_id,
                        )
                    ).scalars().all()
                    label = _next_source_label(existing_labels)

                row = conn.execute(
                    pg_insert(videos)
                    .values(
                        id=str(uuid4()),
                        workspace_id=workspace_id,
                        blogger_id=blogger_id,
                        source_key=source_key,
                        source_label=label,
                        metadata=meta,
                        created_at=now,
                    )
                    .on_conflict_do_update(
                        index_elements=[videos.c.workspace_id, videos.c.source_key],
                        set_={"metadata": meta},
                    )
                    .returning(*videos.c)
                ).mappings().one()
            return dict(row)
        except IntegrityError as exc:
            raise RepositoryConflictError(str(exc)) from exc

    def list_videos(
        self,
        *,
        workspace_id: str,
        blogger_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        query = select(videos).where(videos.c.workspace_id == workspace_id)
        if blogger_id is not None:
            query = query.where(videos.c.blogger_id == blogger_id)
        query = query.order_by(videos.c.created_at.desc()).limit(limit).offset(offset)
        with self._engine.connect() as conn:
            rows = conn.execute(query).mappings().all()
        return [dict(r) for r in rows]

    def upsert_transcript(
        self,
        *,
        workspace_id: str,
        video_id: str,
        source: str,
        full_text: str,
        segments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        now = utcnow()
        segs = list(segments or [])
        stmt = (
            pg_insert(transcripts)
            .values(
                id=str(uuid4()),
                workspace_id=workspace_id,
                video_id=video_id,
                source=source,
                full_text=full_text,
                segments=segs,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=[transcripts.c.workspace_id, transcripts.c.video_id],
                set_={
                    "source": source,
                    "full_text": full_text,
                    "segments": segs,
                    "updated_at": now,
                },
            )
            .returning(*transcripts.c)
        )
        with self._engine.begin() as conn:
            row = conn.execute(stmt).mappings().one()
        return dict(row)

    def get_transcript(self, *, workspace_id: str, video_id: str) -> dict[str, Any] | None:
        query = select(transcripts).where(
            transcripts.c.workspace_id == workspace_id,
            transcripts.c.video_id == video_id,
        )
        with self._engine.connect() as conn:
            row = conn.execute(query).mappings().one_or_none()
        return row_dict(row)

    def upsert_ocr_frames(
        self,
        *,
        workspace_id: str,
        video_id: str,
        frames: list[dict[str, Any]],
    ) -> dict[str, Any]:
        now = utcnow()
        frame_list = list(frames)
        stmt = (
            pg_insert(ocr_frames)
            .values(
                id=str(uuid4()),
                workspace_id=workspace_id,
                video_id=video_id,
                frames=frame_list,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=[ocr_frames.c.workspace_id, ocr_frames.c.video_id],
                set_={"frames": frame_list, "updated_at": now},
            )
            .returning(*ocr_frames.c)
        )
        with self._engine.begin() as conn:
            row = conn.execute(stmt).mappings().one()
        return dict(row)

    def get_ocr_frames(self, *, workspace_id: str, video_id: str) -> dict[str, Any] | None:
        query = select(ocr_frames).where(
            ocr_frames.c.workspace_id == workspace_id,
            ocr_frames.c.video_id == video_id,
        )
        with self._engine.connect() as conn:
            row = conn.execute(query).mappings().one_or_none()
        return row_dict(row)

    def insert_point(
        self,
        *,
        workspace_id: str,
        video_id: str,
        category: str,
        content: str,
        quote: str = "",
        source_t: float | None = None,
        source_label: str = "",
        difficulty: str | None = "进阶",
        chapter: str | None = None,
        status: str = "active",
        merged_into: str | None = None,
        model: str = "",
        point_id: str | None = None,
        created_at: datetime | None = None,
        updated_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Insert a knowledge point and its initial provenance edge in one transaction."""
        ts_created = created_at or utcnow()
        ts_updated = updated_at or ts_created
        pid = point_id or str(uuid4())
        diff = difficulty if difficulty in _VALID_DIFFICULTIES else "进阶"
        with self._engine.begin() as conn:
            row = conn.execute(
                knowledge_points.insert()
                .values(
                    id=pid,
                    workspace_id=workspace_id,
                    video_id=video_id,
                    category=category,
                    content=content,
                    quote=quote,
                    source_t=source_t,
                    source_label=source_label,
                    difficulty=diff,
                    chapter=chapter,
                    status=status,
                    merged_into=merged_into,
                    model=model,
                    created_at=ts_created,
                    updated_at=ts_updated,
                )
                .returning(*knowledge_points.c)
            ).mappings().one()
            conn.execute(
                pg_insert(knowledge_point_sources)
                .values(
                    workspace_id=workspace_id,
                    point_id=pid,
                    video_id=video_id,
                    source_label=source_label,
                    source_t=source_t,
                    quote=quote,
                )
                .on_conflict_do_nothing(
                    index_elements=[
                        knowledge_point_sources.c.workspace_id,
                        knowledge_point_sources.c.point_id,
                        knowledge_point_sources.c.video_id,
                    ]
                )
            )
        return dict(row)

    def list_points(
        self,
        *,
        workspace_id: str,
        status: str | None = "active",
        chapter: str | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        query = select(knowledge_points).where(knowledge_points.c.workspace_id == workspace_id)
        if status is not None:
            query = query.where(knowledge_points.c.status == status)
        if chapter is not None:
            query = query.where(knowledge_points.c.chapter == chapter)
        query = (
            query.order_by(knowledge_points.c.category, knowledge_points.c.created_at, knowledge_points.c.id)
            .limit(limit)
            .offset(offset)
        )
        with self._engine.connect() as conn:
            rows = conn.execute(query).mappings().all()
        return [dict(r) for r in rows]

    def search_points(
        self,
        *,
        workspace_id: str,
        kw: str,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        if not (kw or "").strip():
            return []
        escaped = _escape_like(kw.strip())
        query = (
            select(knowledge_points)
            .where(
                knowledge_points.c.workspace_id == workspace_id,
                knowledge_points.c.status == "active",
                knowledge_points.c.content.like(f"%{escaped}%", escape="\\"),
            )
            .order_by(knowledge_points.c.category, knowledge_points.c.id)
            .limit(limit)
        )
        with self._engine.connect() as conn:
            rows = conn.execute(query).mappings().all()
        return [dict(r) for r in rows]

    def set_point_status(
        self,
        *,
        workspace_id: str,
        point_id: str,
        status: str,
    ) -> dict[str, Any]:
        if status == "merged":
            raise ValueError("merged 状态只允许归并流程写入（merge_point_group）")
        with self._engine.begin() as conn:
            row = conn.execute(
                knowledge_points.update()
                .where(
                    knowledge_points.c.workspace_id == workspace_id,
                    knowledge_points.c.id == point_id,
                )
                .values(status=status, updated_at=utcnow())
                .returning(*knowledge_points.c)
            ).mappings().one_or_none()
        if row is None:
            raise NotFoundError(f"条目不存在: id={point_id}")
        return dict(row)

    def add_points(
        self,
        *,
        workspace_id: str,
        video_id: str,
        source_label: str,
        points: Sequence[Any],
        full_text: str,
        segments: list[dict[str, Any]] | None = None,
        model: str = "",
    ) -> tuple[int, int]:
        """Triage points via domain provenance rules and persist atomically."""
        from vidnote.domain.provenance import triage_points

        triaged = triage_points(points, full_text, segments, aweme_id=video_id)
        if not triaged:
            return 0, 0
        now = utcnow()
        n_active = n_unverified = 0
        point_rows: list[dict[str, Any]] = []
        source_rows: list[dict[str, Any]] = []
        for p in triaged:
            pid = str(uuid4())
            if p.status == "active":
                n_active += 1
            else:
                n_unverified += 1
            point_rows.append(
                {
                    "id": pid,
                    "workspace_id": workspace_id,
                    "video_id": video_id,
                    "category": p.category,
                    "content": p.content,
                    "quote": p.quote,
                    "source_t": p.source_t,
                    "source_label": source_label,
                    "difficulty": p.difficulty,
                    "chapter": None,
                    "status": p.status,
                    "merged_into": None,
                    "model": model,
                    "created_at": now,
                    "updated_at": now,
                }
            )
            source_rows.append(
                {
                    "workspace_id": workspace_id,
                    "point_id": pid,
                    "video_id": video_id,
                    "source_label": source_label,
                    "source_t": p.source_t,
                    "quote": p.quote,
                }
            )
        with self._engine.begin() as conn:
            conn.execute(knowledge_points.insert(), point_rows)
            conn.execute(knowledge_point_sources.insert(), source_rows)
        return n_active, n_unverified

    def upsert_migrated_points(
        self,
        *,
        workspace_id: str,
        points: Sequence[dict[str, Any]],
        sources: Sequence[dict[str, Any]],
    ) -> tuple[int, int]:
        """Idempotently upsert migrated points and provenance edges in one transaction.

        Inserts/updates rows with ``merged_into=None`` first, then applies
        ``merged_into`` links so self-referencing FKs never depend on row order.
        """
        if not points:
            return 0, 0
        merged_links: list[tuple[str, str]] = []
        with self._engine.begin() as conn:
            for p in points:
                pid = str(p["id"])
                target = p.get("merged_into")
                if target:
                    merged_links.append((pid, str(target)))
                stmt = (
                    pg_insert(knowledge_points)
                    .values(
                        id=pid,
                        workspace_id=workspace_id,
                        video_id=str(p["video_id"]),
                        category=p["category"],
                        content=p["content"],
                        quote=p.get("quote") or "",
                        source_t=p.get("source_t"),
                        source_label=p.get("source_label") or "",
                        difficulty=p.get("difficulty") or "进阶",
                        chapter=p.get("chapter"),
                        status=p.get("status") or "active",
                        merged_into=None,
                        model=p.get("model") or "",
                        created_at=p["created_at"],
                        updated_at=p["updated_at"],
                    )
                    .on_conflict_do_update(
                        index_elements=[knowledge_points.c.id],
                        set_={
                            "category": p["category"],
                            "content": p["content"],
                            "quote": p.get("quote") or "",
                            "source_t": p.get("source_t"),
                            "source_label": p.get("source_label") or "",
                            "difficulty": p.get("difficulty") or "进阶",
                            "chapter": p.get("chapter"),
                            "status": p.get("status") or "active",
                            "merged_into": None,
                            "model": p.get("model") or "",
                            "updated_at": p["updated_at"],
                        },
                    )
                )
                conn.execute(stmt)

            for pid, target in merged_links:
                conn.execute(
                    knowledge_points.update()
                    .where(
                        knowledge_points.c.workspace_id == workspace_id,
                        knowledge_points.c.id == pid,
                    )
                    .values(merged_into=target)
                )

            if sources:
                src_stmt = (
                    pg_insert(knowledge_point_sources)
                    .values(list(sources))
                    .on_conflict_do_nothing(
                        index_elements=[
                            knowledge_point_sources.c.workspace_id,
                            knowledge_point_sources.c.point_id,
                            knowledge_point_sources.c.video_id,
                        ]
                    )
                )
                conn.execute(src_stmt)
        return len(points), len(sources)


class PostgresLearningRepository:
    """``vidnote.db.ports.LearningRepository`` implementation scoped to one ``workspace_id``."""

    def __init__(self, engine: Engine, workspace_id: str) -> None:
        self._engine = engine
        self._workspace_id = workspace_id

    def learn_source_rows(self, sec_uid: str) -> list[dict[str, Any]]:
        query = (
            select(
                videos.c.id.label("video_id"),
                videos.c.source_key.label("aweme_id"),
                videos.c.source_label,
                videos.c.metadata,
                transcripts.c.full_text,
            )
            .select_from(
                videos.join(
                    bloggers,
                    and_(
                        bloggers.c.workspace_id == videos.c.workspace_id,
                        bloggers.c.id == videos.c.blogger_id,
                    ),
                ).join(
                    transcripts,
                    and_(
                        transcripts.c.workspace_id == videos.c.workspace_id,
                        transcripts.c.video_id == videos.c.id,
                    ),
                )
            )
            .where(
                videos.c.workspace_id == self._workspace_id,
                bloggers.c.source_key == sec_uid,
                transcripts.c.full_text != "",
            )
        )
        with self._engine.connect() as conn:
            rows = conn.execute(query).mappings().all()

        out: list[dict[str, Any]] = []
        for r in rows:
            meta = r["metadata"] or {}
            summary_status = meta.get("summary_status")
            if summary_status is not None and summary_status != "structured":
                continue
            out.append(
                {
                    "video_id": r["video_id"],
                    "aweme_id": r["aweme_id"],
                    "source_label": r["source_label"],
                    "description": str(meta.get("description") or ""),
                    "hashtags": meta.get("hashtags") or [],
                    "digg_count": int(meta.get("digg_count") or 0),
                    "theme": str(meta.get("theme") or ""),
                    "full_text": r["full_text"],
                }
            )
        out.sort(key=lambda item: (-item["digg_count"], item["aweme_id"]))
        return out

    def set_chapter_for_videos(
        self,
        sec_uid: str,
        aweme_ids: list[str],
        chapter: str | None,
    ) -> int:
        if not aweme_ids:
            return 0
        video_ids = self._video_ids_for_keys(sec_uid, aweme_ids)
        if not video_ids:
            return 0
        stmt = (
            knowledge_points.update()
            .where(
                knowledge_points.c.workspace_id == self._workspace_id,
                knowledge_points.c.video_id.in_(video_ids),
            )
            .values(chapter=chapter, updated_at=utcnow())
        )
        with self._engine.begin() as conn:
            res = conn.execute(stmt)
        return int(res.rowcount or 0)

    def mark_unclassified(self, sec_uid: str, covered: list[str]) -> int:
        if not covered:
            return 0
        covered_ids = self._video_ids_for_keys(sec_uid, covered)
        blogger_video_ids = (
            select(videos.c.id)
            .select_from(
                videos.join(
                    bloggers,
                    and_(
                        bloggers.c.workspace_id == videos.c.workspace_id,
                        bloggers.c.id == videos.c.blogger_id,
                    ),
                )
            )
            .where(
                videos.c.workspace_id == self._workspace_id,
                bloggers.c.source_key == sec_uid,
            )
        )
        conditions = [
            knowledge_points.c.workspace_id == self._workspace_id,
            knowledge_points.c.status.in_(("active", "unverified")),
            knowledge_points.c.video_id.in_(blogger_video_ids),
        ]
        if covered_ids:
            conditions.append(knowledge_points.c.video_id.notin_(covered_ids))
        stmt = (
            knowledge_points.update()
            .where(*conditions)
            .values(chapter="未归类", updated_at=utcnow())
        )
        with self._engine.begin() as conn:
            res = conn.execute(stmt)
        return int(res.rowcount or 0)

    def commit(self) -> None:
        """Each repository call executes in its own atomic transaction."""
        return None

    def points_for(self, sec_uid: str, status: str | None = "active") -> list[dict[str, Any]]:
        source_counts = (
            select(
                knowledge_point_sources.c.point_id,
                func.count().label("source_count"),
            )
            .where(knowledge_point_sources.c.workspace_id == self._workspace_id)
            .group_by(knowledge_point_sources.c.point_id)
            .subquery()
        )
        query = (
            select(
                knowledge_points,
                videos.c.source_key.label("aweme_id"),
                source_counts.c.source_count,
            )
            .select_from(
                knowledge_points.join(
                    videos,
                    and_(
                        videos.c.workspace_id == knowledge_points.c.workspace_id,
                        videos.c.id == knowledge_points.c.video_id,
                    ),
                )
                .join(
                    bloggers,
                    and_(
                        bloggers.c.workspace_id == videos.c.workspace_id,
                        bloggers.c.id == videos.c.blogger_id,
                    ),
                )
                .outerjoin(
                    source_counts,
                    source_counts.c.point_id == knowledge_points.c.id,
                )
            )
            .where(
                knowledge_points.c.workspace_id == self._workspace_id,
                bloggers.c.source_key == sec_uid,
            )
        )
        if status is not None:
            query = query.where(knowledge_points.c.status == status)
        query = query.order_by(
            knowledge_points.c.category,
            videos.c.source_key,
            knowledge_points.c.id,
        )
        with self._engine.connect() as conn:
            rows = conn.execute(query).mappings().all()

        results: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            src_count = int(item.pop("source_count", 0) or 0)
            is_merged_product = src_count > 1 or "," in (item.get("source_label") or "")
            item["merged_at"] = item["updated_at"] if is_merged_product else None
            results.append(item)
        return results

    def merge_point_group(
        self,
        sec_uid: str,
        member_ids: Sequence[int | str],
        *,
        anchor_aweme_id: str,
        chapter: str | None,
        category: str,
        content: str,
        quote: str,
        difficulty: str | None,
        source_label: str,
        model: str,
    ) -> None:
        ids = [str(mid) for mid in member_ids]
        if not ids:
            return
        now = utcnow()
        new_id = str(uuid4())
        diff = difficulty if difficulty in _VALID_DIFFICULTIES else "进阶"
        with self._engine.begin() as conn:
            anchor_video_id = conn.execute(
                select(videos.c.id)
                .select_from(
                    videos.join(
                        bloggers,
                        and_(
                            bloggers.c.workspace_id == videos.c.workspace_id,
                            bloggers.c.id == videos.c.blogger_id,
                        ),
                    )
                )
                .where(
                    videos.c.workspace_id == self._workspace_id,
                    bloggers.c.source_key == sec_uid,
                    videos.c.source_key == anchor_aweme_id,
                )
            ).scalar_one_or_none()
            if anchor_video_id is None:
                raise NotFoundError(f"anchor 视频不存在: {anchor_aweme_id}")

            member_rows = conn.execute(
                select(
                    knowledge_points.c.id,
                    knowledge_points.c.video_id,
                    knowledge_points.c.source_label,
                    knowledge_points.c.source_t,
                    knowledge_points.c.quote,
                ).where(
                    knowledge_points.c.workspace_id == self._workspace_id,
                    knowledge_points.c.id.in_(ids),
                    knowledge_points.c.status == "active",
                )
            ).mappings().all()

            conn.execute(
                knowledge_points.insert().values(
                    id=new_id,
                    workspace_id=self._workspace_id,
                    video_id=anchor_video_id,
                    chapter=chapter,
                    category=category,
                    content=content,
                    quote=quote,
                    source_t=None,
                    source_label=source_label,
                    difficulty=diff,
                    model=model,
                    status="active",
                    merged_into=None,
                    created_at=now,
                    updated_at=now,
                )
            )

            seen_videos: set[str] = set()
            source_rows: list[dict[str, Any]] = []
            for m in member_rows:
                vid = str(m["video_id"])
                if vid in seen_videos:
                    continue
                seen_videos.add(vid)
                source_rows.append(
                    {
                        "workspace_id": self._workspace_id,
                        "point_id": new_id,
                        "video_id": vid,
                        "source_label": m["source_label"] or source_label,
                        "source_t": m["source_t"],
                        "quote": m["quote"] or "",
                    }
                )
            if not source_rows:
                source_rows.append(
                    {
                        "workspace_id": self._workspace_id,
                        "point_id": new_id,
                        "video_id": anchor_video_id,
                        "source_label": source_label,
                        "source_t": None,
                        "quote": quote,
                    }
                )
            conn.execute(knowledge_point_sources.insert(), source_rows)

            conn.execute(
                knowledge_points.update()
                .where(
                    knowledge_points.c.workspace_id == self._workspace_id,
                    knowledge_points.c.id.in_(ids),
                    knowledge_points.c.status == "active",
                )
                .values(status="merged", merged_into=new_id, updated_at=now)
            )

    def _video_ids_for_keys(self, sec_uid: str, aweme_ids: Sequence[str]) -> list[str]:
        if not aweme_ids:
            return []
        query = (
            select(videos.c.id)
            .select_from(
                videos.join(
                    bloggers,
                    and_(
                        bloggers.c.workspace_id == videos.c.workspace_id,
                        bloggers.c.id == videos.c.blogger_id,
                    ),
                )
            )
            .where(
                videos.c.workspace_id == self._workspace_id,
                bloggers.c.source_key == sec_uid,
                videos.c.source_key.in_(list(aweme_ids)),
            )
        )
        with self._engine.connect() as conn:
            return [str(v) for v in conn.execute(query).scalars().all()]
