"""Password hashing and JWT issuing/verification.

Argon2id is used directly (not through passlib) to avoid the bcrypt backend
version drift that breaks passlib on recent releases, and because Argon2 is the
current recommendation for password storage.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.config import Settings, settings

_hasher = PasswordHasher(
    time_cost=settings.argon2_time_cost,
    memory_cost=settings.argon2_memory_cost_kib,
    parallelism=settings.argon2_parallelism,
)

TokenType = Literal["access", "refresh"]


class TokenError(Exception):
    """Raised when a token is malformed, expired, or of the wrong type."""


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False
    return True


def needs_rehash(password_hash: str) -> bool:
    """True when the stored hash predates the current Argon2 cost parameters."""
    try:
        return _hasher.check_needs_rehash(password_hash)
    except InvalidHashError:
        return True


def new_refresh_token() -> str:
    """An opaque high-entropy refresh token; only its digest is persisted."""
    return secrets.token_urlsafe(48)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class TokenClaims:
    subject: uuid.UUID
    token_type: TokenType
    expires_at: datetime
    raw: dict[str, Any]


def create_access_token(
    user_id: uuid.UUID,
    *,
    role: str,
    cfg: Settings | None = None,
    extra: dict[str, Any] | None = None,
) -> tuple[str, datetime]:
    cfg = cfg or settings
    expires_at = datetime.now(UTC) + timedelta(minutes=cfg.access_token_ttl_minutes)
    payload: dict[str, Any] = {
        "sub": str(user_id),
        "typ": "access",
        "role": role,
        "iat": int(datetime.now(UTC).timestamp()),
        "exp": int(expires_at.timestamp()),
        "jti": uuid.uuid4().hex,
        **(extra or {}),
    }
    token = jwt.encode(payload, cfg.secret_key, algorithm=cfg.jwt_algorithm)
    return token, expires_at


def decode_access_token(token: str, cfg: Settings | None = None) -> TokenClaims:
    cfg = cfg or settings
    try:
        payload = jwt.decode(token, cfg.secret_key, algorithms=[cfg.jwt_algorithm])
    except jwt.PyJWTError as exc:
        raise TokenError(str(exc)) from exc

    if payload.get("typ") != "access":
        raise TokenError("not an access token")
    try:
        subject = uuid.UUID(payload["sub"])
    except (KeyError, ValueError) as exc:
        raise TokenError("missing or malformed subject") from exc

    return TokenClaims(
        subject=subject,
        token_type="access",
        expires_at=datetime.fromtimestamp(payload["exp"], tz=UTC),
        raw=payload,
    )
