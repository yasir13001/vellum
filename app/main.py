"""FastAPI application factory."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.api import api_router
from app.config import BASE_DIR, settings
from app.db import engine
from app.schema import run_migrations
from app.storage import get_blob_store
from app.web import web_router
from app.web.deps import (
    RedirectToLogin,
    RedirectToPage,
    RedirectToRefresh,
    login_redirect,
)
from app.wopi import wopi_router

STATIC_DIR = Path(BASE_DIR) / "app" / "static"


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    settings.storage_dir.mkdir(parents=True, exist_ok=True)
    settings.blob_dir.mkdir(parents=True, exist_ok=True)
    # Clear staging files left behind by a crash mid-upload. Safe because a
    # promoted blob has already been renamed to its content-addressed name.
    get_blob_store().sweep_temp_files()
    if settings.is_sqlite:
        # Single-PC pilots have no separate install step, so the schema is brought
        # up to date here. Migrations rather than create_all: create_all makes a
        # correct schema but never alters an existing one, so a database holding
        # real work would silently stop matching the code after any change.
        # Postgres deployments run `alembic upgrade head` from their entrypoint.
        #
        # On a worker thread with its own synchronous connection: Alembic is
        # synchronous, and running it through the async engine's greenlet worker
        # deadlocks — startup hangs after logging the upgrade and never finishes.
        await asyncio.to_thread(run_migrations)
    yield
    await engine.dispose()


def create_app() -> FastAPI:
    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        description="LAN-based collaborative document editor with git-like version control",
        lifespan=lifespan,
        # The UI owns the root paths, so the API's own pages move under /api too.
        docs_url="/api/docs",
        redoc_url="/api/redoc",
        openapi_url="/api/openapi.json",
    )

    # LAN clients reach the server by hostname, .local name, or raw IP, so the
    # origin varies per client; credentials travel in the Authorization header.
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"https?://.*",
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(api_router)
    app.include_router(web_router)
    # Called by the Collabora container, not by a browser, so it lives outside
    # both the /api prefix and the cookie-session layer.
    app.include_router(wopi_router)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.exception_handler(RedirectToLogin)
    async def _to_login(_: Request, exc: RedirectToLogin) -> RedirectResponse:
        """A signed-out browser gets the login form, not a JSON 401."""
        return login_redirect(exc.next_url, exc.message)

    @app.exception_handler(RedirectToRefresh)
    async def _to_refresh(_: Request, exc: RedirectToRefresh) -> RedirectResponse:
        """Rotate an expired access token, then continue to the original page."""
        return RedirectResponse(
            f"/session/refresh?next={quote(exc.next_url, safe='')}", status_code=303
        )

    @app.exception_handler(RedirectToPage)
    async def _to_page(_: Request, exc: RedirectToPage) -> RedirectResponse:
        """Signed in but not permitted: say so, rather than bouncing to login."""
        separator = "&" if "?" in exc.path else "?"
        return RedirectResponse(
            f"{exc.path}{separator}message={quote(exc.message, safe='')}&kind=error",
            status_code=303,
        )

    @app.get("/health", tags=["meta"])
    async def health() -> dict[str, str]:
        return {"status": "ok", "app": settings.app_name, "version": app.version}

    return app


app = create_app()
