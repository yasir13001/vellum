"""Shared FastAPI dependencies: current user, admin guard, DB session."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import TokenError, decode_access_token
from app.db import get_session
from app.models.user import User, UserStatus

# auto_error=False so a missing header produces our own 401 with a WWW-Authenticate
# header rather than FastAPI's bare 403.
bearer_scheme = HTTPBearer(auto_error=False)

DbSession = Annotated[AsyncSession, Depends(get_session)]

_UNAUTHORIZED = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="not authenticated",
    headers={"WWW-Authenticate": "Bearer"},
)


def _token_from_request(
    request: Request, credentials: HTTPAuthorizationCredentials | None
) -> str | None:
    if credentials is not None and credentials.scheme.lower() == "bearer":
        return credentials.credentials
    # The HTMX frontend keeps its access token in a cookie, so accept that too.
    return request.cookies.get("access_token")


async def get_current_user(
    request: Request,
    session: DbSession,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)] = None,
) -> User:
    token = _token_from_request(request, credentials)
    if not token:
        raise _UNAUTHORIZED

    try:
        claims = decode_access_token(token)
    except TokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    user = await session.get(User, claims.subject)
    if user is None:
        raise _UNAUTHORIZED
    if user.status is not UserStatus.active:
        # An account disabled after its token was issued must stop working now.
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="account is not active")
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


async def get_current_admin(user: CurrentUser) -> User:
    if not user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="administrator privileges required"
        )
    return user


CurrentAdmin = Annotated[User, Depends(get_current_admin)]
