"""SQLAlchemy Core foundation for the hosted/self-hosted workspace model.

This module is intentionally separate from the legacy ``sqlite3`` Repo. New
workspace-scoped persistence should enter through these Core tables/repositories;
existing local workflows remain on their current adapter during migration.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    JSON,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    Uuid,
    create_engine,
)
from sqlalchemy.engine import Engine, URL
from sqlalchemy.sql import select

metadata = MetaData()

users = Table(
    "users",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("email", String(320), nullable=False, unique=True),
    Column("password_hash", String(255), nullable=False),
    Column("status", String(32), nullable=False, default="active"),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("deleted_at", DateTime(timezone=True)),
)

workspaces = Table(
    "workspaces",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("owner_user_id", Uuid(as_uuid=False), ForeignKey("users.id"), nullable=False),
    Column("name", String(160), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

bloggers = Table(
    "bloggers",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("workspace_id", Uuid(as_uuid=False), ForeignKey("workspaces.id"), nullable=False),
    Column("source_key", String(512), nullable=False),
    Column("display_name", String(512), nullable=False),
    Column("source_metadata", JSON, nullable=False, default=dict),
    Column("created_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("workspace_id", "source_key", name="uq_bloggers_workspace_source"),
)


def create_schema(engine: Engine) -> None:
    """Create the initial Core schema for fresh development databases only."""
    metadata.create_all(engine)


def make_postgres_engine(url: str | URL, **options: Any) -> Engine:
    """Build the synchronous PostgreSQL adapter engine."""
    engine = create_engine(url, **options)
    if engine.dialect.name != "postgresql":
        engine.dispose()
        raise ValueError("托管 Core adapter 仅支持 PostgreSQL")
    return engine


class WorkspaceRepository:
    """Small Core repository slice; callers must supply the authenticated owner."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def create(self, *, owner_user_id: str, name: str) -> dict[str, Any]:
        workspace_id = str(uuid4())
        now = datetime.now(timezone.utc)
        with self._engine.begin() as conn:
            conn.execute(
                workspaces.insert().values(
                    id=workspace_id,
                    owner_user_id=owner_user_id,
                    name=name,
                    created_at=now,
                )
            )
        return {
            "id": workspace_id,
            "owner_user_id": owner_user_id,
            "name": name,
            "created_at": now,
        }

    def get_owned(self, *, workspace_id: str, owner_user_id: str) -> dict[str, Any] | None:
        query = select(workspaces).where(
            workspaces.c.id == workspace_id,
            workspaces.c.owner_user_id == owner_user_id,
        )
        with self._engine.connect() as conn:
            row = conn.execute(query).mappings().one_or_none()
        return dict(row) if row is not None else None
