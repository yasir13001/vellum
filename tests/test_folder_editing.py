"""Creating a folder from nothing, and changing what is in one.

Uploading a folder covers the case where the files already exist. These cover
the other half: starting a folder before there is anything to put in it, and
adding, replacing or removing files afterwards.
"""

from __future__ import annotations

import re

import pytest
from httpx import AsyncClient

from tests.factories import make_docx, make_png, make_xlsx


async def sign_in(client: AsyncClient) -> None:
    await client.post(
        "/register",
        data={
            "username": "folder_editor",
            "email": "folder@office.local",
            "password": "correct-horse-battery",
            "display_name": "Folder Editor",
        },
        follow_redirects=True,
    )


def flash(response) -> str:
    match = re.search(r"flash flash-\w+[^>]*>\s*([^<]+)", response.text)
    return match.group(1).strip() if match else ""


async def new_folder(client: AsyncClient, name: str, **overrides) -> str:
    payload = {"name": name, "file_type": "docx", "first_file": "Untitled", **overrides}
    response = await client.post(
        "/repositories/folder/blank", data=payload, follow_redirects=True
    )
    assert "/repositories/" in str(response.url), flash(response)
    return str(response.url).split("/repositories/")[1].split("?")[0]


async def latest_commit_url(client: AsyncClient, repository_id: str) -> str:
    """The page that shows a commit's diff, which is where the detail lives."""
    commits = (
        await client.get(
            f"/api/repositories/{repository_id}/commits",
            headers={"Authorization": f"Bearer {client.cookies.get('access_token')}"},
        )
    ).json()
    return f"/repositories/{repository_id}/commits/{commits[0]['id']}"


async def files_in(client: AsyncClient, repository_id: str, token: str) -> list[str]:
    commits = (
        await client.get(
            f"/api/repositories/{repository_id}/commits",
            headers={"Authorization": f"Bearer {token}"},
        )
    ).json()
    detail = (
        await client.get(
            f"/api/repositories/{repository_id}/commits/{commits[0]['id']}",
            headers={"Authorization": f"Bearer {token}"},
        )
    ).json()
    return sorted(entry["path"] for entry in detail["files"])


# ------------------------------------------------------- starting a folder


async def test_a_new_folder_starts_with_one_blank_file(client: AsyncClient) -> None:
    """An empty commit has nothing to restore or diff, so a folder is never empty."""
    await sign_in(client)

    response = await client.post(
        "/repositories/folder/blank",
        data={"name": "Q3 Pack", "file_type": "docx", "first_file": "Agenda"},
        follow_redirects=True,
    )

    assert "Folder created" in flash(response)
    assert "Agenda.docx" in response.text


async def test_the_first_file_gets_the_chosen_extension(client: AsyncClient) -> None:
    await sign_in(client)

    response = await client.post(
        "/repositories/folder/blank",
        data={"name": "Numbers", "file_type": "xlsx", "first_file": "Budget"},
        follow_redirects=True,
    )

    assert "Budget.xlsx" in response.text
    assert "Budget.xlsx.xlsx" not in response.text, "an extension must not be doubled"


async def test_an_extension_the_user_typed_is_kept(client: AsyncClient) -> None:
    await sign_in(client)

    response = await client.post(
        "/repositories/folder/blank",
        data={"name": "Typed", "file_type": "docx", "first_file": "Notes.docx"},
        follow_redirects=True,
    )

    assert "Notes.docx" in response.text
    assert "Notes.docx.docx" not in response.text


async def test_a_folder_with_no_first_file_name_still_works(client: AsyncClient) -> None:
    await sign_in(client)

    response = await client.post(
        "/repositories/folder/blank",
        data={"name": "Unnamed", "file_type": "docx", "first_file": "   "},
        follow_redirects=True,
    )

    assert "Folder created" in flash(response)
    assert "Untitled.docx" in response.text


async def test_a_blank_pdf_folder_is_refused(client: AsyncClient) -> None:
    """A PDF is a rendering of something else; there is no blank one to author."""
    await sign_in(client)

    response = await client.post(
        "/repositories/folder/blank",
        data={"name": "Scans", "file_type": "pdf", "first_file": "Scan"},
        follow_redirects=True,
    )

    assert "Folder created" not in flash(response)


# ------------------------------------------------------ changing the contents


