"""PostgreSQL Core repositories for ``usage_ledger`` and ``media_objects``."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Engine

from vidnote.adapters.db.core import media_objects, usage_ledger
from vidnote.adapters.db.errors import row_dict, utcnow


class UsageRepository:
    """Append-only, idempotent PostgreSQL Core repository for ``usage_ledger``."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def record(
        self,
        *,
        workspace_id: str,
        job_id: str,
        usage_kind: str,
        provider: str,
        model: str,
        request_key: str,
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        amount_microunits: int | None = None,
        state: str = "settled",
        billed_quantity: int | None = None,
        billed_unit: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Idempotently append a usage ledger row keyed by ``(workspace_id, request_key)``."""
        now = utcnow()
        stmt = (
            pg_insert(usage_ledger)
            .values(
                id=str(uuid4()),
                workspace_id=workspace_id,
                job_id=job_id,
                usage_kind=usage_kind,
                provider=provider,
                model=model,
                input_tokens=input_tokens,
                cached_tokens=cached_tokens,
                output_tokens=output_tokens,
                amount_microunits=amount_microunits,
                state=state,
                billed_quantity=billed_quantity,
                billed_unit=billed_unit,
                request_key=request_key,
                created_at=now,
            )
            .on_conflict_do_nothing(
                index_elements=[usage_ledger.c.workspace_id, usage_ledger.c.request_key]
            )
            .returning(*usage_ledger.c)
        )
        with self._engine.begin() as conn:
            row = conn.execute(stmt).mappings().one_or_none()
            if row is not None:
                return dict(row), True
            existing = conn.execute(
                select(usage_ledger).where(
                    usage_ledger.c.workspace_id == workspace_id,
                    usage_ledger.c.request_key == request_key,
                )
            ).mappings().one()
            return dict(existing), False

    def list_for_workspace(
        self,
        *,
        workspace_id: str,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        query = (
            select(usage_ledger)
            .where(usage_ledger.c.workspace_id == workspace_id)
            .order_by(usage_ledger.c.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        with self._engine.connect() as conn:
            rows = conn.execute(query).mappings().all()
        return [dict(r) for r in rows]

    def summary_for_workspace(self, *, workspace_id: str) -> list[dict[str, Any]]:
        query = (
            select(
                usage_ledger.c.usage_kind,
                usage_ledger.c.provider,
                usage_ledger.c.model,
                func.count().label("calls"),
                func.coalesce(func.sum(usage_ledger.c.input_tokens), 0).label("input_tokens"),
                func.coalesce(func.sum(usage_ledger.c.cached_tokens), 0).label("cached_tokens"),
                func.coalesce(func.sum(usage_ledger.c.output_tokens), 0).label("output_tokens"),
                func.sum(usage_ledger.c.amount_microunits).label("amount_microunits"),
            )
            .where(usage_ledger.c.workspace_id == workspace_id)
            .group_by(usage_ledger.c.usage_kind, usage_ledger.c.provider, usage_ledger.c.model)
            .order_by(usage_ledger.c.usage_kind, usage_ledger.c.provider, usage_ledger.c.model)
        )
        with self._engine.connect() as conn:
            rows = conn.execute(query).mappings().all()
        return [dict(r) for r in rows]


class MediaObjectRepository:
    """PostgreSQL Core repository for private ``media_objects`` metadata and TTL cleanup."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def register(
        self,
        *,
        workspace_id: str,
        job_id: str,
        object_key: str,
        media_type: str,
        size_bytes: int,
        expires_at: datetime,
    ) -> dict[str, Any]:
        now = utcnow()
        with self._engine.begin() as conn:
            row = conn.execute(
                media_objects.insert()
                .values(
                    id=str(uuid4()),
                    workspace_id=workspace_id,
                    job_id=job_id,
                    object_key=object_key,
                    media_type=media_type,
                    size_bytes=size_bytes,
                    expires_at=expires_at,
                    deleted_at=None,
                    created_at=now,
                )
                .returning(*media_objects.c)
            ).mappings().one()
        return dict(row)

    def get_owned(
        self,
        *,
        workspace_id: str,
        object_id: str,
        include_deleted: bool = False,
    ) -> dict[str, Any] | None:
        query = select(media_objects).where(
            media_objects.c.workspace_id == workspace_id,
            media_objects.c.id == object_id,
        )
        if not include_deleted:
            query = query.where(media_objects.c.deleted_at.is_(None))
        with self._engine.connect() as conn:
            row = conn.execute(query).mappings().one_or_none()
        return row_dict(row)

    def list_for_workspace(
        self,
        *,
        workspace_id: str,
        include_deleted: bool = False,
    ) -> list[dict[str, Any]]:
        query = select(media_objects).where(media_objects.c.workspace_id == workspace_id)
        if not include_deleted:
            query = query.where(media_objects.c.deleted_at.is_(None))
        query = query.order_by(media_objects.c.created_at.desc())
        with self._engine.connect() as conn:
            rows = conn.execute(query).mappings().all()
        return [dict(r) for r in rows]

    def list_expired(
        self,
        *,
        now: datetime | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        ts = now or utcnow()
        query = (
            select(media_objects)
            .where(
                media_objects.c.deleted_at.is_(None),
                media_objects.c.expires_at <= ts,
            )
            .order_by(media_objects.c.expires_at.asc())
            .limit(limit)
        )
        with self._engine.connect() as conn:
            rows = conn.execute(query).mappings().all()
        return [dict(r) for r in rows]

    def mark_deleted(
        self,
        *,
        object_id: str,
        deleted_at: datetime | None = None,
    ) -> bool:
        ts = deleted_at or utcnow()
        with self._engine.begin() as conn:
            res = conn.execute(
                media_objects.update()
                .where(media_objects.c.id == object_id, media_objects.c.deleted_at.is_(None))
                .values(deleted_at=ts)
            )
        return int(res.rowcount or 0) > 0

    def mark_deleted_for_workspace(
        self,
        *,
        workspace_id: str,
        deleted_at: datetime | None = None,
    ) -> int:
        ts = deleted_at or utcnow()
        with self._engine.begin() as conn:
            res = conn.execute(
                media_objects.update()
                .where(
                    media_objects.c.workspace_id == workspace_id,
                    media_objects.c.deleted_at.is_(None),
                )
                .values(deleted_at=ts)
            )
        return int(res.rowcount or 0)
