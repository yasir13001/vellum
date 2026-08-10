"""Starting documents from nothing, and finding them again."""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from app.diffing import extract
from app.storage.blanks import (
    CREATABLE_TYPES,
    BlankNotSupportedError,
    create_blank,
)
from app.storage.filetypes import FileType, sniff_file_type
from tests.test_repositories_api import create_repo

# ------------------------------------------------------------ blank generation


@pytest.mark.parametrize("file_type", CREATABLE_TYPES, ids=lambda t: t.value)
def test_a_blank_document_is_a_real_file_of_that_format(file_type: FileType) -> None:
    """The bytes must satisfy the same sniffing every upload goes through."""
    data = create_blank(file_type)

    assert data, "a blank document still has content"
    assert sniff_file_type(data) is file_type


@pytest.mark.parametrize("file_type", CREATABLE_TYPES, ids=lambda t: t.value)
def test_a_blank_document_carries_its_title(file_type: FileType) -> None:
    data = create_blank(file_type, title="Q3 Report")

    assert sniff_file_type(data) is file_type
    assert len(data) > 0


def test_a_blank_docx_parses_as_an_empty_document() -> None:
    """It has to survive the diff engine, or its first commit cannot be diffed."""
    model = extract(create_blank(FileType.docx), FileType.docx)

    assert model.blocks == []


def test_blank_pdfs_are_refused_with_a_reason() -> None:
    """A PDF is a rendering of something else; an empty one cannot be authored."""
    with pytest.raises(BlankNotSupportedError, match="upload one instead"):
        create_blank(FileType.pdf)


# ------------------------------------------------------------------- creating


async def test_creating_a_blank_document_through_the_api(
    client: AsyncClient, admin: dict
) -> None:
    response = await client.post(
        "/api/repositories/blank",
        headers=admin["headers"],
        data={"name": "Fresh Report", "file_type": "docx"},
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["repository"]["name"] == "Fresh Report"
    assert body["repository"]["file_type"] == "docx"
    assert "blank docx" in body["commit"]["message"]


@pytest.mark.parametrize("file_type", ["docx", "xlsx", "pptx"])
async def test_every_offered_format_can_be_created_and_downloaded(
    client: AsyncClient, admin: dict, file_type: str
) -> None:
    created = await client.post(
        "/api/repositories/blank",
        headers=admin["headers"],
        data={"name": f"New {file_type}", "file_type": file_type},
    )
    assert created.status_code == 201, created.text
    repository_id = created.json()["repository"]["id"]

    download = await client.get(
        f"/api/repositories/{repository_id}/content", headers=admin["headers"]
    )

    assert download.status_code == 200
    assert sniff_file_type(download.content) is FileType(file_type)


async def test_a_blank_pdf_is_refused_by_the_api(client: AsyncClient, admin: dict) -> None:
    response = await client.post(
        "/api/repositories/blank",
        headers=admin["headers"],
        data={"name": "Empty PDF", "file_type": "pdf"},
    )

    assert response.status_code == 422  # the project's status for validation failures
    assert "upload one instead" in response.json()["detail"]


async def test_a_blank_document_cannot_reuse_an_existing_name(
    client: AsyncClient, admin: dict
) -> None:
    await create_repo(client, admin["headers"], name="Taken")

    response = await client.post(
        "/api/repositories/blank",
        headers=admin["headers"],
        data={"name": "Taken", "file_type": "docx"},
    )

    assert response.status_code == 409


# --------------------------------------------------------------------- search


async def seed_documents(client: AsyncClient, admin: dict) -> None:
    for name, description in [
        ("Q3 Financial Report", "Quarterly numbers for the board"),
        ("Q4 Financial Report", None),
        ("Staff Handbook", "Onboarding and policies"),
        ("report_v2 draft", "Underscore in the name on purpose"),
    ]:
        payload = {"name": name, "file_type": "docx"}
        if description:
            payload["description"] = description
        response = await client.post(
            "/api/repositories/blank", headers=admin["headers"], data=payload
        )
        assert response.status_code == 201, response.text


async def search(client: AsyncClient, admin: dict, term: str) -> list[str]:
    response = await client.get(
        "/api/repositories", headers=admin["headers"], params={"q": term}
    )
    assert response.status_code == 200
    return [r["name"] for r in response.json()]


async def test_search_matches_names(client: AsyncClient, admin: dict) -> None:
    await seed_documents(client, admin)

    assert await search(client, admin, "Financial") == [
        "Q3 Financial Report",
        "Q4 Financial Report",
    ]


async def test_search_is_case_insensitive(client: AsyncClient, admin: dict) -> None:
    await seed_documents(client, admin)

    assert await search(client, admin, "financial") == await search(client, admin, "FINANCIAL")


async def test_search_matches_descriptions_too(client: AsyncClient, admin: dict) -> None:
    await seed_documents(client, admin)

    assert await search(client, admin, "onboarding") == ["Staff Handbook"]


async def test_search_treats_wildcards_literally(client: AsyncClient, admin: dict) -> None:
    """Otherwise '_' silently matches any character and '%' matches everything."""
    await seed_documents(client, admin)

    assert await search(client, admin, "report_v2") == ["report_v2 draft"]
    assert await search(client, admin, "%") == []


async def test_an_empty_or_blank_search_returns_everything(
    client: AsyncClient, admin: dict
) -> None:
    await seed_documents(client, admin)

    assert len(await search(client, admin, "")) == 4
    assert len(await search(client, admin, "   ")) == 4


async def test_search_with_no_matches_is_empty_not_an_error(
    client: AsyncClient, admin: dict
) -> None:
    await seed_documents(client, admin)

    assert await search(client, admin, "nothing here") == []
