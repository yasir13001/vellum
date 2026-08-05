"""Settings validation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.config import Settings


def test_short_secret_key_is_refused_at_startup() -> None:
    """A weak HS256 key must stop the server, not merely warn on every token."""
    with pytest.raises(ValidationError, match="at least 32 characters"):
        Settings(secret_key="too-short")


def test_generated_default_secret_key_is_strong_enough() -> None:
    assert len(Settings().secret_key) >= Settings.MIN_SECRET_KEY_LENGTH


def test_storage_dir_is_resolved_to_an_absolute_path(tmp_path) -> None:
    cfg = Settings(secret_key="x" * 32, storage_dir=tmp_path / "blobs")

    assert cfg.storage_dir.is_absolute()


def test_is_sqlite_reflects_the_database_url() -> None:
    key = "x" * 32

    assert Settings(secret_key=key, database_url="sqlite+aiosqlite:///./x.db").is_sqlite
    assert not Settings(
        secret_key=key, database_url="postgresql+asyncpg://u:p@host/db"
    ).is_sqlite
