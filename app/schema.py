"""Bringing a database up to the current schema on startup.

SQLite pilots used to create their tables with ``create_all``, which produces a
correct schema but leaves Alembic no version stamp — so the first migration that
altered an existing table could never be applied to them. A database holding
real work would simply stop matching the code.

This module closes that gap. Every database, SQLite included, is now migrated:

* empty database - run every migration, ending stamped at head
* unstamped but populated - work out which revision its schema already matches,
  stamp that, then migrate forward
* stamped - migrate forward

The adoption step exists for databases created before this change. It identifies
a revision by the table each one introduced, which is exactly what ``create_all``
would have produced at that point in the project's history.
"""

from __future__ import annotations

import logging
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Connection, create_engine, inspect

from app.config import BASE_DIR, Settings, settings

logger = logging.getLogger(__name__)

# Newest first. Each entry names the table that revision introduced, so the
# newest marker a database contains identifies the revision it already matches.
_ADOPTION_MARKERS: tuple[tuple[str, str], ...] = (
    ("699dcdf7418e", "pending_save_messages"),
    ("b9b04bd83e16", "editor_locks"),
    ("03d9022fc4bb", "merge_requests"),
    ("0b07edddede7", "commits"),
    ("9a71158761df", "users"),
)


def alembic_config(cfg: Settings | None = None) -> Config:
    cfg = cfg or settings
    config = Config(str(Path(BASE_DIR) / "alembic.ini"))
    config.set_main_option("script_location", str(Path(BASE_DIR) / "migrations"))
    config.set_main_option("sqlalchemy.url", cfg.database_url)
    return config


def current_revision(connection: Connection) -> str | None:
    return MigrationContext.configure(connection).get_current_revision()


def adoption_revision(connection: Connection) -> str | None:
    """The revision an unstamped database already satisfies, or None if empty."""
    tables = set(inspect(connection).get_table_names())
    tables.discard("alembic_version")
    if not tables:
        return None

    for revision, marker in _ADOPTION_MARKERS:
        if marker in tables:
            return revision

    # Tables we do not recognise: refuse rather than stamp something untrue and
    # let a later migration run against a schema it was not written for.
    raise RuntimeError(
        "the database contains tables this application does not recognise "
        f"({', '.join(sorted(tables))}); refusing to guess its schema version"
    )


def upgrade_to_head(connection: Connection, cfg: Settings | None = None) -> None:
    """Stamp an unversioned database if needed, then run outstanding migrations.

    Takes a **synchronous** connection. Alembic is synchronous throughout, and
    driving it through an async engine's greenlet worker deadlocks: startup hangs
    after logging the upgrade and never completes. Callers on an event loop
    should use :func:`run_migrations`, which does this on a worker thread.
    """
    config = alembic_config(cfg)
    # Alembic's env.py uses this connection instead of opening its own, so the
    # whole thing runs against the caller's transaction.
    config.attributes["connection"] = connection

    if current_revision(connection) is None:
        baseline = adoption_revision(connection)
        if baseline is not None:
            logger.info("adopting existing database at revision %s", baseline)
            command.stamp(config, baseline)

    command.upgrade(config, "head")


def sync_database_url(cfg: Settings | None = None) -> str:
    """The database URL with its async driver removed.

    Alembic needs a synchronous driver; the application otherwise only ever
    holds an async one.
    """
    cfg = cfg or settings
    url = cfg.database_url
    for async_driver, sync_driver in (
        ("sqlite+aiosqlite", "sqlite"),
        ("postgresql+asyncpg", "postgresql"),
    ):
        if url.startswith(async_driver):
            return sync_driver + url[len(async_driver) :]
    return url


def run_migrations(cfg: Settings | None = None) -> None:
    """Bring the database up to head on its own synchronous connection.

    Blocking, so call it with ``asyncio.to_thread`` from async startup.
    """
    engine = create_engine(sync_database_url(cfg), future=True)
    try:
        with engine.begin() as connection:
            upgrade_to_head(connection, cfg)
    finally:
        engine.dispose()