async def test_files_can_be_added_to_an_existing_folder(client: AsyncClient) -> None:
    await sign_in(client)
    repository_id = await new_folder(client, "Growing")

    response = await client.post(
        f"/repositories/{repository_id}/files",
        data={"branch": "main"},
        files=[
            ("files", ("costs.xlsx", make_xlsx(), "application/octet-stream")),
            ("files", ("logo.png", make_png(), "application/octet-stream")),
        ],
        follow_redirects=True,
    )

    assert "Added 2 file(s)" in flash(response)
    assert "costs.xlsx" in response.text
    assert "logo.png" in response.text


async def test_a_blank_file_can_be_added_into_a_subfolder(client: AsyncClient) -> None:
    await sign_in(client)
    repository_id = await new_folder(client, "Nested")

    response = await client.post(
        f"/repositories/{repository_id}/files/blank",
        data={"branch": "main", "path": "notes/agenda", "file_type": "docx"},
        follow_redirects=True,
    )

    assert "File added" in flash(response)
    assert "notes/" in response.text
    assert "agenda.docx" in response.text


async def test_adding_a_file_that_already_exists_is_refused(client: AsyncClient) -> None:
    """Replacing real work with an empty document would destroy it silently."""
    await sign_in(client)
    repository_id = await new_folder(client, "Clash", first_file="Agenda")

    response = await client.post(
        f"/repositories/{repository_id}/files/blank",
        data={"branch": "main", "path": "Agenda.docx", "file_type": "docx"},
        follow_redirects=True,
    )

    assert "already in this folder" in flash(response)


async def test_uploading_the_same_path_replaces_it_and_keeps_the_old_version(
    client: AsyncClient,
) -> None:
    await sign_in(client)
    repository_id = await new_folder(client, "Replacing")
    token = client.cookies.get("access_token")

    await client.post(
        f"/repositories/{repository_id}/files",
        data={"branch": "main"},
        files=[("files", ("report.docx", make_docx(["First."]), "application/octet-stream"))],
        follow_redirects=True,
    )
    await client.post(
        f"/repositories/{repository_id}/files",
        data={"branch": "main"},
        files=[("files", ("report.docx", make_docx(["Second."]), "application/octet-stream"))],
        follow_redirects=True,
    )

    commits = (
        await client.get(
            f"/api/repositories/{repository_id}/commits",
            headers={"Authorization": f"Bearer {token}"},
        )
    ).json()
    assert len(commits) == 3, "initial, first upload, replacement"
    assert await files_in(client, repository_id, token) == ["Untitled.docx", "report.docx"]


async def test_removing_a_file_leaves_it_in_history(client: AsyncClient) -> None:
    """A removal is a new commit, not an erasure."""
    await sign_in(client)
    repository_id = await new_folder(client, "Shrinking")
    token = client.cookies.get("access_token")
    await client.post(
        f"/repositories/{repository_id}/files",
        data={"branch": "main"},
        files=[("files", ("costs.xlsx", make_xlsx(), "application/octet-stream"))],
        follow_redirects=True,
    )

    response = await client.post(
        f"/repositories/{repository_id}/files/remove",
        data={"branch": "main", "path": "costs.xlsx"},
        follow_redirects=True,
    )

    assert "Earlier versions still have it" in flash(response)
    assert await files_in(client, repository_id, token) == ["Untitled.docx"]

    commits = (
        await client.get(
            f"/api/repositories/{repository_id}/commits",
            headers={"Authorization": f"Bearer {token}"},
        )
    ).json()
    previous = (
        await client.get(
            f"/api/repositories/{repository_id}/commits/{commits[1]['id']}",
            headers={"Authorization": f"Bearer {token}"},
        )
    ).json()
    assert "costs.xlsx" in [entry["path"] for entry in previous["files"]]


async def test_removing_the_last_file_is_refused(client: AsyncClient) -> None:
    """A folder with no files has no content to restore."""
    await sign_in(client)
    repository_id = await new_folder(client, "Lastone")

    response = await client.post(
        f"/repositories/{repository_id}/files/remove",
        data={"branch": "main", "path": "Untitled.docx"},
        follow_redirects=True,
    )

    assert "Earlier versions still have it" not in flash(response)


