"""Synchronous SQLAlchemy Core PostgreSQL schema and repository primitives.

The legacy local workflow remains on ``vidnote.db.repo`` (sqlite3). This module is
the hosted PostgreSQL adapter and is deliberately not imported by domain code.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Float,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    PrimaryKeyConstraint,
    String,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    create_engine,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Engine, URL
from sqlalchemy.sql import select

metadata = MetaData()

users = Table(
    "users",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("email", String(320), nullable=False),
    Column("password_hash", String(255), nullable=False),
    Column("status", String(32), nullable=False, server_default="active"),
    Column("email_verified_at", DateTime(timezone=True)),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("deleted_at", DateTime(timezone=True)),
    CheckConstraint("status IN ('active', 'disabled', 'pending_deletion')", name="ck_users_status"),
)
Index("uq_users_email_lower", func.lower(users.c.email), unique=True)

sessions = Table(
    "sessions",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("user_id", Uuid(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("token_hash", LargeBinary(32), nullable=False, unique=True),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("revoked_at", DateTime(timezone=True)),
    Column("created_at", DateTime(timezone=True), nullable=False),
)
Index("idx_sessions_user", sessions.c.user_id)
Index("idx_sessions_expiry", sessions.c.expires_at)

invite_codes = Table(
    "invite_codes",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("code_hash", LargeBinary(32), nullable=False, unique=True),
    Column("note", String(200), nullable=False, server_default=""),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True)),
    Column("max_uses", Integer, nullable=False, server_default="1"),
    Column("uses", Integer, nullable=False, server_default="0"),
    Column("used_at", DateTime(timezone=True)),
    Column("used_by_user_id", Uuid(as_uuid=False), ForeignKey("users.id", ondelete="SET NULL")),
    CheckConstraint("length(note) <= 200", name="ck_invite_note_length"),
    CheckConstraint("max_uses >= 1", name="ck_invite_max_uses"),
    CheckConstraint("uses >= 0 AND uses <= max_uses", name="ck_invite_uses"),
)
Index("idx_invite_codes_used", invite_codes.c.used_at)

auth_tokens = Table(
    "auth_tokens",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("user_id", Uuid(as_uuid=False), ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("purpose", String(32), nullable=False),
    Column("token_hash", LargeBinary(32), nullable=False, unique=True),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("used_at", DateTime(timezone=True)),
    Column("created_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("purpose IN ('verify_email', 'reset_password')", name="ck_auth_tokens_purpose"),
)
Index("idx_auth_tokens_user", auth_tokens.c.user_id)
Index("idx_auth_tokens_expiry", auth_tokens.c.expires_at)

auth_throttle = Table(
    "auth_throttle",
    metadata,
    Column("bucket", String(200), primary_key=True),
    Column("window_start", DateTime(timezone=True), nullable=False),
    Column("attempts", Integer, nullable=False, server_default="0"),
    CheckConstraint("attempts >= 0", name="ck_auth_throttle_attempts"),
)
Index("idx_auth_throttle_window", auth_throttle.c.window_start)

service_flags = Table(
    "service_flags",
    metadata,
    Column("key", String(64), primary_key=True),
    Column("value", Boolean, nullable=False, server_default="false"),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("updated_by", String(200), nullable=False, server_default=""),
    CheckConstraint("length(key) <= 64", name="ck_service_flags_key_length"),
)

workspaces = Table(
    "workspaces",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("owner_user_id", Uuid(as_uuid=False), ForeignKey("users.id"), nullable=False),
    Column("name", String(160), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("id", "owner_user_id", name="uq_workspaces_id_owner"),
)
Index("idx_workspaces_owner", workspaces.c.owner_user_id)

bloggers = Table(
    "bloggers",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("workspace_id", Uuid(as_uuid=False), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
    Column("source_key", String(512), nullable=False),
    Column("display_name", String(512), nullable=False),
    Column("metadata", JSONB, nullable=False, server_default="{}"),
    Column("created_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("workspace_id", "source_key", name="uq_bloggers_workspace_source"),
    UniqueConstraint("workspace_id", "id", name="uq_bloggers_workspace_id"),
)
Index("idx_bloggers_workspace", bloggers.c.workspace_id)

analysis_jobs = Table(
    "analysis_jobs",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("workspace_id", Uuid(as_uuid=False), nullable=False),
    Column("created_by", Uuid(as_uuid=False), nullable=False),
    Column("source_type", String(32), nullable=False),
    Column("status", String(24), nullable=False, server_default="queued"),
    Column("stage", String(40), nullable=False, server_default="queued"),
    Column("progress", JSONB, nullable=False, server_default="{}"),
    Column("idempotency_key", String(160), nullable=False),
    Column("quota_reserved", BigInteger, nullable=False, server_default="0"),
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("lease_until", DateTime(timezone=True)),
    Column("heartbeat_at", DateTime(timezone=True)),
    Column("error_code", String(80)),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    ForeignKeyConstraint(
        ["workspace_id", "created_by"],
        ["workspaces.id", "workspaces.owner_user_id"],
        name="fk_jobs_workspace_owner",
        ondelete="CASCADE",
    ),
    UniqueConstraint("workspace_id", "idempotency_key", name="uq_jobs_workspace_idempotency"),
    UniqueConstraint("workspace_id", "id", name="uq_jobs_workspace_id"),
    CheckConstraint(
        "status IN ('queued', 'running', 'retrying', 'succeeded', 'failed', 'cancelled')",
        name="ck_jobs_status",
    ),
    CheckConstraint("attempts >= 0 AND quota_reserved >= 0", name="ck_jobs_nonnegative"),
)
Index("idx_jobs_claim", analysis_jobs.c.status, analysis_jobs.c.lease_until, analysis_jobs.c.created_at)
Index("idx_jobs_workspace", analysis_jobs.c.workspace_id, analysis_jobs.c.created_at.desc())
# Concurrency is enforced by the per-owner admission transaction (row lock on the
# owner), not by a unique index, so the slot limit stays configurable.
Index(
    "idx_jobs_active_owner",
    analysis_jobs.c.created_by,
    postgresql_where=analysis_jobs.c.status.in_(("queued", "running", "retrying")),
)
Index(
    "idx_jobs_deleting",
    analysis_jobs.c.updated_at,
    postgresql_where=analysis_jobs.c.stage == "deleting",
)

# Immutable admission log. ``analysis_jobs`` rows are deleted when the user
# removes a task, but daily/monthly job caps must not be refunded by deletion,
# so the count is taken from this append-only table instead. It is removed only
# with its workspace (account deletion).
job_admissions = Table(
    "job_admissions",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column(
        "workspace_id",
        Uuid(as_uuid=False),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column(
        "owner_id",
        Uuid(as_uuid=False),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("job_id", Uuid(as_uuid=False), ForeignKey("analysis_jobs.id", ondelete="SET NULL")),
    Column("created_at", DateTime(timezone=True), nullable=False),
)
Index("idx_job_admissions_owner_time", job_admissions.c.owner_id, job_admissions.c.created_at)
Index(
    "idx_job_admissions_workspace_time",
    job_admissions.c.workspace_id,
    job_admissions.c.created_at,
)

videos = Table(
    "videos",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("workspace_id", Uuid(as_uuid=False), nullable=False),
    Column("blogger_id", Uuid(as_uuid=False), nullable=False),
    Column("source_key", String(512), nullable=False),
    Column("source_label", String(32), nullable=False),
    Column("metadata", JSONB, nullable=False, server_default="{}"),
    Column("created_at", DateTime(timezone=True), nullable=False),
    ForeignKeyConstraint(
        ["workspace_id", "blogger_id"],
        ["bloggers.workspace_id", "bloggers.id"],
        name="fk_videos_workspace_blogger",
        ondelete="CASCADE",
    ),
    UniqueConstraint("workspace_id", "source_key", name="uq_videos_workspace_source"),
    UniqueConstraint("workspace_id", "blogger_id", "source_label", name="uq_videos_blogger_label"),
    UniqueConstraint("workspace_id", "id", name="uq_videos_workspace_id"),
)
Index("idx_videos_workspace_blogger", videos.c.workspace_id, videos.c.blogger_id)

transcripts = Table(
    "transcripts",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("workspace_id", Uuid(as_uuid=False), nullable=False),
    Column("video_id", Uuid(as_uuid=False), nullable=False),
    Column("source", String(24), nullable=False),
    Column("full_text", Text, nullable=False, server_default=""),
    Column("segments", JSONB, nullable=False, server_default="[]"),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    ForeignKeyConstraint(
        ["workspace_id", "video_id"],
        ["videos.workspace_id", "videos.id"],
        name="fk_transcripts_workspace_video",
        ondelete="CASCADE",
    ),
    UniqueConstraint("workspace_id", "video_id", name="uq_transcripts_workspace_video"),
    UniqueConstraint("workspace_id", "id", name="uq_transcripts_workspace_id"),
)
Index("idx_transcripts_workspace_video", transcripts.c.workspace_id, transcripts.c.video_id)

ocr_frames = Table(
    "ocr_frames",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("workspace_id", Uuid(as_uuid=False), nullable=False),
    Column("video_id", Uuid(as_uuid=False), nullable=False),
    Column("frames", JSONB, nullable=False, server_default="[]"),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    ForeignKeyConstraint(
        ["workspace_id", "video_id"],
        ["videos.workspace_id", "videos.id"],
        name="fk_ocr_workspace_video",
        ondelete="CASCADE",
    ),
    UniqueConstraint("workspace_id", "video_id", name="uq_ocr_workspace_video"),
)

knowledge_points = Table(
    "knowledge_points",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("workspace_id", Uuid(as_uuid=False), nullable=False),
    Column("video_id", Uuid(as_uuid=False), nullable=False),
    Column("category", String(24), nullable=False),
    Column("content", Text, nullable=False),
    Column("quote", Text, nullable=False, server_default=""),
    Column("source_t", Float),
    Column("source_label", String(64), nullable=False),
    Column("difficulty", String(80)),
    Column("chapter", String(240)),
    Column("status", String(24), nullable=False, server_default="active"),
    Column("merged_into", Uuid(as_uuid=False)),
    Column("model", String(160)),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    ForeignKeyConstraint(
        ["workspace_id", "video_id"],
        ["videos.workspace_id", "videos.id"],
        name="fk_points_workspace_video",
        ondelete="CASCADE",
    ),
    ForeignKeyConstraint(
        ["workspace_id", "merged_into"],
        ["knowledge_points.workspace_id", "knowledge_points.id"],
        name="fk_points_workspace_merged_into",
    ),
    UniqueConstraint("workspace_id", "id", name="uq_points_workspace_id"),
    CheckConstraint("status IN ('active', 'unverified', 'merged', 'dropped')", name="ck_points_status"),
    CheckConstraint("category IN ('A', 'B', 'C')", name="ck_points_category"),
)
Index("idx_points_workspace", knowledge_points.c.workspace_id, knowledge_points.c.status, knowledge_points.c.chapter)
Index(
    "idx_points_merged_into",
    knowledge_points.c.workspace_id,
    knowledge_points.c.merged_into,
    postgresql_where=knowledge_points.c.merged_into.is_not(None),
)

knowledge_point_sources = Table(
    "knowledge_point_sources",
    metadata,
    Column("workspace_id", Uuid(as_uuid=False), nullable=False),
    Column("point_id", Uuid(as_uuid=False), nullable=False),
    Column("video_id", Uuid(as_uuid=False), nullable=False),
    Column("source_label", String(32), nullable=False),
    Column("source_t", Float),
    Column("quote", Text, nullable=False, server_default=""),
    ForeignKeyConstraint(
        ["workspace_id", "point_id"],
        ["knowledge_points.workspace_id", "knowledge_points.id"],
        name="fk_point_sources_workspace_point",
        ondelete="CASCADE",
    ),
    ForeignKeyConstraint(
        ["workspace_id", "video_id"],
        ["videos.workspace_id", "videos.id"],
        name="fk_point_sources_workspace_video",
        ondelete="CASCADE",
    ),
    PrimaryKeyConstraint("workspace_id", "point_id", "video_id", name="pk_point_sources"),
)
Index("idx_point_sources_video", knowledge_point_sources.c.workspace_id, knowledge_point_sources.c.video_id)

usage_ledger = Table(
    "usage_ledger",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("workspace_id", Uuid(as_uuid=False), nullable=False),
    # Job rows are user-deletable; the ledger is not. A deleted job clears this
    # link (SET NULL) while the billed quantity and cost stay on record.
    Column("job_id", Uuid(as_uuid=False)),
    Column("usage_kind", String(24), nullable=False),
    Column("provider", String(120), nullable=False),
    Column("model", String(160), nullable=False),
    Column("input_tokens", BigInteger, nullable=False, server_default="0"),
    Column("cached_tokens", BigInteger, nullable=False, server_default="0"),
    Column("output_tokens", BigInteger, nullable=False, server_default="0"),
    Column("amount_microunits", BigInteger),
    Column("state", String(24), nullable=False),
    Column("billed_quantity", BigInteger),
    Column("billed_unit", String(24)),
    Column("request_key", String(200), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    ForeignKeyConstraint(
        ["workspace_id"],
        ["workspaces.id"],
        name="fk_usage_workspace",
        ondelete="CASCADE",
    ),
    ForeignKeyConstraint(
        ["workspace_id", "job_id"],
        ["analysis_jobs.workspace_id", "analysis_jobs.id"],
        name="fk_usage_workspace_job",
        ondelete="SET NULL (job_id)",
    ),
    UniqueConstraint("workspace_id", "request_key", name="uq_usage_request"),
    CheckConstraint("input_tokens >= 0 AND cached_tokens >= 0 AND output_tokens >= 0", name="ck_usage_tokens_nonnegative"),
)
Index("idx_usage_workspace_time", usage_ledger.c.workspace_id, usage_ledger.c.created_at.desc())

media_objects = Table(
    "media_objects",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("workspace_id", Uuid(as_uuid=False), nullable=False),
    Column("job_id", Uuid(as_uuid=False), nullable=False),
    Column("object_key", String(512), nullable=False, unique=True),
    Column("media_type", String(80), nullable=False),
    Column("size_bytes", BigInteger, nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("deleted_at", DateTime(timezone=True)),
    Column("created_at", DateTime(timezone=True), nullable=False),
    ForeignKeyConstraint(
        ["workspace_id", "job_id"],
        ["analysis_jobs.workspace_id", "analysis_jobs.id"],
        name="fk_media_workspace_job",
        ondelete="CASCADE",
    ),
    CheckConstraint("size_bytes >= 0", name="ck_media_size_nonnegative"),
)
Index(
    "idx_media_expiry",
    media_objects.c.expires_at,
    postgresql_where=media_objects.c.deleted_at.is_(None),
)


def create_schema(engine: Engine) -> None:
    """Apply the versioned migrations up to head (development and test helper).

    The schema is owned by Alembic revisions under migrations/versions; callers must
    never evolve a database with metadata.create_all. This helper stays as the single
    bootstrap entry point so tests exercise the same path as production.
    """
    from vidnote.adapters.db.migration import upgrade_database

    upgrade_database(engine)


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

    def list_for_owner(self, *, owner_user_id: str) -> list[dict[str, Any]]:
        query = (
            select(workspaces)
            .where(workspaces.c.owner_user_id == owner_user_id)
            .order_by(workspaces.c.created_at.asc())
        )
        with self._engine.connect() as conn:
            rows = conn.execute(query).mappings().all()
        return [dict(r) for r in rows]
