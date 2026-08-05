"""Request/response models for the auth API."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.config import settings
from app.models.user import UserRole, UserStatus
from app.schemas.types import LanEmail

USERNAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$"


class RegisterRequest(BaseModel):
    username: str = Field(pattern=USERNAME_PATTERN)
    email: LanEmail
    password: str
    display_name: str | None = Field(default=None, max_length=128)

    @field_validator("password")
    @classmethod
    def _password_strength(cls, value: str) -> str:
        if len(value) < settings.min_password_length:
            raise ValueError(f"password must be at least {settings.min_password_length} characters")
        return value


class LoginRequest(BaseModel):
    # Accepts either the username or the email address.
    identifier: str
    password: str


class RefreshRequest(BaseModel):
    refresh_token: str


class TokenPair(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_at: datetime


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    username: str
    email: LanEmail
    display_name: str | None
    role: UserRole
    status: UserStatus
    created_at: datetime
    last_login_at: datetime | None


class RegisterResponse(BaseModel):
    user: UserOut
    # Auto-approved accounts (the first admin, or when approval is disabled) get
    # tokens immediately; pending accounts must wait for an admin.
    tokens: TokenPair | None = None
    message: str


class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str

    @field_validator("new_password")
    @classmethod
    def _password_strength(cls, value: str) -> str:
        if len(value) < settings.min_password_length:
            raise ValueError(f"password must be at least {settings.min_password_length} characters")
        return value


class AdminPasswordResetRequest(BaseModel):
    """LAN deployments have no email, so admins reset passwords directly (§3.1)."""

    new_password: str

    @field_validator("new_password")
    @classmethod
    def _password_strength(cls, value: str) -> str:
        if len(value) < settings.min_password_length:
            raise ValueError(f"password must be at least {settings.min_password_length} characters")
        return value


class UserUpdateRequest(BaseModel):
    role: UserRole | None = None
    status: UserStatus | None = None
