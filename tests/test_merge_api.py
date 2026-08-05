"""Integration tests for the merge workflow.

These exercise the full §6 cycle the brief asks for: branch, edit on both sides,
merge, hit a conflict, resolve it, and verify the merged document.
"""

from __future__ import annotations

from httpx import AsyncClient

from tests.factories import make_docx, make_pdf
from tests.test_repositories_api import commit, create_repo


async def setup_branches(
    client: AsyncClient,
    headers: dict,
    *,
    base: list[str],
    main_edit: list[str] | None = None,
    branch_edit: list[str] | None = None,
    branch: str = "alice",
) -> str:
    """Create a repo, branch it, and optionally commit a divergent edit to each side."""
    repo = await create_repo(client, headers, data=make_docx(base))
    repo_id = repo["repository"]["id"]

    created = await client.post(
        f"/api/repositories/{repo_id}/branches", headers=headers, json={"name": branch}
    )
    assert created.status_code == 201

    if branch_edit is not None:
        await commit(
            client, headers, repo_id, make_docx(branch_edit), branch=branch, message="branch work"
        )
    if main_edit is not None:
        await commit(client, headers, repo_id, make_docx(main_edit), message="main work")

    return repo_id


async def start(client: AsyncClient, headers: dict, repo_id: str, source: str, target: str):
    return await client.post(
        f"/api/repositories/{repo_id}/merges",
        headers=headers,
        json={"source": source, "target": target},
    )


async def download(client: AsyncClient, headers: dict, repo_id: str, branch: str) -> bytes:
    response = await client.get(
        f"/api/repositories/{repo_id}/content?branch={branch}", headers=headers
    )
    assert response.status_code == 200
    return response.content


def paragraphs(data: bytes) -> list[str]:
    from app.diffing import extract
    from app.storage.filetypes import FileType

    return [b.text for b in extract(data, FileType.docx).blocks]


# ---------------------------------------------------------------- fast-forward


async def test_merging_a_branch_into_an_untouched_main_fast_forwards(
    client: AsyncClient, admin: dict
) -> None:
    """No merge commit when the target never moved — history stays readable."""
    repo_id = await setup_branches(
        client,
        admin["headers"],
        base=["Original."],
        branch_edit=["Original.", "Alice's addition."],
    )

    analysis = await start(client, admin["headers"], repo_id, "alice", "main")
    assert analysis.status_code == 201
    assert analysis.json()["fast_forward"] is True
    assert analysis.json()["conflicts"] == []

    completed = await client.post(
        f"/api/repositories/{repo_id}/merges/{analysis.json()['id']}/complete",
        headers=admin["headers"],
        json={},
    )

    assert completed.status_code == 200
    assert completed.json()["merge_commit_id"] is None
    assert paragraphs(await download(client, admin["headers"], repo_id, "main")) == [
        "Original.",
        "Alice's addition.",
    ]


async def test_merging_a_branch_that_is_already_contained_is_rejected(
    client: AsyncClient, admin: dict
) -> None:
    repo_id = await setup_branches(client, admin["headers"], base=["Same."])

    response = await start(client, admin["headers"], repo_id, "alice", "main")

    assert response.status_code == 409
    assert "already contains" in response.json()["detail"]


async def test_a_branch_cannot_be_merged_into_itself(client: AsyncClient, admin: dict) -> None:
    repo_id = await setup_branches(client, admin["headers"], base=["Same."])

    response = await start(client, admin["headers"], repo_id, "main", "main")

    assert response.status_code == 422


# ------------------------------------------------------------- clean auto-merge


async def test_non_overlapping_edits_merge_automatically(
    client: AsyncClient, admin: dict
) -> None:
    """The payoff case: both branches' work survives without human intervention."""
    repo_id = await setup_branches(
        client,
        admin["headers"],
        base=["Intro.", "Body.", "Conclusion."],
        branch_edit=["Intro by Alice.", "Body.", "Conclusion."],
        main_edit=["Intro.", "Body.", "Conclusion by Bob."],
    )

    analysis = await start(client, admin["headers"], repo_id, "alice", "main")
    assert analysis.status_code == 201
    assert analysis.json()["status"] == "clean"
    assert analysis.json()["conflicts"] == []

    completed = await client.post(
        f"/api/repositories/{repo_id}/merges/{analysis.json()['id']}/complete",
        headers=admin["headers"],
        json={},
    )

    assert completed.status_code == 200
    assert completed.json()["merge_commit_id"] is not None
    assert paragraphs(await download(client, admin["headers"], repo_id, "main")) == [
        "Intro by Alice.",
        "Body.",
        "Conclusion by Bob.",
    ]


