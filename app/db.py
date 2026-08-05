"""Async SQLAlchemy engine, session factory and FastAPI dependency."""

from __future__ import annotations

from collections.abc import AsyncIterator

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from app.config import Settings, settings


def build_engine(cfg: Settings | None = None) -> AsyncEngine:
    cfg = cfg or settings
    kwargs: dict = {"echo": cfg.debug, "future": True}
    if cfg.is_sqlite:
        # SQLite needs a shared connection for in-memory URLs, and check_same_thread
        # off because aiosqlite runs statements on a worker thread.
        kwargs["connect_args"] = {"check_same_thread": False}
        if ":memory:" in cfg.database_url:
            kwargs["poolclass"] = StaticPool
    else:
        kwargs["pool_pre_ping"] = True
    async_engine = create_async_engine(cfg.database_url, **kwargs)
    if cfg.is_sqlite:
        _enable_sqlite_pragmas(async_engine)
    return async_engine


def _enable_sqlite_pragmas(async_engine: AsyncEngine) -> None:
    """SQLite ignores FK constraints unless asked; WAL keeps readers unblocked."""

    @event.listens_for(async_engine.sync_engine, "connect")
    def _set_pragmas(dbapi_connection, _record) -> None:  # noqa: ANN001
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()


engine: AsyncEngine = build_engine()
SessionFactory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency yielding a session that rolls back on error."""
    async with SessionFactory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
