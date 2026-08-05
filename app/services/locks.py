"""Editor lock bookkeeping for the WOPI protocol.

WOPI locks are opaque strings the host stores and compares but never interprets.
The rules below are the ones the protocol specifies; getting them wrong shows up
as an editor that silently refuses to save, so each branch is spelled out.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, settings
from app.models.lock import EditorLock


class LockConflict(Exception):
    """Someone else holds the lock.

    WOPI requires the *current* lock value to be returned in the ``X-WOPI-Lock``
    response header so the client can decide what to do, so it is carried here.
    """

    def __init__(self, current_lock: str) -> None:
        super().__init__("the document is locked by another editing session")
        self.current_lock = current_lock


async def get_lock(
    session: AsyncSession, *, repository_id: uuid.UUID, branch: str
) -> EditorLock | None:
    """The live lock, or None. Expired locks are treated as absent and removed."""
    stmt = select(EditorLock).where(
        EditorLock.repository_id == repository_id, EditorLock.branch == branch
    )
    lock = (await session.execute(stmt)).scalar_one_or_none()
    if lock is None:
        return None
    if lock.is_expired:
        # A browser that crashed must not lock a document forever.
        await session.delete(lock)
        await session.flush()
        return None
    return lock


def _expiry(cfg: Settings | None = None) -> datetime:
    cfg = cfg or settings
    return datetime.now(UTC) + timedelta(minutes=cfg.wopi_lock_ttl_minutes)


async def acquire(
    session: AsyncSession,
    *,
    repository_id: uuid.UUID,
    branch: str,
    lock_value: str,
    user_id: uuid.UUID | None,
    cfg: Settings | None = None,
) -> EditorLock:
    """Take the lock, or refresh it if this client already holds it."""
    existing = await get_lock(session, repository_id=repository_id, branch=branch)

    if existing is None:
        lock = EditorLock(
            repository_id=repository_id,
            branch=branch,
            lock_value=lock_value,
            held_by_id=user_id,
            expires_at=_expiry(cfg),
        )
        session.add(lock)
        await session.flush()
        return lock

    if existing.lock_value != lock_value:
        raise LockConflict(existing.lock_value)

    existing.expires_at = _expiry(cfg)
    await session.flush()
    return existing


async def refresh(
    session: AsyncSession,
    *,
    repository_id: uuid.UUID,
    branch: str,
    lock_value: str,
    cfg: Settings | None = None,
) -> EditorLock:
    existing = await get_lock(session, repository_id=repository_id, branch=branch)
    if existing is None:
        # Refreshing a lock that is gone is a conflict against the empty string,
        # which is how WOPI expresses "not currently locked".
        raise LockConflict("")
    if existing.lock_value != lock_value:
        raise LockConflict(existing.lock_value)

    existing.expires_at = _expiry(cfg)
    await session.flush()
    return existing


async def release(
    session: AsyncSession, *, repository_id: uuid.UUID, branch: str, lock_value: str
) -> None:
    existing = await get_lock(session, repository_id=repository_id, branch=branch)
    if existing is None:
        raise LockConflict("")
    if existing.lock_value != lock_value:
        raise LockConflict(existing.lock_value)

    await session.delete(existing)
    await session.flush()


async def release_forcibly(
    session: AsyncSession, *, repository_id: uuid.UUID, branch: str
) -> bool:
    """Drop a lock regardless of its value — an administrator's unstick button."""
    existing = await get_lock(session, repository_id=repository_id, branch=branch)
    if existing is None:
        return False
    await session.delete(existing)
    await session.flush()
    return True
