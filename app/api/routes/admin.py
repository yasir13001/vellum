"""Admin-only user management: approve, promote, disable, reset passwords."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import select

from app.api.deps import CurrentAdmin, DbSession
from app.models.user import User, UserStatus
from app.schemas.auth import AdminPasswordResetRequest, UserOut, UserUpdateRequest
from app.services import auth as auth_service

router = APIRouter(prefix="/admin", tags=["admin"])


async def _load_user(session: DbSession, user_id: uuid.UUID) -> User:
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="user not found")
    return user


@router.get("/users", response_model=list[UserOut])
async def list_users(
    _: CurrentAdmin,
    session: DbSession,
    status_filter: Annotated[UserStatus | None, Query(alias="status")] = None,
):
    stmt = select(User).order_by(User.created_at)
    if status_filter is not None:
        stmt = stmt.where(User.status == status_filter)
    users = (await session.execute(stmt)).scalars().all()
    return [UserOut.model_validate(u) for u in users]


@router.post("/users/{user_id}/approve", response_model=UserOut)
async def approve_user(user_id: uuid.UUID, admin: CurrentAdmin, session: DbSession):
    user = await _load_user(session, user_id)
    if user.status is UserStatus.active:
        return UserOut.model_validate(user)
    try:
        await auth_service.set_user_state(
            session, user, status=UserStatus.active, acting_admin_id=admin.id
        )
    except auth_service.AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    await session.commit()
    return UserOut.model_validate(user)


@router.patch("/users/{user_id}", response_model=UserOut)
async def update_user(
    user_id: uuid.UUID, payload: UserUpdateRequest, admin: CurrentAdmin, session: DbSession
):
    user = await _load_user(session, user_id)
    try:
        await auth_service.set_user_state(
            session, user, role=payload.role, status=payload.status, acting_admin_id=admin.id
        )
    except auth_service.AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    await session.commit()
    return UserOut.model_validate(user)


@router.post("/users/{user_id}/password", status_code=status.HTTP_204_NO_CONTENT)
async def reset_password(
    user_id: uuid.UUID,
    payload: AdminPasswordResetRequest,
    _: CurrentAdmin,
    session: DbSession,
):
    """No email on a LAN, so this is the password-recovery path (§3.1)."""
    user = await _load_user(session, user_id)
    await auth_service.admin_reset_password(session, user, new_password=payload.new_password)
    await session.commit()


@router.post("/users/{user_id}/sessions/revoke", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_sessions(user_id: uuid.UUID, _: CurrentAdmin, session: DbSession):
    user = await _load_user(session, user_id)
    await auth_service.revoke_all_sessions(session, user.id)
    await session.commit()
