"""Auth business logic: registration, login, refresh rotation, admin actions.

Kept free of FastAPI types so it can be unit-tested and reused from the future
WebSocket and WOPI layers.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, settings
from app.core.security import (
    create_access_token,
    hash_password,
    hash_token,
    needs_rehash,
    new_refresh_token,
    verify_password,
)
from app.models.user import Session, User, UserRole, UserStatus


class AuthError(Exception):
    """Base class for auth failures that map onto 4xx responses."""

    status_code = 400

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class DuplicateAccountError(AuthError):
    status_code = 409


class InvalidCredentialsError(AuthError):
    status_code = 401


class AccountNotActiveError(AuthError):
    status_code = 403


class IssuedTokens:
    __slots__ = ("access_token", "refresh_token", "expires_at")

    def __init__(self, access_token: str, refresh_token: str, expires_at: datetime) -> None:
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.expires_at = expires_at


async def count_users(session: AsyncSession) -> int:
    return int((await session.execute(select(func.count()).select_from(User))).scalar_one())


async def get_user_by_identifier(session: AsyncSession, identifier: str) -> User | None:
    """Look a user up by username or email, both matched case-insensitively."""
    needle = identifier.strip().lower()
    stmt = select(User).where(
        or_(func.lower(User.username) == needle, func.lower(User.email) == needle)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def register_user(
    session: AsyncSession,
    *,
    username: str,
    email: str,
    password: str,
    display_name: str | None = None,
    cfg: Settings | None = None,
) -> User:
    """Create an account.

    The very first account on a fresh server becomes an active admin — there is
    nobody around to approve it. Everyone after that lands in `pending` when
    approval is required.
    """
    cfg = cfg or settings

    if await get_user_by_identifier(session, username) is not None:
        raise DuplicateAccountError("username is already taken")
    if await get_user_by_identifier(session, email) is not None:
        raise DuplicateAccountError("email is already registered")

    is_first_user = await count_users(session) == 0
    user = User(
        username=username,
        email=email.lower(),
        display_name=display_name,
        password_hash=hash_password(password),
        role=UserRole.admin if is_first_user else UserRole.user,
        status=(
            UserStatus.active
            if is_first_user or not cfg.require_admin_approval
            else UserStatus.pending
        ),
    )
    session.add(user)
    await session.flush()
    return user


async def issue_tokens(
    session: AsyncSession,
    user: User,
    *,
    user_agent: str | None = None,
    cfg: Settings | None = None,
) -> IssuedTokens:
    cfg = cfg or settings
    access_token, expires_at = create_access_token(user.id, role=user.role.value, cfg=cfg)
    refresh = new_refresh_token()
    session.add(
        Session(
            user_id=user.id,
            token_hash=hash_token(refresh),
            expires_at=datetime.now(UTC) + timedelta(days=cfg.refresh_token_ttl_days),
            user_agent=(user_agent or "")[:255] or None,
        )
    )
    await session.flush()
    return IssuedTokens(access_token, refresh, expires_at)


def _assert_can_sign_in(user: User) -> None:
    if user.status is UserStatus.pending:
        raise AccountNotActiveError("account is awaiting administrator approval")
    if user.status is UserStatus.disabled:
        raise AccountNotActiveError("account has been disabled")


async def authenticate(
    session: AsyncSession,
    *,
    identifier: str,
    password: str,
    user_agent: str | None = None,
    cfg: Settings | None = None,
) -> tuple[User, IssuedTokens]:
    user = await get_user_by_identifier(session, identifier)
    if user is None or not verify_password(password, user.password_hash):
        # Same error either way, so the response cannot be used to enumerate accounts.
        raise InvalidCredentialsError("invalid username or password")

    _assert_can_sign_in(user)

    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)

    user.last_login_at = datetime.now(UTC)
    tokens = await issue_tokens(session, user, user_agent=user_agent, cfg=cfg)
    return user, tokens


async def _load_live_session(session: AsyncSession, refresh_token: str) -> Session:
    stmt = select(Session).where(Session.token_hash == hash_token(refresh_token))
    record = (await session.execute(stmt)).scalar_one_or_none()
    if record is None or record.revoked_at is not None:
        raise InvalidCredentialsError("refresh token is not valid")
    if _as_utc(record.expires_at) <= datetime.now(UTC):
        raise InvalidCredentialsError("refresh token has expired")
    return record


def _as_utc(value: datetime) -> datetime:
    """SQLite hands back naive datetimes; treat those as UTC."""
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def refresh_tokens(
    session: AsyncSession,
    *,
    refresh_token: str,
    user_agent: str | None = None,
    cfg: Settings | None = None,
) -> tuple[User, IssuedTokens]:
    """Rotate a refresh token: the presented one is revoked and a new pair issued."""
    record = await _load_live_session(session, refresh_token)
    user = await session.get(User, record.user_id)
    if user is None:
        raise InvalidCredentialsError("refresh token is not valid")
    _assert_can_sign_in(user)

    record.revoked_at = datetime.now(UTC)
    tokens = await issue_tokens(session, user, user_agent=user_agent, cfg=cfg)
    return user, tokens


async def revoke_refresh_token(session: AsyncSession, refresh_token: str) -> bool:
    stmt = select(Session).where(Session.token_hash == hash_token(refresh_token))
    record = (await session.execute(stmt)).scalar_one_or_none()
    if record is None or record.revoked_at is not None:
        return False
    record.revoked_at = datetime.now(UTC)
    return True


async def revoke_all_sessions(session: AsyncSession, user_id: uuid.UUID) -> int:
    """Sign a user out everywhere — used on password change and admin reset."""
    stmt = select(Session).where(Session.user_id == user_id, Session.revoked_at.is_(None))
    records = (await session.execute(stmt)).scalars().all()
    now = datetime.now(UTC)
    for record in records:
        record.revoked_at = now
    return len(records)


async def change_password(
    session: AsyncSession, user: User, *, current_password: str, new_password: str
) -> None:
    if not verify_password(current_password, user.password_hash):
        raise InvalidCredentialsError("current password is incorrect")
    user.password_hash = hash_password(new_password)
    await revoke_all_sessions(session, user.id)


async def admin_reset_password(session: AsyncSession, user: User, *, new_password: str) -> None:
    user.password_hash = hash_password(new_password)
    await revoke_all_sessions(session, user.id)


async def set_user_state(
    session: AsyncSession,
    user: User,
    *,
    role: UserRole | None = None,
    status: UserStatus | None = None,
    acting_admin_id: uuid.UUID | None = None,
) -> User:
    """Apply admin changes, refusing edits that would lock everyone out."""
    demoting_self = (
        acting_admin_id == user.id and role is not None and role is not UserRole.admin
    )
    disabling_self = (
        acting_admin_id == user.id and status is not None and status is not UserStatus.active
    )
    if demoting_self or disabling_self:
        raise AuthError("administrators cannot demote or disable their own account")

    if user.is_admin and (demoting := role is not None and role is not UserRole.admin):
        remaining = await _count_active_admins(session, excluding=user.id)
        if demoting and remaining == 0:
            raise AuthError("cannot remove the last administrator")

    if role is not None:
        user.role = role
    if status is not None:
        user.status = status
        if status is not UserStatus.active:
            await revoke_all_sessions(session, user.id)
    return user


async def _count_active_admins(session: AsyncSession, *, excluding: uuid.UUID) -> int:
    stmt = (
        select(func.count())
        .select_from(User)
        .where(
            User.role == UserRole.admin,
            User.status == UserStatus.active,
            User.id != excluding,
        )
    )
    return int((await session.execute(stmt)).scalar_one())
