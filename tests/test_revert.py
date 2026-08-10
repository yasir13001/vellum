"""Reverting a document to an earlier commit.

A revert here restores old *contents* as a new commit; it never removes history.
That is the property most of these tests are really protecting.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from app.diffing import extract
from app.storage.filetypes import FileType
from tests.factories import make_docx
from tests.test_repositories_api import create_repo


async def commit(client: AsyncClient, admin: dict, repo_id: str, paragraphs, message: str):
    response = await client.post(
        f"/api/repositories/{repo_id}/commits",
        headers=admin["headers"],
        files={"file": ("doc.docx", make_docx(paragraphs))},
        data={"message": message},
    )
    assert response.status_code == 200, response.text
    return response.json()["commit"]


async def history(client: AsyncClient, admin: dict, repo_id: str) -> list[dict]:
    response = await client.get(
        f"/api/repositories/{repo_id}/commits", headers=admin["headers"]
    )
    assert response.status_code == 200
    return response.json()


async def content(client: AsyncClient, admin: dict, repo_id: str) -> list[str]:
    response = await client.get(
        f"/api/repositories/{repo_id}/content", headers=admin["headers"]
    )
    assert response.status_code == 200
    return [b.text for b in extract(response.content, FileType.docx).blocks]


async def three_versions(client: AsyncClient, admin: dict) -> tuple[str, list[dict]]:
    repo = await create_repo(client, admin["headers"], data=make_docx(["Version one."]))
    repo_id = repo["repository"]["id"]
    await commit(client, admin, repo_id, ["Version two."], "second")
    await commit(client, admin, repo_id, ["Version three."], "third")
    return repo_id, await history(client, admin, repo_id)


async def test_revert_restores_the_earlier_content(client: AsyncClient, admin: dict) -> None:
    repo_id, log = await three_versions(client, admin)
    first = log[-1]["id"]

    response = await client.post(
        f"/api/repositories/{repo_id}/revert",
        headers=admin["headers"],
        data={"commit": first},
    )

    assert response.status_code == 200, response.text
    assert await content(client, admin, repo_id) == ["Version one."]


async def test_revert_adds_a_commit_and_erases_nothing(
    client: AsyncClient, admin: dict
) -> None:
    """The whole point: the reverted-away work stays recoverable."""
    repo_id, log = await three_versions(client, admin)
    before = [c["id"] for c in log]

    await client.post(
        f"/api/repositories/{repo_id}/revert",
        headers=admin["headers"],
        data={"commit": log[-1]["id"]},
    )

    after = await history(client, admin, repo_id)
    assert len(after) == len(before) + 1
    assert [c["id"] for c in after[1:]] == before, "existing history must be untouched"


async def test_the_revert_commit_records_what_it_restored(
    client: AsyncClient, admin: dict
) -> None:
    repo_id, log = await three_versions(client, admin)
    first = log[-1]["id"]

    await client.post(
        f"/api/repositories/{repo_id}/revert", headers=admin["headers"], data={"commit": first}
    )

    newest = (await history(client, admin, repo_id))[0]
    assert newest["message"] == f"Revert to {first.replace('-', '')[:8]}"
    assert newest["author"]["username"] == admin["user"]["username"]


async def test_a_revert_can_itself_be_reverted(client: AsyncClient, admin: dict) -> None:
    """Undoing an undo has to work, or a mistaken revert is unrecoverable."""
    repo_id, log = await three_versions(client, admin)
    third = log[0]["id"]

    await client.post(
        f"/api/repositories/{repo_id}/revert",
        headers=admin["headers"],
        data={"commit": log[-1]["id"]},
    )
    assert await content(client, admin, repo_id) == ["Version one."]

    await client.post(
        f"/api/repositories/{repo_id}/revert", headers=admin["headers"], data={"commit": third}
    )

    assert await content(client, admin, repo_id) == ["Version three."]


async def test_a_custom_message_is_kept(client: AsyncClient, admin: dict) -> None:
    repo_id, log = await three_versions(client, admin)

    await client.post(
        f"/api/repositories/{repo_id}/revert",
        headers=admin["headers"],
        data={"commit": log[-1]["id"], "message": "Back out the pricing change"},
    )

    assert (await history(client, admin, repo_id))[0]["message"] == "Back out the pricing change"


# ------------------------------------------------------- referring to a commit


async def test_an_abbreviated_id_works(client: AsyncClient, admin: dict) -> None:
    """The history shows eight characters, so that is what people will type."""
    repo_id, log = await three_versions(client, admin)
    short = log[-1]["id"].replace("-", "")[:8]

    response = await client.post(
        f"/api/repositories/{repo_id}/revert", headers=admin["headers"], data={"commit": short}
    )

    assert response.status_code == 200, response.text
    assert await content(client, admin, repo_id) == ["Version one."]


async def test_an_id_is_accepted_in_any_case_and_with_or_without_dashes(
    client: AsyncClient, admin: dict
) -> None:
    repo_id, log = await three_versions(client, admin)
    target = log[-1]["id"]

    for form in (target.upper(), target.replace("-", ""), target.replace("-", "").upper()):
        response = await client.post(
            f"/api/repositories/{repo_id}/revert",
            headers=admin["headers"],
            data={"commit": form},
        )
        # Only the first succeeds; afterwards the content already matches.
        assert response.status_code in (200, 422), f"{form} -> {response.text}"
        assert await content(client, admin, repo_id) == ["Version one."]


async def test_an_unknown_id_is_reported_clearly(client: AsyncClient, admin: dict) -> None:
    repo_id, _ = await three_versions(client, admin)

    response = await client.post(
        f"/api/repositories/{repo_id}/revert",
        headers=admin["headers"],
        data={"commit": "deadbeef"},
    )

    assert response.status_code == 404
    assert "no commit in this document" in response.json()["detail"]


@pytest.mark.parametrize("reference", ["", "  ", "xyz", "12", "zzzzzzzz"])
async def test_nonsense_references_are_rejected(
    client: AsyncClient, admin: dict, reference: str
) -> None:
    repo_id, _ = await three_versions(client, admin)

    response = await client.post(
        f"/api/repositories/{repo_id}/revert",
        headers=admin["headers"],
        data={"commit": reference},
    )

    assert response.status_code == 422
    assert len(await history(client, admin, repo_id)) == 3, "nothing may be committed"


async def test_a_commit_from_another_document_cannot_be_used(
    client: AsyncClient, admin: dict
) -> None:
    """Otherwise one document's content could be dropped into another."""
    repo_id, _ = await three_versions(client, admin)
    other = await create_repo(
        client, admin["headers"], name="Other", data=make_docx(["Unrelated."])
    )
    foreign = other["commit"]["id"]

    response = await client.post(
        f"/api/repositories/{repo_id}/revert",
        headers=admin["headers"],
        data={"commit": foreign},
    )

    assert response.status_code == 404


