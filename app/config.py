"""Application settings.

Everything is overridable via environment variables (or a local ``.env``) so the
same build runs as a Windows service, a Linux systemd unit, or a container.
"""

from __future__ import annotations

import secrets
from functools import lru_cache
from pathlib import Path
from typing import ClassVar

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Repository root (…/Collaborator), used to anchor relative default paths so the
# server behaves the same regardless of the working directory it was started in.
BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="COLLAB_",
        extra="ignore",
    )

    app_name: str = "Collaborator"
    debug: bool = False

    # sqlite+aiosqlite:///./collaborator.db for a single-PC pilot;
    # postgresql+asyncpg://user:pass@host/db once it outgrows that.
    database_url: str = f"sqlite+aiosqlite:///{(BASE_DIR / 'collaborator.db').as_posix()}"

    # Content-addressed blob store; one file per SHA-256, sharded two levels deep.
    storage_dir: Path = BASE_DIR / "storage"

    # A generated key means tokens are invalidated on restart, which is fine for
    # development but must be pinned via COLLAB_SECRET_KEY for a real deployment.
    secret_key: str = Field(default_factory=lambda: secrets.token_urlsafe(48))
    jwt_algorithm: str = "HS256"
    access_token_ttl_minutes: int = 30
    refresh_token_ttl_days: int = 14

    # First account to register becomes admin; afterwards new accounts land in
    # `pending` and need an admin to approve them (LAN abuse guard, §3.1).
    require_admin_approval: bool = True

    min_password_length: int = 8

    # Argon2id cost. The defaults are argon2-cffi's own recommended parameters;
    # they are exposed because the right cost depends on the server hardware, and
    # because the test suite would otherwise spend most of its time hashing.
    # Never lower these on a real deployment.
    argon2_time_cost: int = 3
    argon2_memory_cost_kib: int = 65536
    argon2_parallelism: int = 4

    # Upload ceiling per document version. Office files are rarely this big; the
    # limit exists so one user cannot fill the server's disk in a single request.
    max_upload_mb: int = 100

    # HS256 keys shorter than the 256-bit hash output weaken every token issued
    # (RFC 7518 §3.2). Refuse to start rather than warn on each signature.
    MIN_SECRET_KEY_LENGTH: ClassVar[int] = 32

    @field_validator("storage_dir")
    @classmethod
    def _resolve_storage_dir(cls, value: Path) -> Path:
        return Path(value).expanduser().resolve()

    @field_validator("secret_key")
    @classmethod
    def _secret_key_is_long_enough(cls, value: str) -> str:
        if len(value) < cls.MIN_SECRET_KEY_LENGTH:
            raise ValueError(
                f"COLLAB_SECRET_KEY must be at least {cls.MIN_SECRET_KEY_LENGTH} characters; "
                "generate one with: python -c \"import secrets; print(secrets.token_urlsafe(48))\""
            )
        return value

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @property
    def blob_dir(self) -> Path:
        return self.storage_dir / "blobs"


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
