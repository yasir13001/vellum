"""Shared pytest fixtures.

Settings are read into a module-level singleton at import time, so the test
environment is configured *before* any ``app.*`` module is imported. Per-test
isolation then comes from a fresh SQLite file plus a ``get_session`` dependency
override, rather than from re-patching the settings object everywhere.
"""

from __future__ import annotations

import os
import tempfile
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

_TEST_ROOT = Path(tempfile.mkdtemp(prefix="collaborator-tests-"))
# Ignore any .env in the working tree. A developer's local configuration must
# not change what the suite asserts — otherwise tests pass on one machine and
# fail on another for reasons nothing in the repository explains.
os.environ["COLLAB_ENV_FILE"] = str(_TEST_ROOT / "no-such.env")
os.environ["COLLAB_SECRET_KEY"] = "test-secret-key-not-for-production"
os.environ["COLLAB_STORAGE_DIR"] = str(_TEST_ROOT / "storage")
os.environ["COLLAB_DATABASE_URL"] = f"sqlite+aiosqlite:///{(_TEST_ROOT / 'unused.db').as_posix()}"
# Argon2 is deliberately slow, which would dominate the runtime of a suite that
# registers and logs in constantly. Cost is irrelevant to the behaviour under
# test, so it is turned down here and only here.
os.environ["COLLAB_ARGON2_TIME_COST"] = "1"
os.environ["COLLAB_ARGON2_MEMORY_COST_KIB"] = "8"
os.environ["COLLAB_ARGON2_PARALLELISM"] = "1"

from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker  # noqa: E402

from app.config import settings as app_settings  # noqa: E402
from app.db import build_engine, get_session  # noqa: E402
from app.models import Base  # noqa: E402


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The shared settings object, pointed at this test's temp directories.

    Attributes are patched in place because every module holds a reference to
    this same instance.
    """
    monkeypatch.setattr(app_settings, "storage_dir", tmp_path / "storage")
    monkeypatch.setattr(
        app_settings, "database_url", f"sqlite+aiosqlite:///{(tmp_path / 'test.db').as_posix()}"
    )
    app_settings.storage_dir.mkdir(parents=True, exist_ok=True)
    return app_settings


@pytest.fixture
async def engine(settings) -> AsyncIterator:
    eng = build_engine(settings)
    async with eng.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


@pytest.fixture
def session_factory(engine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


@pytest.fixture
async def db(session_factory) -> AsyncIterator[AsyncSession]:
    async with session_factory() as session:
        yield session


@pytest.fixture
async def client(session_factory) -> AsyncIterator[AsyncClient]:
    from app.main import create_app

    application = create_app()

    async def _override_session() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            try:
                yield session
            except Exception:
                await session.rollback()
                raise

    application.dependency_overrides[get_session] = _override_session

    # ASGITransport does not run lifespan, which is what we want: schema creation
    # and storage setup are the fixtures' job here.
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://testserver"
    ) as http_client:
        yield http_client


def unique_credentials(prefix: str = "user") -> dict[str, str]:
    suffix = uuid.uuid4().hex[:8]
    return {
        "username": f"{prefix}_{suffix}",
        "email": f"{prefix}_{suffix}@lan.test",
        "password": "correct-horse-battery",
    }


@pytest.fixture
async def admin(client: AsyncClient) -> dict:
    """Register the first account, which is auto-promoted to an active admin."""
    creds = unique_credentials("admin")
    response = await client.post("/api/auth/register", json=creds)
    assert response.status_code == 201, response.text
    body = response.json()
    return {
        "credentials": creds,
        "user": body["user"],
        "tokens": body["tokens"],
        "headers": {"Authorization": f"Bearer {body['tokens']['access_token']}"},
    }