async def test_merge_commit_records_both_parents_target_first(
    client: AsyncClient, admin: dict
) -> None:
    repo_id = await setup_branches(
        client,
        admin["headers"],
        base=["A.", "B."],
        branch_edit=["A edited.", "B."],
        main_edit=["A.", "B edited."],
    )
    analysis = await start(client, admin["headers"], repo_id, "alice", "main")
    merge = analysis.json()

    completed = await client.post(
        f"/api/repositories/{repo_id}/merges/{merge['id']}/complete",
        headers=admin["headers"],
        json={},
    )
    commit_id = completed.json()["merge_commit_id"]

    detail = (
        await client.get(
            f"/api/repositories/{repo_id}/commits/{commit_id}", headers=admin["headers"]
        )
    ).json()

    assert detail["is_merge"] is True
    assert detail["parent_ids"] == [merge["target_commit_id"], merge["source_commit_id"]]


async def test_merge_appears_in_history_with_both_sides(
    client: AsyncClient, admin: dict
) -> None:
    repo_id = await setup_branches(
        client,
        admin["headers"],
        base=["A.", "B."],
        branch_edit=["A edited.", "B."],
        main_edit=["A.", "B edited."],
    )
    analysis = await start(client, admin["headers"], repo_id, "alice", "main")
    await client.post(
        f"/api/repositories/{repo_id}/merges/{analysis.json()['id']}/complete",
        headers=admin["headers"],
        json={},
    )

    history = (
        await client.get(f"/api/repositories/{repo_id}/commits", headers=admin["headers"])
    ).json()

    messages = [c["message"] for c in history]
    assert messages[0].startswith("Merge branch 'alice'")
    assert "branch work" in messages
    assert "main work" in messages


# ------------------------------------------------------- conflicts and resolution


async def test_overlapping_edits_are_reported_as_a_conflict_not_merged(
    client: AsyncClient, admin: dict
) -> None:
    """The core safety property, end to end: nobody's edit is silently dropped."""
    repo_id = await setup_branches(
        client,
        admin["headers"],
        base=["Revenue grew by 5%."],
        branch_edit=["Revenue grew by 12%."],
        main_edit=["Revenue grew by 9%."],
    )

    analysis = await start(client, admin["headers"], repo_id, "alice", "main")

    assert analysis.status_code == 201
    body = analysis.json()
    assert body["status"] == "conflicted"
    conflict = body["conflicts"][0]
    assert conflict["kind"] == "both_modified"
    assert conflict["base"] == "Revenue grew by 5%."
    assert conflict["ours"] == "Revenue grew by 9%."  # target branch
    assert conflict["theirs"] == "Revenue grew by 12%."  # source branch


async def test_completing_a_conflicted_merge_is_refused(
    client: AsyncClient, admin: dict
) -> None:
    repo_id = await setup_branches(
        client,
        admin["headers"],
        base=["Contested."],
        branch_edit=["Alice's version."],
        main_edit=["Bob's version."],
    )
    analysis = await start(client, admin["headers"], repo_id, "alice", "main")

    completed = await client.post(
        f"/api/repositories/{repo_id}/merges/{analysis.json()['id']}/complete",
        headers=admin["headers"],
        json={},
    )

    assert completed.status_code == 409
    assert "must be resolved" in completed.json()["detail"]
    # The target branch must be untouched by the failed attempt.
    assert paragraphs(await download(client, admin["headers"], repo_id, "main")) == [
        "Bob's version."
    ]


