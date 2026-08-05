"""Integration tests for the registration / login / session lifecycle."""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from tests.conftest import unique_credentials


async def test_health(client: AsyncClient) -> None:
    response = await client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


async def test_first_user_becomes_active_admin(client: AsyncClient) -> None:
    response = await client.post("/api/auth/register", json=unique_credentials("first"))

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["user"]["role"] == "admin"
    assert body["user"]["status"] == "active"
    assert body["tokens"]["access_token"]


async def test_second_user_is_pending_and_cannot_log_in(client: AsyncClient, admin: dict) -> None:
    creds = unique_credentials("second")

    registration = await client.post("/api/auth/register", json=creds)
    assert registration.status_code == 201
    assert registration.json()["user"]["status"] == "pending"
    assert registration.json()["tokens"] is None

    login = await client.post(
        "/api/auth/login", json={"identifier": creds["username"], "password": creds["password"]}
    )
    assert login.status_code == 403
    assert "approval" in login.json()["detail"]


async def test_duplicate_username_and_email_are_rejected(client: AsyncClient) -> None:
    creds = unique_credentials("dup")
    assert (await client.post("/api/auth/register", json=creds)).status_code == 201

    same_username = await client.post(
        "/api/auth/register", json={**creds, "email": "other@lan.test"}
    )
    assert same_username.status_code == 409

    same_email = await client.post("/api/auth/register", json={**creds, "username": "othername"})
    assert same_email.status_code == 409


@pytest.mark.parametrize(
    "payload",
    [
        {"username": "ab", "email": "a@lan.test", "password": "correct-horse"},  # too short
        {"username": "has space", "email": "b@lan.test", "password": "correct-horse"},
        {"username": "goodname", "email": "not-an-email", "password": "correct-horse"},
        {"username": "goodname", "email": "c@lan.test", "password": "short"},
    ],
)
async def test_registration_validation(client: AsyncClient, payload: dict) -> None:
    response = await client.post("/api/auth/register", json=payload)

    assert response.status_code == 422


@pytest.mark.parametrize(
    "email", ["bob@office.local", "admin@nas", "user@lan.test", "a.b+tag@intranet.internal"]
)
async def test_lan_only_email_domains_are_accepted(client: AsyncClient, email: str) -> None:
    """This server never sends mail, so non-routable LAN domains must be valid."""
    payload = {**unique_credentials("lan"), "email": email}

    response = await client.post("/api/auth/register", json=payload)

    assert response.status_code == 201, response.text


@pytest.mark.parametrize("email", ["no-at-sign", "two@@at.local", "@nolocal.local", "trailing@"])
async def test_malformed_emails_are_still_rejected(client: AsyncClient, email: str) -> None:
    payload = {**unique_credentials("bad"), "email": email}

    response = await client.post("/api/auth/register", json=payload)

    assert response.status_code == 422


async def test_login_by_username_or_email_and_case_insensitively(
    client: AsyncClient, admin: dict
) -> None:
    creds = admin["credentials"]

    for identifier in (creds["username"], creds["email"], creds["username"].upper()):
        response = await client.post(
            "/api/auth/login", json={"identifier": identifier, "password": creds["password"]}
        )
        assert response.status_code == 200, identifier
        assert response.json()["access_token"]


async def test_login_with_wrong_password_is_indistinguishable_from_unknown_user(
    client: AsyncClient, admin: dict
) -> None:
    wrong_password = await client.post(
        "/api/auth/login",
        json={"identifier": admin["credentials"]["username"], "password": "nope!!"},
    )
    unknown_user = await client.post(
        "/api/auth/login", json={"identifier": "ghost", "password": "nope!!"}
    )

    assert wrong_password.status_code == unknown_user.status_code == 401
    assert wrong_password.json()["detail"] == unknown_user.json()["detail"]


async def test_me_requires_a_valid_token(client: AsyncClient, admin: dict) -> None:
    assert (await client.get("/api/auth/me")).status_code == 401
    assert (
        await client.get("/api/auth/me", headers={"Authorization": "Bearer garbage"})
    ).status_code == 401

    response = await client.get("/api/auth/me", headers=admin["headers"])
    assert response.status_code == 200
    assert response.json()["username"] == admin["credentials"]["username"]


async def test_refresh_rotates_the_token(client: AsyncClient, admin: dict) -> None:
    original = admin["tokens"]["refresh_token"]

    first = await client.post("/api/auth/refresh", json={"refresh_token": original})
    assert first.status_code == 200
    rotated = first.json()["refresh_token"]
    assert rotated != original

    # The consumed token must not work a second time.
    replay = await client.post("/api/auth/refresh", json={"refresh_token": original})
    assert replay.status_code == 401

    replay_rotated = await client.post("/api/auth/refresh", json={"refresh_token": rotated})
    assert replay_rotated.status_code == 200


async def test_logout_revokes_the_refresh_token(client: AsyncClient, admin: dict) -> None:
    refresh_token = admin["tokens"]["refresh_token"]

    logout = await client.post("/api/auth/logout", json={"refresh_token": refresh_token})
    assert logout.status_code == 204

    replay = await client.post("/api/auth/refresh", json={"refresh_token": refresh_token})
    assert replay.status_code == 401


async def test_change_password_revokes_sessions_and_updates_login(
    client: AsyncClient, admin: dict
) -> None:
    creds = admin["credentials"]

    change = await client.post(
        "/api/auth/password",
        headers=admin["headers"],
        json={"current_password": creds["password"], "new_password": "brand-new-secret"},
    )
    assert change.status_code == 204

    stale = await client.post(
        "/api/auth/refresh", json={"refresh_token": admin["tokens"]["refresh_token"]}
    )
    assert stale.status_code == 401

    assert (
        await client.post(
            "/api/auth/login", json={"identifier": creds["username"], "password": creds["password"]}
        )
    ).status_code == 401
    assert (
        await client.post(
            "/api/auth/login",
            json={"identifier": creds["username"], "password": "brand-new-secret"},
        )
    ).status_code == 200


async def test_change_password_requires_the_current_one(client: AsyncClient, admin: dict) -> None:
    response = await client.post(
        "/api/auth/password",
        headers=admin["headers"],
        json={"current_password": "wrong", "new_password": "brand-new-secret"},
    )

    assert response.status_code == 401
