"""Alembic environment, wired to the async engine and app settings."""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import Connection

from app.config import settings
from app.db import build_engine
from app.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _configure(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        # SQLite cannot ALTER most things in place; batch mode rewrites the table.
        render_as_batch=settings.is_sqlite,
    )


def run_migrations_offline() -> None:
    context.configure(
        url=settings.database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=settings.is_sqlite,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    engine = build_engine()
    async with engine.connect() as connection:
        await connection.run_sync(lambda sync_conn: _configure(sync_conn))
        await connection.run_sync(lambda _: context.run_migrations())
        await connection.commit()
    await engine.dispose()


def run_migrations_with_connection(connection) -> None:  # noqa: ANN001
    """Migrate on a connection the caller already opened.

    Used by application startup, which runs migrations inside its own
    transaction rather than letting Alembic open a second connection to a
    database SQLite would then have locked.
    """
    _configure(connection)
    with context.begin_transaction():
        context.run_migrations()


_supplied_connection = config.attributes.get("connection")

if _supplied_connection is not None:
    run_migrations_with_connection(_supplied_connection)
elif context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
