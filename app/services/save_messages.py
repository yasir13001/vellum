"""Parking a commit message for the editor's next save.

WOPI carries no field for it, so the message is stored here between the user
typing it and Collabora sending the bytes. It is consumed on first use: the next
autosave should not silently reuse a message written for an earlier edit.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.editor import PendingSaveMessage

MAX_MESSAGE_LENGTH = 500


async def set_message(
    session: AsyncSession,
    *,
    repository_id: uuid.UUID,
    branch: str,
    user_id: uuid.UUID,
    message: str,
) -> None:
    """Record (or replace) the message for this user's next save on this branch."""
    text = message.strip()[:MAX_MESSAGE_LENGTH]
    existing = await _find(session, repository_id=repository_id, branch=branch, user_id=user_id)

    if not text:
        # An empty box means "no message", so drop any earlier one rather than
        # letting it apply to an edit the user did not describe.
        if existing is not None:
            await session.delete(existing)
            await session.flush()
        return

    if existing is not None:
        existing.message = text
    else:
        session.add(
            PendingSaveMessage(
                repository_id=repository_id, branch=branch, user_id=user_id, message=text
            )
        )
    await session.flush()


async def consume_message(
    session: AsyncSession, *, repository_id: uuid.UUID, branch: str, user_id: uuid.UUID
) -> str | None:
    """Take the message, if any, and clear it."""
    existing = await _find(session, repository_id=repository_id, branch=branch, user_id=user_id)
    if existing is None:
        return None

    message = existing.message
    await session.delete(existing)
    await session.flush()
    return message


async def _find(
    session: AsyncSession, *, repository_id: uuid.UUID, branch: str, user_id: uuid.UUID
) -> PendingSaveMessage | None:
    stmt = select(PendingSaveMessage).where(
        PendingSaveMessage.repository_id == repository_id,
        PendingSaveMessage.branch == branch,
        PendingSaveMessage.user_id == user_id,
    )
    return (await session.execute(stmt)).scalar_one_or_none()
