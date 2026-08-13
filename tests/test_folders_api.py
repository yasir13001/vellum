"""Creating and using a folder repository through the web surface."""

from __future__ import annotations

from httpx import AsyncClient

from tests.factories import make_docx, make_pdf, make_xlsx

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
)


def folder_files(prefix: str = "Q3 Pack") -> list[tuple[str, tuple[str, bytes]]]:
    """Shaped the way a browser folder picker posts: paths in the filename."""
    return [
        ("files", (f"{prefix}/report.docx", make_docx(["Original report."]))),
        ("files", (f"{prefix}/data/costs.xlsx", make_xlsx())),
        ("files", (f"{prefix}/assets/logo.png", PNG)),
    ]


async def create_folder(client: AsyncClient, admin: dict, **extra):
    client.cookies.set("access_token", admin["tokens"]["access_token"])
    return await client.post(
        "/repositories/folder", files=folder_files(), data=extra, follow_redirects=True
    )


async def test_a_folder_upload_creates_one_repository(client: AsyncClient, admin: dict) -> None:
    response = await create_folder(client, admin)

    assert response.status_code == 200
    assert "Folder created with 3 file(s)" in response.text
    # Every file listed, with its folder shown.
    assert "report.docx" in response.text
    assert "costs.xlsx" in response.text
    assert "logo.png" in response.text
    assert "data/" in response.text


async def test_the_picked_folder_becomes_the_name(client: AsyncClient, admin: dict) -> None:
    """Q3 Pack/report.docx should not become Q3 Pack/Q3 Pack/report.docx."""
    response = await create_folder(client, admin)

    assert "Q3 Pack" in response.text
    assert "Q3 Pack/report.docx" not in response.text


