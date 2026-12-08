"""Domain-level exceptions and small DB adapter helpers for PostgreSQL Core."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.exc import IntegrityError


class RepositoryError(RuntimeError):
    """Base error raised by PostgreSQL repository adapters."""


class RepositoryConflictError(RepositoryError):
    """Unique constraint or state conflict in the repository."""


class DuplicateEmailError(RepositoryConflictError):
    """Normalized email address already exists in ``users``."""


class ActiveJobExistsError(RepositoryConflictError):
    """Owner already has a queued, running, or retrying job."""


class NotFoundError(RepositoryError):
    """Target record does not exist within the scoped workspace/owner."""


def utcnow() -> datetime:
    """Return timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


def constraint_name(exc: IntegrityError) -> str:
    """Extract PostgreSQL constraint name from SQLAlchemy/psycopg IntegrityError."""
    orig = getattr(exc, "orig", None)
    diag = getattr(orig, "diag", None)
    name = getattr(diag, "constraint_name", None)
    if name:
        return str(name)
    text = f"{orig or ''} {exc}"
    for candidate in (
        "uq_users_email_lower",
        "uq_jobs_one_active_per_owner",
        "uq_jobs_workspace_idempotency",
        "uq_bloggers_workspace_source",
        "uq_videos_workspace_source",
        "uq_videos_blogger_label",
        "uq_usage_request",
    ):
        if candidate in text:
            return candidate
    return ""


def row_dict(row) -> dict | None:
    """Convert a SQLAlchemy RowMapping to plain dict or None."""
    return dict(row) if row is not None else None
