"""Hosted PostgreSQL SQLAlchemy Core repositories."""

from dva.adapters.db.accounts import SessionRepository, UserRepository, normalize_email
from dva.adapters.db.assets import MediaObjectRepository, UsageRepository
from dva.adapters.db.core import (
    WorkspaceRepository,
    create_schema,
    make_postgres_engine,
    metadata,
)
from dva.adapters.db.errors import (
    ActiveJobExistsError,
    DuplicateEmailError,
    NotFoundError,
    RepositoryConflictError,
    RepositoryError,
)
from dva.adapters.db.jobs import JobRepository
from dva.adapters.db.knowledge import BloggerVideoRepository, PostgresLearningRepository
from dva.adapters.db.migrate_sqlite import (
    MigrationReport,
    backup_sqlite,
    migrate_sqlite_to_postgres,
    migrated_point_uuid,
    open_readonly_repo,
)

__all__ = [
    "ActiveJobExistsError",
    "BloggerVideoRepository",
    "DuplicateEmailError",
    "JobRepository",
    "MediaObjectRepository",
    "MigrationReport",
    "NotFoundError",
    "PostgresLearningRepository",
    "RepositoryConflictError",
    "RepositoryError",
    "SessionRepository",
    "UsageRepository",
    "UserRepository",
    "WorkspaceRepository",
    "backup_sqlite",
    "create_schema",
    "make_postgres_engine",
    "metadata",
    "migrate_sqlite_to_postgres",
    "migrated_point_uuid",
    "normalize_email",
    "open_readonly_repo",
]
