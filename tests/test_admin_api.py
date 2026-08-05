"""Integration tests for admin user management."""

from __future__ import annotations

from httpx import AsyncClient

from tests.conftest import unique_credentials


async def _register_pending(client: AsyncClient, prefix: str = "member") -> tuple[dict, dict]:
    creds = unique_credentials(prefix)
    response = await client.post("/api/auth/register", json=creds)
    assert response.status_code == 201
    return creds, response.json()["user"]


async def test_admin_endpoints_reject_non_admins(client: AsyncClient, admin: dict) -> None:
    creds, user = await _register_pending(client)
    await client.post(f"/api/admin/users/{user['id']}/approve", headers=admin["headers"])

    login = await client.post(
        "/api/auth/login", json={"identifier": creds["username"], "password": creds["password"]}
    )
    member_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    assert (await client.get("/api/admin/users", headers=member_headers)).status_code == 403
    assert (await client.get("/api/admin/users")).status_code == 401


async def test_approve_lets_a_pending_user_log_in(client: AsyncClient, admin: dict) -> None:
    creds, user = await _register_pending(client)

    approve = await client.post(f"/api/admin/users/{user['id']}/approve", headers=admin["headers"])
    assert approve.status_code == 200
    assert approve.json()["status"] == "active"

    login = await client.post(
        "/api/auth/login", json={"identifier": creds["username"], "password": creds["password"]}
    )
    assert login.status_code == 200


async def test_list_users_filters_by_status(client: AsyncClient, admin: dict) -> None:
    await _register_pending(client, "pending_one")

    everyone = await client.get("/api/admin/users", headers=admin["headers"])
    pending = await client.get("/api/admin/users?status=pending", headers=admin["headers"])

    assert len(everyone.json()) == 2
    assert [u["status"] for u in pending.json()] == ["pending"]


async def test_disabling_a_user_revokes_their_access_immediately(
    client: AsyncClient, admin: dict
) -> None:
    creds, user = await _register_pending(client)
    await client.post(f"/api/admin/users/{user['id']}/approve", headers=admin["headers"])
    login = await client.post(
        "/api/auth/login", json={"identifier": creds["username"], "password": creds["password"]}
    )
    tokens = login.json()
    member_headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    assert (await client.get("/api/auth/me", headers=member_headers)).status_code == 200

    disable = await client.patch(
        f"/api/admin/users/{user['id']}", headers=admin["headers"], json={"status": "disabled"}
    )
    assert disable.status_code == 200

    # The still-unexpired access token must stop working, and so must the refresh
    # token — 401 rather than 403 because disabling revokes the session, so the
    # token is rejected before the account status is ever consulted.
    assert (await client.get("/api/auth/me", headers=member_headers)).status_code == 403
    assert (
        await client.post("/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    ).status_code == 401


async def test_admin_cannot_demote_or_disable_themselves(client: AsyncClient, admin: dict) -> None:
    admin_id = admin["user"]["id"]

    demote = await client.patch(
        f"/api/admin/users/{admin_id}", headers=admin["headers"], json={"role": "user"}
    )
    disable = await client.patch(
        f"/api/admin/users/{admin_id}", headers=admin["headers"], json={"status": "disabled"}
    )

    assert demote.status_code == 400
    assert disable.status_code == 400


async def test_admin_password_reset_replaces_password_and_kills_sessions(
    client: AsyncClient, admin: dict
) -> None:
    creds, user = await _register_pending(client)
    await client.post(f"/api/admin/users/{user['id']}/approve", headers=admin["headers"])
    tokens = (
        await client.post(
            "/api/auth/login", json={"identifier": creds["username"], "password": creds["password"]}
        )
    ).json()

    reset = await client.post(
        f"/api/admin/users/{user['id']}/password",
        headers=admin["headers"],
        json={"new_password": "admin-issued-secret"},
    )
    assert reset.status_code == 204

    assert (
        await client.post("/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    ).status_code == 401
    assert (
        await client.post(
            "/api/auth/login", json={"identifier": creds["username"], "password": creds["password"]}
        )
    ).status_code == 401
    assert (
        await client.post(
            "/api/auth/login",
            json={"identifier": creds["username"], "password": "admin-issued-secret"},
        )
    ).status_code == 200


async def test_promoting_a_second_admin_then_demoting_the_first_is_allowed(
    client: AsyncClient, admin: dict
) -> None:
    creds, user = await _register_pending(client, "second_admin")
    await client.patch(
        f"/api/admin/users/{user['id']}",
        headers=admin["headers"],
        json={"role": "admin", "status": "active"},
    )

    new_admin_tokens = (
        await client.post(
            "/api/auth/login", json={"identifier": creds["username"], "password": creds["password"]}
        )
    ).json()
    new_admin_headers = {"Authorization": f"Bearer {new_admin_tokens['access_token']}"}

    demote_original = await client.patch(
        f"/api/admin/users/{admin['user']['id']}", headers=new_admin_headers, json={"role": "user"}
    )

    assert demote_original.status_code == 200
    assert demote_original.json()["role"] == "user"


async def test_revoke_sessions_endpoint(client: AsyncClient, admin: dict) -> None:
    creds, user = await _register_pending(client)
    await client.post(f"/api/admin/users/{user['id']}/approve", headers=admin["headers"])
    tokens = (
        await client.post(
            "/api/auth/login", json={"identifier": creds["username"], "password": creds["password"]}
        )
    ).json()

    revoke = await client.post(
        f"/api/admin/users/{user['id']}/sessions/revoke", headers=admin["headers"]
    )

    assert revoke.status_code == 204
    assert (
        await client.post("/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    ).status_code == 401


async def test_unknown_user_id_is_404(client: AsyncClient, admin: dict) -> None:
    missing = "00000000-0000-0000-0000-000000000000"

    response = await client.patch(
        f"/api/admin/users/{missing}", headers=admin["headers"], json={"status": "active"}
    )

    assert response.status_code == 404
