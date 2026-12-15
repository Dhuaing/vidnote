"""Hosted account service: invite registration, login sessions and recovery."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.engine import Engine

from vidnote.adapters.db.accounts import SessionRepository, UserRepository, normalize_email
from vidnote.adapters.db.core import WorkspaceRepository
from vidnote.adapters.db.auth_repo import AuthTokenRepository, InviteCodeRepository, ThrottleRepository
from vidnote.adapters.db.errors import DuplicateEmailError, utcnow
from vidnote.security import hash_password, new_token, password_problem, token_hash, verify_password

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PURPOSE_VERIFY = "verify_email"
PURPOSE_RESET = "reset_password"
LOGIN_WINDOW_SECONDS = 15 * 60
MAX_LOGIN_ATTEMPTS = 5
MAX_LOGIN_ATTEMPTS_PER_IP = 20


class AuthError(Exception):
    """Base class for user-facing auth failures."""

    status = 400
    code = "AUTH_FAILED"
    default_message = "认证请求未完成"

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or self.default_message)


class InvalidInvite(AuthError):
    status = 400
    code = "INVALID_INVITE"
    default_message = "邀请码无效或已被使用"


class InvalidEmail(AuthError):
    status = 422
    code = "INVALID_EMAIL"
    default_message = "请输入有效的邮箱地址"


class WeakPassword(AuthError):
    status = 422
    code = "WEAK_PASSWORD"
    default_message = "密码强度不足"


class EmailTaken(AuthError):
    status = 409
    code = "EMAIL_TAKEN"
    default_message = "该邮箱已注册"


class InvalidCredentials(AuthError):
    status = 401
    code = "INVALID_CREDENTIALS"
    default_message = "邮箱或密码不正确"


class AccountDisabled(AuthError):
    status = 403
    code = "ACCOUNT_DISABLED"
    default_message = "该账号当前不可用"


class InvalidToken(AuthError):
    status = 400
    code = "INVALID_TOKEN"
    default_message = "链接无效或已过期"


class AuthRateLimited(AuthError):
    status = 429
    code = "AUTH_RATE_LIMITED"
    default_message = "尝试次数过多，请稍后再试"

    def __init__(self, retry_after: int) -> None:
        super().__init__()
        self.retry_after = max(1, retry_after)


@dataclass(frozen=True)
class AuthSettings:
    """Server-owned policy for hosted sessions."""

    secret_key: str
    previous_secret_key: str = ""
    session_ttl_seconds: int = 7 * 24 * 3600
    reset_ttl_seconds: int = 30 * 60
    verify_ttl_seconds: int = 24 * 3600
    login_window_seconds: int = LOGIN_WINDOW_SECONDS
    max_login_attempts: int = MAX_LOGIN_ATTEMPTS
    max_login_attempts_per_ip: int = MAX_LOGIN_ATTEMPTS_PER_IP
    dev_tokens: bool = False

    def __post_init__(self) -> None:
        if len(self.secret_key or "") < 32:
            raise ValueError("hosted auth 需要至少 32 字节的 VIDNOTE_SECRET_KEY")
        if self.previous_secret_key and len(self.previous_secret_key) < 32:
            raise ValueError("VIDNOTE_SECRET_KEY_PREVIOUS 至少需要 32 字节")

    def csrf_keys(self) -> tuple[str, ...]:
        """Active key first, plus optional previous key for zero-downtime rotation."""
        if self.previous_secret_key and self.previous_secret_key != self.secret_key:
            return (self.secret_key, self.previous_secret_key)
        return (self.secret_key,)


class AuthService:
    """Everything the web layer needs to authenticate a hosted user."""

    def __init__(self, engine: Engine, settings: AuthSettings) -> None:
        self.settings = settings
        self.users = UserRepository(engine)
        self.sessions = SessionRepository(engine)
        self.workspaces = WorkspaceRepository(engine)
        self.invites = InviteCodeRepository(engine)
        self.tokens = AuthTokenRepository(engine)
        self.throttle = ThrottleRepository(engine)

    # ------------------------------------------------------------------ invites
    def create_invite(
        self, *, note: str = "", ttl_seconds: int | None = None, max_uses: int = 1
    ) -> str:
        """Issue an invite code; ``max_uses`` allows one raw code to seed N accounts."""
        if max_uses < 1:
            raise ValueError("max_uses must be positive")
        raw = new_token()
        expires = utcnow() + timedelta(seconds=ttl_seconds) if ttl_seconds else None
        self.invites.create(
            code_hash=token_hash(raw), note=note, expires_at=expires, max_uses=max_uses
        )
        return raw

    # ------------------------------------------------------------- registration
    def register(
        self, *, invite_code: str, email: str, password: str
    ) -> tuple[dict, str | None]:
        normalized = normalize_email(email or "")
        if not EMAIL_RE.match(normalized):
            raise InvalidEmail()
        problem = password_problem(password)
        if problem:
            raise WeakPassword(problem)
        if self.users.get_by_email(normalized):
            raise EmailTaken()
        try:
            user = self.users.create(
                email=normalized,
                password_hash=hash_password(password),
                email_verified_at=None,
            )
        except DuplicateEmailError as exc:
            raise EmailTaken() from exc
        consumed = self.invites.consume(
            code_hash=token_hash((invite_code or "").strip()), user_id=user["id"]
        )
        if consumed is None:
            # Compensation: remove the account created moments ago; no data hangs off it.
            self.users.delete(user["id"])
            raise InvalidInvite()
        self.workspaces.create(owner_user_id=user["id"], name="我的学习空间")
        return user, self._issue_token(user["id"], PURPOSE_VERIFY, self.settings.verify_ttl_seconds)

    # --------------------------------------------------------------------- login
    def login(self, *, email: str, password: str, client_ip: str = "") -> tuple[str, dict]:
        normalized = normalize_email(email or "")
        now = utcnow()
        buckets = [(f"login:email:{normalized}", self.settings.max_login_attempts)]
        if client_ip:
            buckets.append((f"login:ip:{client_ip}", self.settings.max_login_attempts_per_ip))
        self._assert_not_throttled(buckets, now)

        user = self.users.get_by_email(normalized)
        valid = bool(user) and verify_password(user["password_hash"], password or "")
        if not valid:
            self._record_failures(buckets, now)
            raise InvalidCredentials()
        if user["status"] != "active" or user["deleted_at"] is not None:
            raise AccountDisabled()

        self.throttle.reset(buckets[0][0])
        raw = new_token()
        self.sessions.create(
            user_id=user["id"],
            token_hash=token_hash(raw),
            expires_at=now + timedelta(seconds=self.settings.session_ttl_seconds),
        )
        return raw, user

    # ----------------------------------------------------------------- workspaces
    def workspace_for(self, user_id: str) -> dict:
        """Return the user's default workspace, creating it for pre-existing accounts."""
        owned = self.workspaces.list_for_owner(owner_user_id=user_id)
        if owned:
            return owned[0]
        return self.workspaces.create(owner_user_id=user_id, name="我的学习空间")

    # ------------------------------------------------------------------ sessions
    def authenticate(self, raw_token: str | None) -> dict | None:
        if not raw_token:
            return None
        session = self.sessions.get_active(token_hash=token_hash(raw_token))
        if session is None:
            return None
        user = self.users.get_by_id(session["user_id"])
        if user is None or user["status"] != "active" or user["deleted_at"] is not None:
            return None
        return user

    def logout(self, raw_token: str | None) -> None:
        if not raw_token:
            return
        session = self.sessions.get_active(token_hash=token_hash(raw_token))
        if session is not None:
            self.sessions.revoke(session["id"])

    # ------------------------------------------------------------ email / reset
    def request_password_reset(self, *, email: str) -> str | None:
        normalized = normalize_email(email or "")
        user = self.users.get_by_email(normalized) if EMAIL_RE.match(normalized) else None
        if user is None or user["status"] != "active" or user["deleted_at"] is not None:
            return None
        self.tokens.invalidate(user_id=user["id"], purpose=PURPOSE_RESET)
        return self._issue_token(user["id"], PURPOSE_RESET, self.settings.reset_ttl_seconds)

    def reset_password(self, *, token: str, password: str) -> dict:
        problem = password_problem(password)
        if problem:
            raise WeakPassword(problem)
        consumed = self.tokens.consume(token_hash=token_hash((token or "").strip()), purpose=PURPOSE_RESET)
        if consumed is None:
            raise InvalidToken()
        user = self.users.set_password_hash(consumed["user_id"], hash_password(password))
        self.sessions.revoke_all_for_user(consumed["user_id"])
        return user

    def verify_email(self, *, token: str) -> dict:
        consumed = self.tokens.consume(token_hash=token_hash((token or "").strip()), purpose=PURPOSE_VERIFY)
        if consumed is None:
            raise InvalidToken()
        return self.users.mark_verified(consumed["user_id"])

    # ------------------------------------------------------------------ internal
    def _issue_token(self, user_id: str, purpose: str, ttl_seconds: int) -> str | None:
        raw = new_token()
        self.tokens.create(
            user_id=user_id,
            purpose=purpose,
            token_hash=token_hash(raw),
            ttl_seconds=ttl_seconds,
        )
        # Delivery is not wired to a mail provider yet (T4.x). In dev mode the raw
        # token is returned once so the flow stays verifiable end-to-end.
        return raw if self.settings.dev_tokens else None

    def _assert_not_throttled(
        self, buckets: list[tuple[str, int]], now: datetime
    ) -> None:
        worst: int | None = None
        for bucket, limit in buckets:
            current = self.throttle.peek(bucket)
            if current is None or current[0] < limit:
                continue
            retry_after = int(
                (current[1] + timedelta(seconds=self.settings.login_window_seconds) - now).total_seconds()
            )
            worst = retry_after if worst is None else max(worst, retry_after)
        if worst is not None:
            raise AuthRateLimited(worst)

    def _record_failures(self, buckets: list[tuple[str, int]], now: datetime) -> None:
        for bucket, _limit in buckets:
            self.throttle.bump(bucket, window_seconds=self.settings.login_window_seconds, now=now)
