"""Integration tests for repositories, branches and commits."""

from __future__ import annotations

import hashlib

import pytest
from httpx import AsyncClient

from tests.factories import make_docx, make_pptx, make_xlsx


async def create_repo(
    client: AsyncClient,
    headers: dict,
    *,
    name: str = "Q3 Report",
    filename: str = "Q3_Report.docx",
    data: bytes | None = None,
) -> dict:
    response = await client.post(
        "/api/repositories",
        headers=headers,
        files={"file": (filename, data if data is not None else make_docx(["First draft."]))},
        data={"name": name, "message": "Initial commit"},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def commit(
    client: AsyncClient,
    headers: dict,
    repo_id: str,
    data: bytes,
    *,
    message: str = "update",
    branch: str | None = None,
    expected_head_id: str | None = None,
) -> tuple[int, dict]:
    form: dict[str, str] = {"message": message}
    if branch is not None:
        form["branch"] = branch
    if expected_head_id is not None:
        form["expected_head_id"] = expected_head_id

    response = await client.post(
        f"/api/repositories/{repo_id}/commits",
        headers=headers,
        files={"file": ("doc.docx", data)},
        data=form,
    )
    return response.status_code, response.json() if response.content else {}


# ------------------------------------------------------------------- creation


async def test_creating_a_repository_seeds_main_with_an_initial_commit(
    client: AsyncClient, admin: dict
) -> None:
    data = make_docx(["First draft."])

    body = await create_repo(client, admin["headers"], data=data)

    assert body["repository"]["file_type"] == "docx"
    assert body["repository"]["default_branch"] == "main"
    assert body["branch"]["name"] == "main"
    assert body["branch"]["is_default"] is True
    assert body["branch"]["head_commit_id"] == body["commit"]["id"]
    assert body["commit"]["parent_ids"] == []
    assert body["commit"]["content_hash"] == hashlib.sha256(data).hexdigest()
    assert body["commit"]["size"] == len(data)


async def test_repositories_require_authentication(client: AsyncClient) -> None:
    assert (await client.get("/api/repositories")).status_code == 401


async def test_duplicate_repository_names_are_rejected_case_insensitively(
    client: AsyncClient, admin: dict
) -> None:
    await create_repo(client, admin["headers"], name="Budget")

    response = await client.post(
        "/api/repositories",
        headers=admin["headers"],
        files={"file": ("b.xlsx", make_xlsx())},
        data={"name": "budget"},
    )

    assert response.status_code == 409


async def test_upload_content_must_match_its_extension(client: AsyncClient, admin: dict) -> None:
    """A spreadsheet renamed to .docx would explode inside the diff engine later."""
    response = await client.post(
        "/api/repositories",
        headers=admin["headers"],
        files={"file": ("fake.docx", make_xlsx())},
        data={"name": "Impostor"},
    )

    assert response.status_code == 422
    assert ".xlsx document" in response.json()["detail"]


@pytest.mark.parametrize("filename", ["notes.txt", "archive.zip", "noextension"])
async def test_unsupported_file_types_are_rejected(
    client: AsyncClient, admin: dict, filename: str
) -> None:
    response = await client.post(
        "/api/repositories",
        headers=admin["headers"],
        files={"file": (filename, b"whatever")},
        data={"name": f"repo-{filename}"},
    )

    assert response.status_code == 422


async def test_empty_uploads_are_rejected(client: AsyncClient, admin: dict) -> None:
    response = await client.post(
        "/api/repositories",
        headers=admin["headers"],
        files={"file": ("empty.docx", b"")},
        data={"name": "Empty"},
    )

    assert response.status_code == 422


@pytest.mark.parametrize(
    ("filename", "builder", "expected"),
    [
        ("d.docx", make_docx, "docx"),
        ("s.xlsx", make_xlsx, "xlsx"),
        ("p.pptx", make_pptx, "pptx"),
    ],
)
async def test_all_ooxml_formats_can_be_stored(
    client: AsyncClient, admin: dict, filename: str, builder, expected: str
) -> None:
    body = await create_repo(
        client, admin["headers"], name=f"Repo {expected}", filename=filename, data=builder()
    )

    assert body["repository"]["file_type"] == expected


# -------------------------------------------------------------------- commits


async def test_committing_advances_the_branch_and_links_the_parent(
    client: AsyncClient, admin: dict
) -> None:
    repo = await create_repo(client, admin["headers"])
    repo_id = repo["repository"]["id"]
    first_commit_id = repo["commit"]["id"]

    code, body = await commit(
        client, admin["headers"], repo_id, make_docx(["Second draft."]), message="revise intro"
    )

    assert code == 200
    assert body["created"] is True
    assert body["commit"]["parent_ids"] == [first_commit_id]
    assert body["commit"]["message"] == "revise intro"
    assert body["branch"]["head_commit_id"] == body["commit"]["id"]


async def test_identical_content_does_not_create_an_empty_commit(
    client: AsyncClient, admin: dict
) -> None:
    """Editors autosave constantly; a history of no-op commits is noise."""
    data = make_docx(["Unchanged."])
    repo = await create_repo(client, admin["headers"], data=data)
    repo_id = repo["repository"]["id"]

    code, body = await commit(client, admin["headers"], repo_id, data)

    assert code == 200
    assert body["created"] is False
    assert body["commit"]["id"] == repo["commit"]["id"]

    history = await client.get(f"/api/repositories/{repo_id}/commits", headers=admin["headers"])
    assert len(history.json()) == 1


async def test_identical_content_across_repositories_shares_one_blob(
    client: AsyncClient, admin: dict
) -> None:
    data = make_docx(["Shared boilerplate."])

    first = await create_repo(client, admin["headers"], name="Repo A", data=data)
    second = await create_repo(client, admin["headers"], name="Repo B", data=data)

    assert first["commit"]["content_hash"] == second["commit"]["content_hash"]


async def test_history_is_returned_newest_first(client: AsyncClient, admin: dict) -> None:
    repo = await create_repo(client, admin["headers"])
    repo_id = repo["repository"]["id"]
    for index in range(1, 4):
        await commit(
            client,
            admin["headers"],
            repo_id,
            make_docx([f"Draft {index}."]),
            message=f"draft {index}",
        )

    history = await client.get(f"/api/repositories/{repo_id}/commits", headers=admin["headers"])

    messages = [c["message"] for c in history.json()]
    assert messages == ["draft 3", "draft 2", "draft 1", "Initial commit"]


# ------------------------------------------------------- optimistic concurrency


async def test_stale_expected_head_is_rejected_instead_of_overwriting(
    client: AsyncClient, admin: dict
) -> None:
    """Two users save from the same starting point; the second must not win silently."""
    repo = await create_repo(client, admin["headers"])
    repo_id = repo["repository"]["id"]
    shared_base = repo["commit"]["id"]

    first_code, _ = await commit(
        client,
        admin["headers"],
        repo_id,
        make_docx(["User one's edit."]),
        expected_head_id=shared_base,
    )
    assert first_code == 200

    second_code, second_body = await commit(
        client,
        admin["headers"],
        repo_id,
        make_docx(["User two's edit."]),
        expected_head_id=shared_base,
    )

    assert second_code == 409
    assert "moved on" in second_body["detail"]

    history = await client.get(f"/api/repositories/{repo_id}/commits", headers=admin["headers"])
    contents = [c["message"] for c in history.json()]
    assert contents.count("update") == 1, "the rejected save must not be in history"


async def test_commit_without_expected_head_is_allowed(client: AsyncClient, admin: dict) -> None:
    """Opting out of the concurrency check is deliberate, for simple single-user saves."""
    repo = await create_repo(client, admin["headers"])

    code, body = await commit(
        client, admin["headers"], repo["repository"]["id"], make_docx(["No check."])
    )

    assert code == 200
    assert body["created"] is True


# ------------------------------------------------------------------- branches


async def test_branching_forks_history_without_affecting_main(
    client: AsyncClient, admin: dict
) -> None:
    repo = await create_repo(client, admin["headers"])
    repo_id = repo["repository"]["id"]
    base_commit = repo["commit"]["id"]

    created = await client.post(
        f"/api/repositories/{repo_id}/branches",
        headers=admin["headers"],
        json={"name": "alice-edits"},
    )
    assert created.status_code == 201
    assert created.json()["head_commit_id"] == base_commit
    assert created.json()["is_default"] is False

    await commit(
        client,
        admin["headers"],
        repo_id,
        make_docx(["Alice's version."]),
        branch="alice-edits",
        message="alice work",
    )

    branches = (
        await client.get(f"/api/repositories/{repo_id}/branches", headers=admin["headers"])
    ).json()
    by_name = {b["name"]: b for b in branches}

    assert by_name["main"]["head_commit_id"] == base_commit, "main must not have moved"
    assert by_name["alice-edits"]["head_commit_id"] != base_commit


async def test_branch_from_an_older_commit(client: AsyncClient, admin: dict) -> None:
    repo = await create_repo(client, admin["headers"])
    repo_id = repo["repository"]["id"]
    root_commit = repo["commit"]["id"]
    await commit(client, admin["headers"], repo_id, make_docx(["Later work."]))

    created = await client.post(
        f"/api/repositories/{repo_id}/branches",
        headers=admin["headers"],
        json={"name": "from-root", "from_commit_id": root_commit},
    )

    assert created.status_code == 201
    assert created.json()["head_commit_id"] == root_commit


async def test_duplicate_branch_names_are_rejected(client: AsyncClient, admin: dict) -> None:
    repo = await create_repo(client, admin["headers"])
    repo_id = repo["repository"]["id"]
    await client.post(
        f"/api/repositories/{repo_id}/branches", headers=admin["headers"], json={"name": "dup"}
    )

    again = await client.post(
        f"/api/repositories/{repo_id}/branches", headers=admin["headers"], json={"name": "dup"}
    )

    assert again.status_code == 409


@pytest.mark.parametrize("name", ["has space", "-leading-dash", "../escape", "trailing/", "a..b"])
async def test_invalid_branch_names_are_rejected(
    client: AsyncClient, admin: dict, name: str
) -> None:
    repo = await create_repo(client, admin["headers"])

    response = await client.post(
        f"/api/repositories/{repo['repository']['id']}/branches",
        headers=admin["headers"],
        json={"name": name},
    )

    assert response.status_code == 422


async def test_the_default_branch_cannot_be_deleted(client: AsyncClient, admin: dict) -> None:
    repo = await create_repo(client, admin["headers"])
    repo_id = repo["repository"]["id"]

    response = await client.delete(
        f"/api/repositories/{repo_id}/branches/main", headers=admin["headers"]
    )

    assert response.status_code == 409


async def test_deleting_a_feature_branch(client: AsyncClient, admin: dict) -> None:
    repo = await create_repo(client, admin["headers"])
    repo_id = repo["repository"]["id"]
    await client.post(
        f"/api/repositories/{repo_id}/branches", headers=admin["headers"], json={"name": "scratch"}
    )

    deleted = await client.delete(
        f"/api/repositories/{repo_id}/branches/scratch", headers=admin["headers"]
    )

    assert deleted.status_code == 204
    branches = (
        await client.get(f"/api/repositories/{repo_id}/branches", headers=admin["headers"])
    ).json()
    assert [b["name"] for b in branches] == ["main"]


async def test_unknown_branch_is_404(client: AsyncClient, admin: dict) -> None:
    repo = await create_repo(client, admin["headers"])

    response = await client.get(
        f"/api/repositories/{repo['repository']['id']}/commits?branch=ghost",
        headers=admin["headers"],
    )

    assert response.status_code == 404


# -------------------------------------------------------------------- download


async def test_downloading_returns_the_exact_bytes_that_were_uploaded(
    client: AsyncClient, admin: dict
) -> None:
    data = make_docx(["Round trip me."])
    repo = await create_repo(client, admin["headers"], data=data)
    repo_id = repo["repository"]["id"]

    response = await client.get(f"/api/repositories/{repo_id}/content", headers=admin["headers"])

    assert response.status_code == 200
    assert response.content == data
    assert response.headers["x-content-hash"] == hashlib.sha256(data).hexdigest()
    assert "wordprocessingml" in response.headers["content-type"]


async def test_each_commit_remains_downloadable_after_later_edits(
    client: AsyncClient, admin: dict
) -> None:
    """History is only useful if old versions are actually retrievable."""
    original = make_docx(["Original text."])
    repo = await create_repo(client, admin["headers"], data=original)
    repo_id = repo["repository"]["id"]
    original_commit = repo["commit"]["id"]
    await commit(client, admin["headers"], repo_id, make_docx(["Replaced text."]))

    old = await client.get(
        f"/api/repositories/{repo_id}/commits/{original_commit}/content", headers=admin["headers"]
    )
    latest = await client.get(f"/api/repositories/{repo_id}/content", headers=admin["headers"])

    assert old.content == original
    assert latest.content != original


async def test_branch_content_is_isolated(client: AsyncClient, admin: dict) -> None:
    main_data = make_docx(["Main line."])
    repo = await create_repo(client, admin["headers"], data=main_data)
    repo_id = repo["repository"]["id"]
    await client.post(
        f"/api/repositories/{repo_id}/branches", headers=admin["headers"], json={"name": "bob"}
    )
    bob_data = make_docx(["Bob's line."])
    await commit(client, admin["headers"], repo_id, bob_data, branch="bob")

    on_main = await client.get(f"/api/repositories/{repo_id}/content", headers=admin["headers"])
    on_bob = await client.get(
        f"/api/repositories/{repo_id}/content?branch=bob", headers=admin["headers"]
    )

    assert on_main.content == main_data
    assert on_bob.content == bob_data


async def test_commit_from_another_repository_is_not_reachable(
    client: AsyncClient, admin: dict
) -> None:
    first = await create_repo(client, admin["headers"], name="One")
    second = await create_repo(client, admin["headers"], name="Two")

    response = await client.get(
        f"/api/repositories/{first['repository']['id']}/commits/{second['commit']['id']}",
        headers=admin["headers"],
    )

    assert response.status_code == 404


async def test_repository_detail_reports_branches_and_commit_count(
    client: AsyncClient, admin: dict
) -> None:
    repo = await create_repo(client, admin["headers"])
    repo_id = repo["repository"]["id"]
    await commit(client, admin["headers"], repo_id, make_docx(["Two."]))
    await client.post(
        f"/api/repositories/{repo_id}/branches", headers=admin["headers"], json={"name": "side"}
    )

    detail = (await client.get(f"/api/repositories/{repo_id}", headers=admin["headers"])).json()

    assert detail["commit_count"] == 2
    assert sorted(b["name"] for b in detail["branches"]) == ["main", "side"]
