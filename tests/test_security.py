"""Unit tests for password hashing and JWT handling."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest

from app.config import settings
from app.core import security


def test_hash_password_is_salted_and_verifiable() -> None:
    first = security.hash_password("correct-horse-battery")
    second = security.hash_password("correct-horse-battery")

    assert first != second, "identical passwords must not produce identical hashes"
    assert security.verify_password("correct-horse-battery", first)
    assert security.verify_password("correct-horse-battery", second)


def test_verify_password_rejects_wrong_password_and_garbage_hash() -> None:
    stored = security.hash_password("correct-horse-battery")

    assert not security.verify_password("wrong-password", stored)
    assert not security.verify_password("anything", "not-a-real-hash")


def test_hash_token_is_stable_and_not_the_token() -> None:
    token = security.new_refresh_token()

    assert security.hash_token(token) == security.hash_token(token)
    assert token not in security.hash_token(token)
    assert len(security.hash_token(token)) == 64


def test_access_token_round_trip() -> None:
    user_id = uuid.uuid4()
    token, expires_at = security.create_access_token(user_id, role="admin")

    claims = security.decode_access_token(token)

    assert claims.subject == user_id
    assert claims.raw["role"] == "admin"
    assert expires_at > datetime.now(UTC)


def test_decode_rejects_tampered_signature() -> None:
    token, _ = security.create_access_token(uuid.uuid4(), role="user")
    header, payload, _ = token.split(".")
    forged = f"{header}.{payload}.deadbeef"

    with pytest.raises(security.TokenError):
        security.decode_access_token(forged)


def test_decode_rejects_expired_token() -> None:
    expired = jwt.encode(
        {
            "sub": str(uuid.uuid4()),
            "typ": "access",
            "role": "user",
            "exp": int((datetime.now(UTC) - timedelta(minutes=1)).timestamp()),
        },
        settings.secret_key,
        algorithm=settings.jwt_algorithm,
    )

    with pytest.raises(security.TokenError):
        security.decode_access_token(expired)


def test_decode_rejects_non_access_token_type() -> None:
    """A refresh-shaped JWT must not be usable as a bearer credential."""
    wrong_type = jwt.encode(
        {
            "sub": str(uuid.uuid4()),
            "typ": "refresh",
            "exp": int((datetime.now(UTC) + timedelta(minutes=5)).timestamp()),
        },
        settings.secret_key,
        algorithm=settings.jwt_algorithm,
    )

    with pytest.raises(security.TokenError):
        security.decode_access_token(wrong_type)


def test_decode_rejects_unsigned_alg_none_token() -> None:
    payload = {
        "sub": str(uuid.uuid4()),
        "typ": "access",
        "exp": int((datetime.now(UTC) + timedelta(minutes=5)).timestamp()),
    }
    unsigned = jwt.encode(payload, key="", algorithm="none")

    with pytest.raises(security.TokenError):
        security.decode_access_token(unsigned)
