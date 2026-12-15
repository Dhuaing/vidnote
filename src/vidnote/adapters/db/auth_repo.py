"""PostgreSQL repositories for invitations, one-time auth tokens and throttling."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import case, delete, func, literal, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Engine

from vidnote.adapters.db.core import auth_throttle, auth_tokens, invite_codes
from vidnote.adapters.db.errors import row_dict, utcnow


class InviteCodeRepository:
    """Invite codes are stored hashed; the raw code is shown exactly once."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def create(
        self,
        *,
        code_hash: bytes,
        note: str = "",
        expires_at: datetime | None = None,
        max_uses: int = 1,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        if max_uses < 1:
            raise ValueError("max_uses must be positive")
        with self._engine.begin() as conn:
            row = conn.execute(
                invite_codes.insert()
                .values(
                    id=str(uuid4()),
                    code_hash=code_hash,
                    note=note[:200],
                    created_at=now or utcnow(),
                    expires_at=expires_at,
                    max_uses=max_uses,
                    uses=0,
                    used_at=None,
                    used_by_user_id=None,
                )
                .returning(*invite_codes.c)
            ).mappings().one()
        return dict(row)

    def consume(
        self, *, code_hash: bytes, user_id: str, now: datetime | None = None
    ) -> dict[str, Any] | None:
        """Atomically redeem one use; multi-use codes stay valid until exhausted."""
        ts = now or utcnow()
        with self._engine.begin() as conn:
            row = conn.execute(
                invite_codes.update()
                .where(
                    invite_codes.c.code_hash == code_hash,
                    invite_codes.c.uses < invite_codes.c.max_uses,
                    (invite_codes.c.expires_at.is_(None)) | (invite_codes.c.expires_at > ts),
                )
                .values(
                    uses=invite_codes.c.uses + 1,
                    used_at=func.coalesce(invite_codes.c.used_at, ts),
                    used_by_user_id=func.coalesce(
                        invite_codes.c.used_by_user_id,
                        literal(user_id, invite_codes.c.used_by_user_id.type),
                    ),
                )
                .returning(*invite_codes.c)
            ).mappings().one_or_none()
        return row_dict(row)


class AuthTokenRepository:
    """Single-use tokens for email verification and password reset."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def create(
        self,
        *,
        user_id: str,
        purpose: str,
        token_hash: bytes,
        ttl_seconds: int,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        ts = now or utcnow()
        with self._engine.begin() as conn:
            row = conn.execute(
                auth_tokens.insert()
                .values(
                    id=str(uuid4()),
                    user_id=user_id,
                    purpose=purpose,
                    token_hash=token_hash,
                    expires_at=ts + timedelta(seconds=ttl_seconds),
                    used_at=None,
                    created_at=ts,
                )
                .returning(*auth_tokens.c)
            ).mappings().one()
        return dict(row)

    def consume(
        self, *, token_hash: bytes, purpose: str, now: datetime | None = None
    ) -> dict[str, Any] | None:
        ts = now or utcnow()
        with self._engine.begin() as conn:
            row = conn.execute(
                auth_tokens.update()
                .where(
                    auth_tokens.c.token_hash == token_hash,
                    auth_tokens.c.purpose == purpose,
                    auth_tokens.c.used_at.is_(None),
                    auth_tokens.c.expires_at > ts,
                )
                .values(used_at=ts)
                .returning(*auth_tokens.c)
            ).mappings().one_or_none()
        return row_dict(row)

    def invalidate(self, *, user_id: str, purpose: str, now: datetime | None = None) -> int:
        ts = now or utcnow()
        with self._engine.begin() as conn:
            result = conn.execute(
                update(auth_tokens)
                .where(
                    auth_tokens.c.user_id == user_id,
                    auth_tokens.c.purpose == purpose,
                    auth_tokens.c.used_at.is_(None),
                )
                .values(used_at=ts)
            )
        return int(result.rowcount or 0)


class ThrottleRepository:
    """Fixed-window counters used for login rate limiting."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def bump(
        self, bucket: str, *, window_seconds: int, now: datetime | None = None
    ) -> tuple[int, datetime]:
        ts = now or utcnow()
        expired = auth_throttle.c.window_start <= ts - timedelta(seconds=window_seconds)
        statement = (
            insert(auth_throttle)
            .values(bucket=bucket, window_start=ts, attempts=1)
            .on_conflict_do_update(
                index_elements=[auth_throttle.c.bucket],
                set_={
                    "attempts": case((expired, 1), else_=auth_throttle.c.attempts + 1),
                    "window_start": case((expired, ts), else_=auth_throttle.c.window_start),
                },
            )
            .returning(auth_throttle.c.attempts, auth_throttle.c.window_start)
        )
        with self._engine.begin() as conn:
            row = conn.execute(statement).one()
        return int(row.attempts), row.window_start

    def peek(self, bucket: str) -> tuple[int, datetime] | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                select(auth_throttle.c.attempts, auth_throttle.c.window_start).where(
                    auth_throttle.c.bucket == bucket
                )
            ).one_or_none()
        return (int(row.attempts), row.window_start) if row else None

    def reset(self, bucket: str) -> None:
        with self._engine.begin() as conn:
            conn.execute(delete(auth_throttle).where(auth_throttle.c.bucket == bucket))
