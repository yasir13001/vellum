"""Sign-in, registration and session refresh for the browser UI."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse
from pydantic import ValidationError as PydanticValidationError

from app.api.deps import DbSession
from app.config import settings
from app.models.user import UserStatus
from app.schemas.auth import RegisterRequest
from app.services import auth as auth_service
from app.web.deps import (
    REFRESH_COOKIE,
    clear_session_cookies,
    set_session_cookies,
)
from app.web.templates import render

router = APIRouter(tags=["web"], include_in_schema=False)


def _safe_next(value: str | None) -> str:
    """Only allow same-site redirects.

    A ``next`` parameter that accepts an absolute URL turns the login form into
    an open redirect, which is a standard phishing lever.
    """
    if not value or not value.startswith("/") or value.startswith("//"):
        return "/repositories"
    return value


@router.get("/login")
async def login_form(request: Request, session: DbSession):
    if request.cookies.get("access_token"):
        return RedirectResponse("/repositories", status_code=303)
    return render(
        request,
        "auth/login.html",
        {
            "user": None,
            "next_url": _safe_next(request.query_params.get("next")),
            "first_run": await auth_service.count_users(session) == 0,
            "error": request.query_params.get("message"),
        },
    )


@router.post("/login")
async def login(
    request: Request,
    session: DbSession,
    identifier: Annotated[str, Form()],
    password: Annotated[str, Form()],
    next: Annotated[str | None, Form()] = None,
):
    try:
        _, tokens = await auth_service.authenticate(
            session,
            identifier=identifier,
            password=password,
            user_agent=request.headers.get("user-agent"),
        )
    except auth_service.AuthError as exc:
        await session.rollback()
        return render(
            request,
            "auth/login.html",
            {
                "user": None,
                "next_url": _safe_next(next),
                "identifier": identifier,
                "error": exc.message,
                "first_run": False,
            },
            status_code=401,
        )

    await session.commit()
    response = RedirectResponse(_safe_next(next), status_code=303)
    set_session_cookies(
        response, access_token=tokens.access_token, refresh_token=tokens.refresh_token
    )
    return response


@router.get("/register")
async def register_form(request: Request, session: DbSession):
    return render(
        request,
        "auth/register.html",
        {
            "user": None,
            "form": {},
            "first_run": await auth_service.count_users(session) == 0,
            "require_approval": settings.require_admin_approval,
            "min_password_length": settings.min_password_length,
            "error": None,
        },
    )


@router.post("/register")
async def register(
    request: Request,
    session: DbSession,
    username: Annotated[str, Form()],
    email: Annotated[str, Form()],
    password: Annotated[str, Form()],
    display_name: Annotated[str | None, Form()] = None,
):
    form = {"username": username, "email": email, "display_name": display_name}
    first_run = await auth_service.count_users(session) == 0

    def failure(message: str):
        return render(
            request,
            "auth/register.html",
            {
                "user": None,
                "form": form,
                "first_run": first_run,
                "require_approval": settings.require_admin_approval,
                "min_password_length": settings.min_password_length,
                "error": message,
            },
            status_code=422,
        )

    # Reuse the API's schema so the browser and the API enforce identical rules.
    try:
        payload = RegisterRequest(
            username=username, email=email, password=password, display_name=display_name or None
        )
    except PydanticValidationError as exc:
        return failure("; ".join(e["msg"].replace("Value error, ", "") for e in exc.errors()))

    try:
        created = await auth_service.register_user(
            session,
            username=payload.username,
            email=payload.email,
            password=payload.password,
            display_name=payload.display_name,
        )
    except auth_service.AuthError as exc:
        await session.rollback()
        return failure(exc.message)

    if created.status is not UserStatus.active:
        await session.commit()
        return RedirectResponse(
            "/login?message=Account+created.+An+administrator+must+approve+it+before+you+can+sign+in.",
            status_code=303,
        )

    tokens = await auth_service.issue_tokens(
        session, created, user_agent=request.headers.get("user-agent")
    )
    await session.commit()
    response = RedirectResponse("/repositories", status_code=303)
    set_session_cookies(
        response, access_token=tokens.access_token, refresh_token=tokens.refresh_token
    )
    return response


@router.post("/logout")
async def logout(request: Request, session: DbSession):
    refresh = request.cookies.get(REFRESH_COOKIE)
    if refresh:
        await auth_service.revoke_refresh_token(session, refresh)
        await session.commit()

    response = RedirectResponse("/login?message=You+have+been+signed+out.", status_code=303)
    clear_session_cookies(response)
    return response


@router.get("/session/refresh")
async def refresh_session(request: Request, session: DbSession):
    """Rotate an expired access token and continue to the original page.

    Pages bounce here instead of refreshing inline because a dependency has no
    response object to attach ``Set-Cookie`` to.
    """
    target = _safe_next(request.query_params.get("next"))
    refresh = request.cookies.get(REFRESH_COOKIE)

    if not refresh:
        response = RedirectResponse(f"/login?next={target}", status_code=303)
        clear_session_cookies(response)
        return response

    try:
        _, tokens = await auth_service.refresh_tokens(
            session, refresh_token=refresh, user_agent=request.headers.get("user-agent")
        )
    except auth_service.AuthError:
        await session.rollback()
        # Clearing the cookies is what stops a dead refresh token from bouncing
        # the browser between here and the page forever.
        response = RedirectResponse(
            "/login?message=Your+session+has+expired.+Please+sign+in+again.", status_code=303
        )
        clear_session_cookies(response)
        return response

    await session.commit()
    response = RedirectResponse(target, status_code=303)
    set_session_cookies(
        response, access_token=tokens.access_token, refresh_token=tokens.refresh_token
    )
    return response
