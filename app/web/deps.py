"""Session handling for the server-rendered UI.

The JSON API takes a bearer token; a browser cannot conveniently hold one, so the
UI uses HttpOnly cookies instead. Two consequences shape this module:

* **Failures redirect rather than return 401.** A person who is signed out should
  land on the login form, not read a JSON error.
* **Access tokens are short-lived**, so the UI would otherwise sign people out
  every half hour. When an access token has expired but the refresh cookie is
  still good, the request is bounced through ``/session/refresh``, which rotates
  the pair and sends the browser back where it was going. Rotation happens in a
  normal route, so the ``Set-Cookie`` header has somewhere to live.
"""

from __future__ import annotations

from typing import Annotated
from urllib.parse import quote

from fastapi import Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import TokenError, decode_access_token
from app.db import get_session
from app.models.user import User, UserStatus

ACCESS_COOKIE = "access_token"
REFRESH_COOKIE = "refresh_token"


class RedirectToLogin(Exception):
    """Signed out, or the session could not be recovered."""

    def __init__(self, next_url: str, message: str | None = None) -> None:
        super().__init__(message or "not signed in")
        self.next_url = next_url
        self.message = message


class RedirectToRefresh(Exception):
    """The access token expired but a refresh token is still available."""

    def __init__(self, next_url: str) -> None:
        super().__init__("session refresh required")
        self.next_url = next_url


class RedirectToPage(Exception):
    """Signed in, but not allowed here.

    Distinct from :class:`RedirectToLogin` because bouncing an authenticated user
    to the login form silently drops the explanation — the form immediately
    redirects them onward again, and they never learn why they were turned away.
    """

    def __init__(self, path: str, message: str) -> None:
        super().__init__(message)
        self.path = path
        self.message = message


def _target(request: Request) -> str:
    query = request.url.query
    return f"{request.url.path}?{query}" if query else request.url.path


async def get_web_user(
    request: Request, session: Annotated[AsyncSession, Depends(get_session)]
) -> User:
    """The signed-in user, or a redirect telling the browser what to do next."""
    token = request.cookies.get(ACCESS_COOKIE)
    refresh = request.cookies.get(REFRESH_COOKIE)
    target = _target(request)

    if not token:
        if refresh:
            raise RedirectToRefresh(target)
        raise RedirectToLogin(target)

    try:
        claims = decode_access_token(token)
    except TokenError:
        if refresh:
            raise RedirectToRefresh(target) from None
        raise RedirectToLogin(target, "your session has expired") from None

    user = await session.get(User, claims.subject)
    if user is None:
        raise RedirectToLogin(target)
    if user.status is not UserStatus.active:
        raise RedirectToLogin(target, "your account is no longer active")
    return user


WebUser = Annotated[User, Depends(get_web_user)]


async def get_web_admin(user: WebUser) -> User:
    if not user.is_admin:
        raise RedirectToPage("/repositories", "That page is for administrators only.")
    return user


WebAdmin = Annotated[User, Depends(get_web_admin)]


async def get_optional_web_user(
    request: Request, session: Annotated[AsyncSession, Depends(get_session)]
) -> User | None:
    """For pages that render differently when signed in but do not require it."""
    try:
        return await get_web_user(request, session)
    except (RedirectToLogin, RedirectToRefresh):
        return None


OptionalWebUser = Annotated[User | None, Depends(get_optional_web_user)]


def set_session_cookies(
    response: RedirectResponse | object, *, access_token: str, refresh_token: str
) -> None:
    """Attach the session cookies.

    HttpOnly keeps the tokens away from scripts, and SameSite=Lax stops another
    site from driving authenticated requests while still allowing normal
    top-level navigation into the app. `secure` is deliberately *not* set: this
    is a LAN tool usually served over plain HTTP, and a secure cookie would
    simply never be sent.
    """
    common = {"httponly": True, "samesite": "lax", "path": "/"}
    response.set_cookie(ACCESS_COOKIE, access_token, **common)
    response.set_cookie(REFRESH_COOKIE, refresh_token, **common)


def clear_session_cookies(response: object) -> None:
    response.delete_cookie(ACCESS_COOKIE, path="/")
    response.delete_cookie(REFRESH_COOKIE, path="/")


def login_redirect(next_url: str, message: str | None = None) -> RedirectResponse:
    destination = f"/login?next={quote(next_url, safe='')}"
    if message:
        destination += f"&message={quote(message, safe='')}"
    return RedirectResponse(destination, status_code=303)
