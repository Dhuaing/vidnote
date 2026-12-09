"""Password hashing, session tokens and CSRF derivation for hosted accounts."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

PASSWORD_MIN_LENGTH = 10
PASSWORD_MAX_LENGTH = 128

# Argon2id with library defaults (64 MiB, 3 passes, 4 lanes); identifiers are
# encoded in the hash string so a future parameter change can rehash on login.
_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def password_problem(password: str) -> str | None:
    """Return a user-facing problem, or None when the password is acceptable."""
    if not isinstance(password, str) or len(password) < PASSWORD_MIN_LENGTH:
        return f"密码至少需要 {PASSWORD_MIN_LENGTH} 位"
    if len(password) > PASSWORD_MAX_LENGTH:
        return f"密码不能超过 {PASSWORD_MAX_LENGTH} 位"
    if not any(ch.isalpha() for ch in password) or not any(ch.isdigit() for ch in password):
        return "密码需同时包含字母与数字"
    return None


def new_token() -> str:
    """Opaque 256-bit token handed to the browser; only its hash is stored."""
    return secrets.token_urlsafe(32)


def token_hash(raw: str) -> bytes:
    return hashlib.sha256(raw.encode("utf-8")).digest()


def csrf_token(secret_key: str, session_token: str) -> str:
    """Derive a per-session CSRF token so nothing extra needs storing."""
    digest = hmac.new(
        secret_key.encode("utf-8"), f"csrf:{session_token}".encode("utf-8"), hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def constant_time_equals(left: str, right: str) -> bool:
    return secrets.compare_digest(left.encode("utf-8"), right.encode("utf-8"))