async def test_resolving_a_conflict_then_completing(client: AsyncClient, admin: dict) -> None:
    repo_id = await setup_branches(
        client,
        admin["headers"],
        base=["Contested."],
        branch_edit=["Alice's version."],
        main_edit=["Bob's version."],
    )
    analysis = await start(client, admin["headers"], repo_id, "alice", "main")
    merge_id = analysis.json()["id"]
    conflict_id = analysis.json()["conflicts"][0]["id"]

    resolved = await client.post(
        f"/api/repositories/{repo_id}/merges/{merge_id}/resolve",
        headers=admin["headers"],
        json={"resolutions": {conflict_id: {"choice": "theirs"}}},
    )
    assert resolved.status_code == 200
    assert resolved.json()["status"] == "clean"

    completed = await client.post(
        f"/api/repositories/{repo_id}/merges/{merge_id}/complete",
        headers=admin["headers"],
        json={"message": "resolve the revenue figure"},
    )

    assert completed.status_code == 200
    assert paragraphs(await download(client, admin["headers"], repo_id, "main")) == [
        "Alice's version."
    ]


async def test_manual_resolution_text_reaches_the_merged_document(
    client: AsyncClient, admin: dict
) -> None:
    """Neither branch has to lose: a reviewer can write a combined line."""
    repo_id = await setup_branches(
        client,
        admin["headers"],
        base=["Revenue grew."],
        branch_edit=["Revenue grew by 12%."],
        main_edit=["Revenue grew steadily."],
    )
    analysis = await start(client, admin["headers"], repo_id, "alice", "main")
    merge_id = analysis.json()["id"]
    conflict_id = analysis.json()["conflicts"][0]["id"]

    await client.post(
        f"/api/repositories/{repo_id}/merges/{merge_id}/resolve",
        headers=admin["headers"],
        json={
            "resolutions": {
                conflict_id: {"choice": "manual", "text": "Revenue grew steadily, by 12%."}
            }
        },
    )
    await client.post(
        f"/api/repositories/{repo_id}/merges/{merge_id}/complete", headers=admin["headers"], json={}
    )

    assert paragraphs(await download(client, admin["headers"], repo_id, "main")) == [
        "Revenue grew steadily, by 12%."
    ]


async def test_partial_resolution_leaves_the_merge_conflicted(
    client: AsyncClient, admin: dict
) -> None:
    repo_id = await setup_branches(
        client,
        admin["headers"],
        base=["First contested.", "Second contested."],
        branch_edit=["Alice one.", "Alice two."],
        main_edit=["Bob one.", "Bob two."],
    )
    analysis = await start(client, admin["headers"], repo_id, "alice", "main")
    merge_id = analysis.json()["id"]
    conflicts = analysis.json()["conflicts"]
    assert len(conflicts) == 2

    partial = await client.post(
        f"/api/repositories/{repo_id}/merges/{merge_id}/resolve",
        headers=admin["headers"],
        json={"resolutions": {conflicts[0]["id"]: {"choice": "ours"}}},
    )

    assert partial.json()["status"] == "conflicted"
    still_blocked = await client.post(
        f"/api/repositories/{repo_id}/merges/{merge_id}/complete",
        headers=admin["headers"],
        json={},
    )
    assert still_blocked.status_code == 409


async def test_unknown_conflict_id_is_rejected(client: AsyncClient, admin: dict) -> None:
    repo_id = await setup_branches(
        client,
        admin["headers"],
        base=["Contested."],
        branch_edit=["Alice."],
        main_edit=["Bob."],
    )
    analysis = await start(client, admin["headers"], repo_id, "alice", "main")

    response = await client.post(
        f"/api/repositories/{repo_id}/merges/{analysis.json()['id']}/resolve",
        headers=admin["headers"],
        json={"resolutions": {"nonexistent": {"choice": "ours"}}},
    )

    assert response.status_code == 404


async def test_manual_resolution_without_text_is_rejected(
    client: AsyncClient, admin: dict
) -> None:
    repo_id = await setup_branches(
        client,
        admin["headers"],
        base=["Contested."],
        branch_edit=["Alice."],
        main_edit=["Bob."],
    )
    analysis = await start(client, admin["headers"], repo_id, "alice", "main")

    response = await client.post(
        f"/api/repositories/{repo_id}/merges/{analysis.json()['id']}/resolve",
        headers=admin["headers"],
        json={"resolutions": {analysis.json()["conflicts"][0]["id"]: {"choice": "manual"}}},
    )

    assert response.status_code == 422


