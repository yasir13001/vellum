"""Integration tests: diffs attached to commits, and the diff endpoint."""

from __future__ import annotations

from httpx import AsyncClient

from tests.factories import make_docx, make_pdf
from tests.test_repositories_api import commit, create_repo


async def test_root_commit_has_no_diff(client: AsyncClient, admin: dict) -> None:
    """There is nothing to compare a first version against."""
    repo = await create_repo(client, admin["headers"])

    assert repo["commit"]["diff_summary"] is None


async def test_commit_stores_a_structural_diff_against_its_parent(
    client: AsyncClient, admin: dict
) -> None:
    repo = await create_repo(
        client, admin["headers"], data=make_docx(["Revenue grew 5%.", "Costs flat."])
    )

    _, body = await commit(
        client,
        admin["headers"],
        repo["repository"]["id"],
        make_docx(["Revenue grew 12%.", "Costs flat."]),
        message="update figure",
    )

    summary = body["commit"]["diff_summary"]
    assert summary["format"] == "docx"
    assert summary["summary"]["modified"] == 1
    assert summary["summary"]["unchanged"] == 1
    assert summary["changes"][0]["before"] == "Revenue grew 5%."
    assert summary["changes"][0]["after"] == "Revenue grew 12%."


async def test_diff_is_visible_in_history(client: AsyncClient, admin: dict) -> None:
    repo = await create_repo(client, admin["headers"], data=make_docx(["One."]))
    repo_id = repo["repository"]["id"]
    await commit(client, admin["headers"], repo_id, make_docx(["One.", "Two."]))

    history = (
        await client.get(f"/api/repositories/{repo_id}/commits", headers=admin["headers"])
    ).json()

    assert history[0]["diff_summary"]["summary"]["line"] == "+1"


async def test_diff_endpoint_compares_two_branches(client: AsyncClient, admin: dict) -> None:
    repo = await create_repo(client, admin["headers"], data=make_docx(["Shared intro."]))
    repo_id = repo["repository"]["id"]
    await client.post(
        f"/api/repositories/{repo_id}/branches", headers=admin["headers"], json={"name": "alice"}
    )
    await commit(
        client,
        admin["headers"],
        repo_id,
        make_docx(["Shared intro.", "Alice's addition."]),
        branch="alice",
    )

    response = await client.get(
        f"/api/repositories/{repo_id}/diff?base=main&other=alice", headers=admin["headers"]
    )

    assert response.status_code == 200
    body = response.json()
    assert body["summary"]["added"] == 1
    assert body["changes"][0]["after"] == "Alice's addition."


async def test_diff_endpoint_accepts_commit_ids(client: AsyncClient, admin: dict) -> None:
    repo = await create_repo(client, admin["headers"], data=make_docx(["Version one."]))
    repo_id = repo["repository"]["id"]
    root = repo["commit"]["id"]
    _, second = await commit(client, admin["headers"], repo_id, make_docx(["Version two."]))

    response = await client.get(
        f"/api/repositories/{repo_id}/diff?base={root}&other={second['commit']['id']}",
        headers=admin["headers"],
    )

    assert response.status_code == 200
    assert response.json()["summary"]["modified"] == 1


async def test_diff_direction_matters(client: AsyncClient, admin: dict) -> None:
    repo = await create_repo(client, admin["headers"], data=make_docx(["Just one."]))
    repo_id = repo["repository"]["id"]
    root = repo["commit"]["id"]
    _, second = await commit(
        client, admin["headers"], repo_id, make_docx(["Just one.", "And two."])
    )
    latest = second["commit"]["id"]

    forward = await client.get(
        f"/api/repositories/{repo_id}/diff?base={root}&other={latest}", headers=admin["headers"]
    )
    backward = await client.get(
        f"/api/repositories/{repo_id}/diff?base={latest}&other={root}", headers=admin["headers"]
    )

    assert forward.json()["summary"]["added"] == 1
    assert backward.json()["summary"]["removed"] == 1


async def test_diff_endpoint_rejects_unknown_revisions(client: AsyncClient, admin: dict) -> None:
    repo = await create_repo(client, admin["headers"])

    response = await client.get(
        f"/api/repositories/{repo['repository']['id']}/diff?base=main&other=nope",
        headers=admin["headers"],
    )

    assert response.status_code == 404


async def test_formats_without_a_diff_engine_still_commit(
    client: AsyncClient, admin: dict
) -> None:
    """A save must never fail because its diff cannot be computed yet."""
    repo = await create_repo(
        client, admin["headers"], name="Scan", filename="scan.pdf", data=make_pdf(1)
    )
    repo_id = repo["repository"]["id"]

    code, body = await commit(client, admin["headers"], repo_id, make_pdf(2), message="add page")

    assert code == 200
    assert body["created"] is True
    assert body["commit"]["diff_summary"] is None

    unsupported = await client.get(
        f"/api/repositories/{repo_id}/diff?base=main&other=main", headers=admin["headers"]
    )
    assert unsupported.status_code == 422
    assert "not implemented" in unsupported.json()["detail"]
