"""FastAPI application factory."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import api_router
from app.config import settings
from app.db import engine
from app.models import Base
from app.storage import get_blob_store


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    settings.storage_dir.mkdir(parents=True, exist_ok=True)
    settings.blob_dir.mkdir(parents=True, exist_ok=True)
    # Clear staging files left behind by a crash mid-upload. Safe because a
    # promoted blob has already been renamed to its content-addressed name.
    get_blob_store().sweep_temp_files()
    if settings.is_sqlite:
        # Single-PC pilots run without an Alembic step; Postgres deployments are
        # expected to run `alembic upgrade head` as part of their install script.
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
    yield
    await engine.dispose()


def create_app() -> FastAPI:
    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        description="LAN-based collaborative document editor with git-like version control",
        lifespan=lifespan,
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

    @app.get("/health", tags=["meta"])
    async def health() -> dict[str, str]:
        return {"status": "ok", "app": settings.app_name, "version": app.version}

    return app


app = create_app()
