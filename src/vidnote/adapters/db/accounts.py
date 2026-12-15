"""PostgreSQL Core repositories for user accounts and server sessions."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from vidnote.adapters.db.core import sessions, users
from vidnote.adapters.db.errors import (
    DuplicateEmailError,
    NotFoundError,
    RepositoryConflictError,
    constraint_name,
    row_dict,
    utcnow,
)


def normalize_email(email: str) -> str:
    return email.strip().lower()


class UserRepository:
    """PostgreSQL Core repository for ``users``."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def create(
        self,
        *,
        email: str,
        password_hash: str,
        status: str = "active",
        email_verified_at: datetime | None = None,
    ) -> dict[str, Any]:
        normalized = normalize_email(email)
        user_id = str(uuid4())
        now = utcnow()
        try:
            with self._engine.begin() as conn:
                row = conn.execute(
                    users.insert()
                    .values(
                        id=user_id,
                        email=normalized,
                        password_hash=password_hash,
                        status=status,
                        email_verified_at=email_verified_at,
                        created_at=now,
                        deleted_at=None,
                    )
                    .returning(*users.c)
                ).mappings().one()
        except IntegrityError as exc:
            if constraint_name(exc) == "uq_users_email_lower":
                raise DuplicateEmailError(f"邮箱已注册: {normalized}") from exc
            raise RepositoryConflictError(str(exc)) from exc
        return dict(row)

    def get_by_id(self, user_id: str) -> dict[str, Any] | None:
        query = select(users).where(users.c.id == user_id)
        with self._engine.connect() as conn:
            row = conn.execute(query).mappings().one_or_none()
        return row_dict(row)

    def get_by_email(self, email: str) -> dict[str, Any] | None:
        normalized = normalize_email(email)
        query = select(users).where(func.lower(users.c.email) == normalized)
        with self._engine.connect() as conn:
            row = conn.execute(query).mappings().one_or_none()
        return row_dict(row)

    def mark_verified(self, user_id: str, verified_at: datetime | None = None) -> dict[str, Any]:
        ts = verified_at or utcnow()
        with self._engine.begin() as conn:
            row = conn.execute(
                users.update()
                .where(users.c.id == user_id)
                .values(email_verified_at=ts)
                .returning(*users.c)
            ).mappings().one_or_none()
        if row is None:
            raise NotFoundError(f"用户不存在: {user_id}")
        return dict(row)

    def delete(self, user_id: str) -> bool:
        """Hard delete an account created in the same breath (compensation only)."""
        with self._engine.begin() as conn:
            res = conn.execute(users.delete().where(users.c.id == user_id))
        return (res.rowcount or 0) > 0

    def set_password_hash(self, user_id: str, password_hash: str) -> dict[str, Any]:
        with self._engine.begin() as conn:
            row = conn.execute(
                users.update()
                .where(users.c.id == user_id)
                .values(password_hash=password_hash)
                .returning(*users.c)
            ).mappings().one_or_none()
        if row is None:
            raise NotFoundError(f"用户不存在: {user_id}")
        return dict(row)

    def update_status(
        self,
        user_id: str,
        status: str,
        *,
        deleted_at: datetime | None = None,
    ) -> dict[str, Any]:
        values: dict[str, Any] = {"status": status}
        if deleted_at is not None or status == "pending_deletion":
            values["deleted_at"] = deleted_at or utcnow()
        with self._engine.begin() as conn:
            row = conn.execute(
                users.update()
                .where(users.c.id == user_id)
                .values(**values)
                .returning(*users.c)
            ).mappings().one_or_none()
        if row is None:
            raise NotFoundError(f"用户不存在: {user_id}")
        return dict(row)


class SessionRepository:
    """PostgreSQL Core repository for ``sessions`` (hashed tokens only)."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def create(
        self,
        *,
        user_id: str,
        token_hash: bytes,
        expires_at: datetime,
    ) -> dict[str, Any]:
        session_id = str(uuid4())
        now = utcnow()
        with self._engine.begin() as conn:
            row = conn.execute(
                sessions.insert()
                .values(
                    id=session_id,
                    user_id=user_id,
                    token_hash=token_hash,
                    expires_at=expires_at,
                    revoked_at=None,
                    created_at=now,
                )
                .returning(*sessions.c)
            ).mappings().one()
        return dict(row)

    def get_active(
        self,
        *,
        token_hash: bytes,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        ts = now or utcnow()
        query = select(sessions).where(
            sessions.c.token_hash == token_hash,
            sessions.c.revoked_at.is_(None),
            sessions.c.expires_at > ts,
        )
        with self._engine.connect() as conn:
            row = conn.execute(query).mappings().one_or_none()
        return row_dict(row)

    def revoke(self, session_id: str, *, revoked_at: datetime | None = None) -> bool:
        ts = revoked_at or utcnow()
        with self._engine.begin() as conn:
            res = conn.execute(
                sessions.update()
                .where(sessions.c.id == session_id, sessions.c.revoked_at.is_(None))
                .values(revoked_at=ts)
            )
        return res.rowcount > 0

    def revoke_all_for_user(self, user_id: str, *, revoked_at: datetime | None = None) -> int:
        ts = revoked_at or utcnow()
        with self._engine.begin() as conn:
            res = conn.execute(
                sessions.update()
                .where(sessions.c.user_id == user_id, sessions.c.revoked_at.is_(None))
                .values(revoked_at=ts)
            )
        return int(res.rowcount or 0)

    def rotate(
        self,
        *,
        old_session_id: str | None,
        user_id: str,
        new_token_hash: bytes,
        expires_at: datetime,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Atomically revoke old session (if any) and issue a new session."""
        ts = now or utcnow()
        new_id = str(uuid4())
        with self._engine.begin() as conn:
            if old_session_id:
                conn.execute(
                    sessions.update()
                    .where(
                        sessions.c.id == old_session_id,
                        sessions.c.user_id == user_id,
                        sessions.c.revoked_at.is_(None),
                    )
                    .values(revoked_at=ts)
                )
            row = conn.execute(
                sessions.insert()
                .values(
                    id=new_id,
                    user_id=user_id,
                    token_hash=new_token_hash,
                    expires_at=expires_at,
                    revoked_at=None,
                    created_at=ts,
                )
                .returning(*sessions.c)
            ).mappings().one()
        return dict(row)
