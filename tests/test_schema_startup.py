"""Bringing a database up to date on startup.

The interesting cases are not fresh installs. They are databases that already
hold work: created by an older release, never stamped by Alembic, and expected to
keep every row through the upgrade.

These drive the same entry point the application uses at startup, including the
async path — an earlier version ran Alembic through the async engine's greenlet
worker and deadlocked, which no test of the migration logic alone would catch.
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from app.schema import (
    adoption_revision,
    current_revision,
    run_migrations,
    sync_database_url,
    upgrade_to_head,
)


@pytest.fixture
def fresh_db(tmp_path: Path, monkeypatch):
    from app.config import settings as app_settings

    path = tmp_path / "startup.db"
    monkeypatch.setattr(
        app_settings, "database_url", f"sqlite+aiosqlite:///{path.as_posix()}"
    )
    return path


def head_revision() -> str:
    from alembic.script import ScriptDirectory

    from app.schema import alembic_config

    return ScriptDirectory.from_config(alembic_config()).get_current_head()


def test_a_new_database_is_migrated_to_head(fresh_db: Path) -> None:
    run_migrations()

    engine = create_engine(sync_database_url())
    with engine.connect() as connection:
        assert current_revision(connection) == head_revision()
    engine.dispose()

    tables = {
        row[0]
        for row in sqlite3.connect(fresh_db).execute(
            "select name from sqlite_master where type='table'"
        )
    }
    assert {"users", "repositories", "commits", "commit_entries"} <= tables


def test_migrating_twice_is_harmless(fresh_db: Path) -> None:
    run_migrations()
    run_migrations()

    engine = create_engine(sync_database_url())
    with engine.connect() as connection:
        assert current_revision(connection) == head_revision()
    engine.dispose()


async def test_startup_completes_rather_than_hanging(fresh_db: Path) -> None:
    """The deadlock this replaces produced a server that never finished starting.

    Driven through asyncio exactly as the application's lifespan does, with a
    timeout so a hang fails the test instead of stalling the suite.
    """
    async with asyncio.timeout(60):
        await asyncio.to_thread(run_migrations)

    engine = create_engine(sync_database_url())
    with engine.connect() as connection:
        assert current_revision(connection) == head_revision()
    engine.dispose()


def test_an_unstamped_database_is_adopted_and_upgraded(fresh_db: Path) -> None:
    """A database from before migrations were used must not be left behind."""
    run_migrations()

    # Reproduce the old shape: correct tables, no version stamp.
    raw = sqlite3.connect(fresh_db)
    raw.execute("drop table if exists commit_entries")
    raw.execute("drop table alembic_version")
    raw.commit()
    raw.close()

    engine = create_engine(sync_database_url())
    with engine.connect() as connection:
        assert current_revision(connection) is None
        assert adoption_revision(connection) is not None
    engine.dispose()

    run_migrations()

    engine = create_engine(sync_database_url())
    with engine.connect() as connection:
        assert current_revision(connection) == head_revision()
    engine.dispose()


def test_an_empty_database_has_nothing_to_adopt(fresh_db: Path) -> None:
    engine = create_engine(sync_database_url())
    with engine.connect() as connection:
        assert adoption_revision(connection) is None
    engine.dispose()


def test_an_unrecognised_schema_is_refused_rather_than_guessed(fresh_db: Path) -> None:
    """Stamping something untrue would run later migrations against the wrong shape."""
    engine = create_engine(sync_database_url())
    with engine.begin() as connection:
        connection.execute(text("create table somebody_elses_table (id integer)"))
    with engine.connect() as connection, pytest.raises(RuntimeError, match="does not recognise"):
        adoption_revision(connection)
    engine.dispose()


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        ("sqlite+aiosqlite:///./app.db", "sqlite:///./app.db"),
        ("postgresql+asyncpg://u:p@host/db", "postgresql://u:p@host/db"),
        ("sqlite:///./already-sync.db", "sqlite:///./already-sync.db"),
    ],
)
def test_the_async_driver_is_stripped_for_alembic(
    monkeypatch, configured: str, expected: str
) -> None:
    from app.config import settings as app_settings

    monkeypatch.setattr(app_settings, "database_url", configured)

    assert sync_database_url() == expected


def test_rows_survive_an_upgrade(fresh_db: Path) -> None:
    """The whole point: a database holding work keeps it."""
    run_migrations()
    engine = create_engine(sync_database_url())
    with engine.begin() as connection:
        connection.execute(
            text(
                "insert into users (id, username, email, password_hash, role, status, created_at)"
                " values ('abc', 'someone', 'a@b.local', 'x', 'admin', 'active', "
                "'2026-01-01 00:00:00')"
            )
        )

    with engine.begin() as connection:
        upgrade_to_head(connection)

    with engine.connect() as connection:
        count = connection.execute(text("select count(*) from users")).scalar_one()
    engine.dispose()
    assert count == 1