async def test_unsupported_files_are_skipped_not_fatal(client: AsyncClient) -> None:
    await sign_in(client)
    repository_id = await new_folder(client, "Mixed")

    response = await client.post(
        f"/repositories/{repository_id}/files",
        data={"branch": "main"},
        files=[
            ("files", ("notes.txt", b"plain text", "text/plain")),
            ("files", ("real.docx", make_docx(["Kept."]), "application/octet-stream")),
        ],
        follow_redirects=True,
    )

    assert "Added 1 file(s)" in flash(response)
    assert "Skipped 1" in flash(response)


async def test_adding_files_to_a_single_document_repository_is_refused(
    client: AsyncClient,
) -> None:
    await sign_in(client)
    created = await client.post(
        "/repositories",
        files={"file": ("Solo.docx", make_docx(["Alone."]))},
        data={"name": "Solo"},
        follow_redirects=True,
    )
    repository_id = str(created.url).split("/repositories/")[1].split("?")[0]

    response = await client.post(
        f"/repositories/{repository_id}/files/blank",
        data={"branch": "main", "path": "extra", "file_type": "docx"},
        follow_redirects=True,
    )

    assert "single document" in flash(response)


async def test_a_folder_page_does_not_offer_the_single_document_commit_form(
    client: AsyncClient,
) -> None:
    """Reported as "the Commit button does nothing".

    The form rendered accept=".{file_type}", and a folder has no single format,
    so the attribute came out as "." — an input no file could satisfy. The
    button was live, the picker simply had nothing it would take. A folder's
    equivalent is Add files, which commits per path.
    """
    await sign_in(client)
    repository_id = await new_folder(client, "No Commit Form")

    page = await client.get(f"/repositories/{repository_id}")

    assert 'accept="."' not in page.text, "an accept attribute nothing can match"
    assert "Save a new version" not in page.text
    assert "Add files" in page.text, "the folder equivalent must be offered instead"


async def test_a_document_page_still_offers_it(client: AsyncClient) -> None:
    await sign_in(client)
    created = await client.post(
        "/repositories",
        files={"file": ("Single.docx", make_docx(["One file."]))},
        data={"name": "Single Doc"},
        follow_redirects=True,
    )
    repository_id = str(created.url).split("/repositories/")[1].split("?")[0]

    page = await client.get(f"/repositories/{repository_id}")

    assert "Save a new version" in page.text
    assert 'accept=".docx"' in page.text


async def test_committing_a_single_file_to_a_folder_is_refused_clearly(
    client: AsyncClient,
) -> None:
    """Reachable only by a hand-made request, but it must not fail obscurely."""
    await sign_in(client)
    repository_id = await new_folder(client, "Direct Post")

    response = await client.post(
        f"/repositories/{repository_id}/commits",
        data={"branch": "main", "message": "by hand"},
        files={"file": ("sneaky.docx", make_docx(["Bypass."]))},
        follow_redirects=True,
    )

    assert "use Add files" in flash(response)


@pytest.mark.parametrize(
    ("label", "path"),
    [("up", "../escape"), ("abs", "/absolute"), ("reserved", "CON"), ("illegal", "a<b")],
)
async def test_bad_paths_are_refused_when_adding(
    client: AsyncClient, label: str, path: str
) -> None:
    await sign_in(client)
    repository_id = await new_folder(client, f"Bad path {label}")

    response = await client.post(
        f"/repositories/{repository_id}/files/blank",
        data={"branch": "main", "path": path, "file_type": "docx"},
        follow_redirects=True,
    )

    assert "File added" not in flash(response)


# ------------------------------------- what a real working folder actually holds

# Word writes an owner-lock file beside any document that is open. It carries a
# .docx extension and a few bytes of binary, so it passes the extension check and
# then fails content validation.
WORD_LOCK_FILE = b"\x50\x00\x00\x00Yasir Khan" + b"\x00" * 40


async def test_a_word_lock_file_does_not_fail_the_whole_folder(
    client: AsyncClient,
) -> None:
    """The reported fault.

    Uploading a folder that had a document open in Word failed outright with
    "file content is not a recognised docx file", naming a file the user never
    chose and never saw.
    """
    await sign_in(client)

    response = await client.post(
        "/repositories/folder",
        data={"name": "Real Working Folder"},
        files=[
            ("files", ("Work/report.docx", make_docx(["Real."]), "application/octet-stream")),
            ("files", ("Work/~$report.docx", WORD_LOCK_FILE, "application/octet-stream")),
            ("files", ("Work/images/logo.png", make_png(), "image/png")),
        ],
        follow_redirects=True,
    )

    assert "Folder created with 2 file(s)" in flash(response)
    assert "not a recognised" not in flash(response)
    assert "report.docx" in response.text
    assert "logo.png" in response.text
    # Housekeeping junk is dropped silently: the user never put it there, and
    # listing it would bury anything genuinely skipped.
    assert "~$" not in flash(response)