# ------------------------------------------------------------------ staleness


async def test_a_merge_analysed_before_a_new_commit_refuses_to_complete(
    client: AsyncClient, admin: dict
) -> None:
    """Completing must not merge against a version nobody reviewed."""
    repo_id = await setup_branches(
        client,
        admin["headers"],
        base=["A.", "B."],
        branch_edit=["A edited.", "B."],
        main_edit=["A.", "B edited."],
    )
    analysis = await start(client, admin["headers"], repo_id, "alice", "main")
    assert analysis.json()["status"] == "clean"

    await commit(
        client,
        admin["headers"],
        repo_id,
        make_docx(["A.", "B edited.", "C added after analysis."]),
        message="late change",
    )

    completed = await client.post(
        f"/api/repositories/{repo_id}/merges/{analysis.json()['id']}/complete",
        headers=admin["headers"],
        json={},
    )

    assert completed.status_code == 409
    assert "has new commits" in completed.json()["detail"]


# -------------------------------------------------------------------- lifecycle


async def test_abandoning_a_merge_blocks_completion(client: AsyncClient, admin: dict) -> None:
    repo_id = await setup_branches(
        client,
        admin["headers"],
        base=["Contested."],
        branch_edit=["Alice."],
        main_edit=["Bob."],
    )
    analysis = await start(client, admin["headers"], repo_id, "alice", "main")
    merge_id = analysis.json()["id"]

    abandoned = await client.post(
        f"/api/repositories/{repo_id}/merges/{merge_id}/abandon", headers=admin["headers"]
    )
    assert abandoned.json()["status"] == "abandoned"

    completed = await client.post(
        f"/api/repositories/{repo_id}/merges/{merge_id}/complete", headers=admin["headers"], json={}
    )
    assert completed.status_code == 422


async def test_a_completed_merge_cannot_be_completed_twice(
    client: AsyncClient, admin: dict
) -> None:
    repo_id = await setup_branches(
        client,
        admin["headers"],
        base=["A.", "B."],
        branch_edit=["A edited.", "B."],
        main_edit=["A.", "B edited."],
    )
    analysis = await start(client, admin["headers"], repo_id, "alice", "main")
    merge_id = analysis.json()["id"]
    await client.post(
        f"/api/repositories/{repo_id}/merges/{merge_id}/complete", headers=admin["headers"], json={}
    )

    again = await client.post(
        f"/api/repositories/{repo_id}/merges/{merge_id}/complete", headers=admin["headers"], json={}
    )

    assert again.status_code == 422


async def test_merges_are_listed_for_a_repository(client: AsyncClient, admin: dict) -> None:
    repo_id = await setup_branches(
        client,
        admin["headers"],
        base=["A."],
        branch_edit=["A edited."],
        main_edit=["A changed differently."],
    )
    await start(client, admin["headers"], repo_id, "alice", "main")

    listed = await client.get(f"/api/repositories/{repo_id}/merges", headers=admin["headers"])

    assert listed.status_code == 200
    assert len(listed.json()) == 1
    assert listed.json()[0]["source_branch"] == "alice"


async def test_merges_require_authentication(client: AsyncClient, admin: dict) -> None:
    repo_id = await setup_branches(client, admin["headers"], base=["A."])

    assert (await client.get(f"/api/repositories/{repo_id}/merges")).status_code == 401


async def test_formats_without_a_merge_engine_are_refused_clearly(
    client: AsyncClient, admin: dict
) -> None:
    repo = await create_repo(
        client, admin["headers"], name="Scan", filename="scan.pdf", data=make_pdf(1)
    )
    repo_id = repo["repository"]["id"]
    await client.post(
        f"/api/repositories/{repo_id}/branches", headers=admin["headers"], json={"name": "alice"}
    )
    await commit(client, admin["headers"], repo_id, make_pdf(2), branch="alice")
    await commit(client, admin["headers"], repo_id, make_pdf(3))

    response = await start(client, admin["headers"], repo_id, "alice", "main")

    assert response.status_code == 422
    assert "not implemented" in response.json()["detail"]