async def test_unsupported_files_are_skipped_not_fatal(client: AsyncClient, admin: dict) -> None:
    """Real folders contain .DS_Store and thumbs.db; refusing them all is unusable."""
    client.cookies.set("access_token", admin["tokens"]["access_token"])

    response = await client.post(
        "/repositories/folder",
        files=[
            ("files", ("Pack/report.docx", make_docx(["Keep me."]))),
            ("files", ("Pack/.DS_Store", b"\x00\x01junk")),
            ("files", ("Pack/notes.txt", b"some notes")),
        ],
        data={"name": "Mixed Pack"},
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "Folder created with 1 file(s)" in response.text
    # Only the file the user might care about is named. .DS_Store was never
    # chosen by anyone, and listing it would bury the one that matters.
    assert "Skipped 1" in response.text
    assert "notes.txt" in response.text, "the report must say what was left out"
    assert ".DS_Store" not in response.text


async def test_a_folder_of_nothing_supported_is_refused(client: AsyncClient, admin: dict) -> None:
    client.cookies.set("access_token", admin["tokens"]["access_token"])

    response = await client.post(
        "/repositories/folder",
        files=[("files", ("Pack/notes.txt", b"notes")), ("files", ("Pack/a.bin", b"\x00"))],
        data={"name": "Empty Pack"},
        follow_redirects=True,
    )

    assert "None of those files can be versioned" in response.text


async def test_each_file_can_be_downloaded_on_its_own(client: AsyncClient, admin: dict) -> None:
    await create_folder(client, admin)
    listing = await client.get("/api/repositories", headers=admin["headers"])
    repository_id = listing.json()[0]["id"]

    xlsx = await client.get(
        f"/api/repositories/{repository_id}/content?path=data/costs.xlsx",
        headers=admin["headers"],
    )
    png = await client.get(
        f"/api/repositories/{repository_id}/content?path=assets/logo.png",
        headers=admin["headers"],
    )

    assert xlsx.status_code == 200
    assert xlsx.content[:4] == b"PK\x03\x04"
    assert "costs.xlsx" in xlsx.headers["content-disposition"]
    assert png.content == PNG
    assert png.headers["content-type"] == "image/png"


async def test_downloading_a_folder_without_a_path_says_what_to_do(
    client: AsyncClient, admin: dict
) -> None:
    await create_folder(client, admin)
    repository_id = (await client.get("/api/repositories", headers=admin["headers"])).json()[0][
        "id"
    ]

    response = await client.get(
        f"/api/repositories/{repository_id}/content", headers=admin["headers"]
    )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "?path=" in detail, "the error must name the parameter to add"
    assert "report.docx" in detail, "and give a real example from this folder"


async def test_asking_for_a_file_that_is_not_there(client: AsyncClient, admin: dict) -> None:
    await create_folder(client, admin)
    repository_id = (await client.get("/api/repositories", headers=admin["headers"])).json()[0][
        "id"
    ]

    response = await client.get(
        f"/api/repositories/{repository_id}/content?path=nowhere.docx", headers=admin["headers"]
    )

    assert response.status_code == 404


async def test_a_traversal_path_is_refused_at_the_download(
    client: AsyncClient, admin: dict
) -> None:
    await create_folder(client, admin)
    repository_id = (await client.get("/api/repositories", headers=admin["headers"])).json()[0][
        "id"
    ]

    response = await client.get(
        f"/api/repositories/{repository_id}/content?path=../../secret.docx",
        headers=admin["headers"],
    )

    assert response.status_code == 422


async def test_the_listing_marks_folders(client: AsyncClient, admin: dict) -> None:
    await create_folder(client, admin)
    client.cookies.set("access_token", admin["tokens"]["access_token"])

    page = await client.get("/repositories")

    assert "tag-folder" in page.text
    assert "3 file(s)" in page.text


async def test_a_document_repository_is_unaffected(client: AsyncClient, admin: dict) -> None:
    """The single-document path must keep working exactly as before."""
    client.cookies.set("access_token", admin["tokens"]["access_token"])
    await client.post(
        "/repositories",
        files={"file": ("Solo.docx", make_docx(["Solo."]))},
        data={"name": "Solo Doc"},
        follow_redirects=True,
    )
    repository_id = (await client.get("/api/repositories", headers=admin["headers"])).json()[0][
        "id"
    ]

    page = await client.get(f"/repositories/{repository_id}")
    download = await client.get(
        f"/api/repositories/{repository_id}/content", headers=admin["headers"]
    )

    assert "Edit in browser" in page.text
    assert "tag-folder" not in page.text
    assert download.status_code == 200
    assert download.content[:4] == b"PK\x03\x04"


async def test_a_pdf_in_a_folder_has_no_edit_button(client: AsyncClient, admin: dict) -> None:
    """Collabora opens PDFs read-only, so offering Edit would mislead."""
    client.cookies.set("access_token", admin["tokens"]["access_token"])
    await client.post(
        "/repositories/folder",
        files=[
            ("files", ("Pack/scan.pdf", make_pdf())),
            ("files", ("Pack/report.docx", make_docx(["Text."]))),
        ],
        data={"name": "Scan Pack"},
        follow_redirects=True,
    )
    repository_id = (await client.get("/api/repositories", headers=admin["headers"])).json()[0][
        "id"
    ]

    page = await client.get(f"/repositories/{repository_id}")

    rows = page.text.split("<tr>")
    pdf_row = next(row for row in rows if "scan.pdf" in row)
    docx_row = next(row for row in rows if "report.docx" in row)
    assert "/edit?" not in pdf_row, "a PDF opens read-only, so Edit would mislead"
    assert "/content?" in pdf_row, "but it must still be downloadable"
    assert "/edit?" in docx_row


async def test_too_many_files_is_refused_with_the_limit(client: AsyncClient, admin: dict) -> None:
    from app.config import settings

    client.cookies.set("access_token", admin["tokens"]["access_token"])
    many = [
        ("files", (f"Pack/file{i}.docx", make_docx([f"Doc {i}."])))
        for i in range(settings.max_folder_files + 1)
    ]

    response = await client.post(
        "/repositories/folder", files=many, data={"name": "Huge"}, follow_redirects=True
    )

    assert f"the limit is {settings.max_folder_files}" in response.text