async def test_reverting_to_the_current_version_is_refused_not_silent(
    client: AsyncClient, admin: dict
) -> None:
    """An empty commit would look like it worked while changing nothing."""
    repo_id, log = await three_versions(client, admin)

    response = await client.post(
        f"/api/repositories/{repo_id}/revert",
        headers=admin["headers"],
        data={"commit": log[0]["id"]},
    )

    assert response.status_code == 422
    assert "nothing to revert" in response.json()["detail"]
    assert len(await history(client, admin, repo_id)) == 3


# ---------------------------------------------------------------- branches


async def test_revert_applies_to_the_named_branch_only(
    client: AsyncClient, admin: dict
) -> None:
    repo_id, log = await three_versions(client, admin)
    await client.post(
        f"/api/repositories/{repo_id}/branches",
        headers=admin["headers"],
        json={"name": "draft"},
    )
    await client.post(
        f"/api/repositories/{repo_id}/commits",
        headers=admin["headers"],
        files={"file": ("doc.docx", make_docx(["Draft only."]))},
        data={"message": "on the draft branch", "branch": "draft"},
    )

    response = await client.post(
        f"/api/repositories/{repo_id}/revert",
        headers=admin["headers"],
        data={"commit": log[-1]["id"], "branch": "draft"},
    )
    assert response.status_code == 200, response.text

    draft = await client.get(
        f"/api/repositories/{repo_id}/content?branch=draft", headers=admin["headers"]
    )
    main = await client.get(
        f"/api/repositories/{repo_id}/content?branch=main", headers=admin["headers"]
    )
    assert [b.text for b in extract(draft.content, FileType.docx).blocks] == ["Version one."]
    assert [b.text for b in extract(main.content, FileType.docx).blocks] == ["Version three."]


async def test_revert_requires_authentication(client: AsyncClient, admin: dict) -> None:
    repo_id, log = await three_versions(client, admin)

    response = await client.post(
        f"/api/repositories/{repo_id}/revert", data={"commit": log[-1]["id"]}
    )

    assert response.status_code == 401