async def test_a_renamed_file_is_skipped_and_named(client: AsyncClient) -> None:
    """A .docx that is not really a document is the user's problem to know about."""
    await sign_in(client)

    response = await client.post(
        "/repositories/folder",
        data={"name": "Mislabelled"},
        files=[
            ("files", ("Pack/real.docx", make_docx(["Real."]), "application/octet-stream")),
            ("files", ("Pack/fake.docx", b"just some text", "application/octet-stream")),
        ],
        follow_redirects=True,
    )

    assert "Folder created with 1 file(s)" in flash(response)
    assert "fake.docx" in flash(response), "a file the user chose must be named"


async def test_os_junk_is_dropped_without_comment(client: AsyncClient) -> None:
    await sign_in(client)

    response = await client.post(
        "/repositories/folder",
        data={"name": "With Junk"},
        files=[
            ("files", ("P/report.docx", make_docx(["Real."]), "application/octet-stream")),
            ("files", ("P/.DS_Store", b"\x00\x01junk", "application/octet-stream")),
            ("files", ("P/Thumbs.db", b"\xd0\xcf\x11\xe0", "application/octet-stream")),
            ("files", ("P/.git/config", b"[core]", "application/octet-stream")),
        ],
        follow_redirects=True,
    )

    assert "Folder created with 1 file(s)" in flash(response)
    assert "Skipped" not in flash(response)


async def test_a_folder_of_only_lock_files_says_so(client: AsyncClient) -> None:
    await sign_in(client)

    response = await client.post(
        "/repositories/folder",
        data={"name": "Nothing Usable"},
        files=[
            ("files", ("P/broken.docx", b"not a document", "application/octet-stream")),
        ],
        follow_redirects=True,
    )

    assert "Folder created" not in flash(response)
    assert "broken.docx" in flash(response)


async def test_a_single_document_upload_still_fails_loudly(client: AsyncClient) -> None:
    """Skipping is right for a folder and wrong for one deliberately chosen file."""
    await sign_in(client)

    response = await client.post(
        "/repositories",
        files={"file": ("mislabelled.docx", b"not a document")},
        data={"name": "Deliberate"},
        follow_redirects=True,
    )

    assert "not a recognised docx file" in flash(response)


# ------------------------------------------------- what the history page shows


async def test_a_folder_commit_shows_the_diff_of_the_file_that_changed(
    client: AsyncClient,
) -> None:
    """The reported fault.

    Editing a file in a folder produced a commit whose diffstat said "~1" while
    the detail underneath claimed "No content changes" - a folder diff has no
    top-level `changes` key, so it fell through the document branch of the
    template and reported the opposite of what had happened.
    """
    await sign_in(client)
    repository_id = await new_folder(client, "Diffing")
    for text in ("Original terms.", "Original terms, revised."):
        await client.post(
            f"/repositories/{repository_id}/files",
            data={"branch": "main"},
            files=[
                ("files", ("report.docx", make_docx([text]), "application/octet-stream"))
            ],
            follow_redirects=True,
        )

    page = await client.get(await latest_commit_url(client, repository_id))

    assert "No content changes" not in page.text
    assert "report.docx" in page.text
    assert "revised" in page.text, "the file's own word diff must reach the page"


async def test_a_changed_image_says_so_without_inventing_a_diff(
    client: AsyncClient,
) -> None:
    """There is no honest structural diff for a PNG; say so rather than nothing."""
    await sign_in(client)
    repository_id = await new_folder(client, "Images")
    for extra in (b"", b"\x00"):
        await client.post(
            f"/repositories/{repository_id}/files",
            data={"branch": "main"},
            files=[("files", ("logo.png", make_png() + extra, "image/png"))],
            follow_redirects=True,
        )

    page = await client.get(await latest_commit_url(client, repository_id))

    assert "logo.png" in page.text
    assert "no structural diff" in page.text
