"""Authentication endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status

from app.api.deps import CurrentUser, DbSession
from app.config import settings
from app.models.user import UserStatus
from app.schemas.auth import (
    LoginRequest,
    PasswordChangeRequest,
    RefreshRequest,
    RegisterRequest,
    RegisterResponse,
    TokenPair,
    UserOut,
)
from app.services import auth as auth_service

router = APIRouter(prefix="/auth", tags=["auth"])


def _tokens_out(tokens: auth_service.IssuedTokens) -> TokenPair:
    return TokenPair(
        access_token=tokens.access_token,
        refresh_token=tokens.refresh_token,
        expires_at=tokens.expires_at,
    )


def _http_error(exc: auth_service.AuthError) -> HTTPException:
    headers = {"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else None
    return HTTPException(status_code=exc.status_code, detail=exc.message, headers=headers)


@router.post("/register", response_model=RegisterResponse, status_code=status.HTTP_201_CREATED)
async def register(payload: RegisterRequest, request: Request, session: DbSession):
    try:
        user = await auth_service.register_user(
            session,
            username=payload.username,
            email=payload.email,
            password=payload.password,
            display_name=payload.display_name,
        )
    except auth_service.AuthError as exc:
        raise _http_error(exc) from exc

    tokens = None
    if user.status is UserStatus.active:
        issued = await auth_service.issue_tokens(
            session, user, user_agent=request.headers.get("user-agent")
        )
        tokens = _tokens_out(issued)
        message = (
            "administrator account created"
            if user.is_admin
            else "account created and activated"
        )
    else:
        message = "account created; an administrator must approve it before you can sign in"

    await session.commit()
    return RegisterResponse(user=UserOut.model_validate(user), tokens=tokens, message=message)


@router.post("/login", response_model=TokenPair)
async def login(payload: LoginRequest, request: Request, session: DbSession):
    try:
        _, tokens = await auth_service.authenticate(
            session,
            identifier=payload.identifier,
            password=payload.password,
            user_agent=request.headers.get("user-agent"),
        )
    except auth_service.AuthError as exc:
        raise _http_error(exc) from exc
    await session.commit()
    return _tokens_out(tokens)


@router.post("/refresh", response_model=TokenPair)
async def refresh(payload: RefreshRequest, request: Request, session: DbSession):
    try:
        _, tokens = await auth_service.refresh_tokens(
            session,
            refresh_token=payload.refresh_token,
            user_agent=request.headers.get("user-agent"),
        )
    except auth_service.AuthError as exc:
        raise _http_error(exc) from exc
    await session.commit()
    return _tokens_out(tokens)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(payload: RefreshRequest, session: DbSession):
    await auth_service.revoke_refresh_token(session, payload.refresh_token)
    await session.commit()


@router.get("/me", response_model=UserOut)
async def me(user: CurrentUser):
    return UserOut.model_validate(user)


@router.post("/password", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(payload: PasswordChangeRequest, user: CurrentUser, session: DbSession):
    """Change your own password. All existing sessions are revoked."""
    try:
        await auth_service.change_password(
            session,
            user,
            current_password=payload.current_password,
            new_password=payload.new_password,
        )
    except auth_service.AuthError as exc:
        raise _http_error(exc) from exc
    await session.commit()


@router.get("/config", tags=["meta"])
async def auth_config():
    """Lets the frontend tell users what to expect before they register."""
    return {
        "require_admin_approval": settings.require_admin_approval,
        "min_password_length": settings.min_password_length,
    }
