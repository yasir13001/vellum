"""Repositories that hold a folder of files under one history."""

from __future__ import annotations

import pytest

from app.models.repository import RepositoryKind
from app.services import repositories as repo_service
from app.services.repositories import IncomingFile
from app.storage.filetypes import FileType
from tests.factories import make_docx, make_pptx, make_xlsx

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
)


async def make_folder(db, user, name="Q3 Pack", files=None):
    # The service also reports what it left out; these tests hand it only files
    # it can take, so the skip list is dropped here to keep them readable.
    repository, branch, commit, _skipped = await repo_service.create_folder_repository(
        db,
        name=name,
        files=files
        or [
            IncomingFile("report.docx", make_docx(["Original report."])),
            IncomingFile("data/costs.xlsx", make_xlsx()),
            IncomingFile("assets/logo.png", PNG),
        ],
        author=user,
    )
    return repository, branch, commit


@pytest.fixture
async def user(db):
    from app.services import auth as auth_service

    account = await auth_service.register_user(
        db, username="folderowner", email="folder@office.local", password="correct-horse-battery"
    )
    await db.flush()
    return account


async def test_a_folder_repository_holds_every_file(db, user) -> None:
    repository, _branch, commit = await make_folder(db, user)

    assert repository.kind is RepositoryKind.folder
    assert repository.file_type is None, "a folder has no single format"
    assert sorted(commit.tree) == ["assets/logo.png", "data/costs.xlsx", "report.docx"]
    assert commit.tree["assets/logo.png"].file_type is FileType.png
    assert commit.tree["data/costs.xlsx"].file_type is FileType.xlsx


async def test_a_document_repository_also_gets_a_tree(db, user) -> None:
    """One model, so listings and per-file downloads need no second code path."""
    _repo, _branch, commit = await repo_service.create_repository(
        db, name="Solo Report", filename="Solo Report.docx", data=make_docx(["Alone."]), author=user
    )

    assert list(commit.tree) == ["Solo Report.docx"]


async def test_changing_one_file_carries_the_rest_forward(db, user) -> None:
    """A commit is a whole snapshot; untouched files keep pointing at their blobs."""
    repository, branch, first = await make_folder(db, user)
    untouched = first.tree["assets/logo.png"].content_hash

    second, created, _ = await repo_service.commit_files_to_folder(
        db,
        repository=repository,
        branch=branch,
        author=user,
        message="revise the report",
        upserts=[IncomingFile("report.docx", make_docx(["Revised report."]))],
    )

    assert created
    assert sorted(second.tree) == sorted(first.tree), "no files appeared or vanished"
    assert second.tree["assets/logo.png"].content_hash == untouched
    assert second.tree["report.docx"].content_hash != first.tree["report.docx"].content_hash


async def test_adding_and_removing_files(db, user) -> None:
    repository, branch, _first = await make_folder(db, user)

    second, _, _ = await repo_service.commit_files_to_folder(
        db,
        repository=repository,
        branch=branch,
        author=user,
        message="restructure",
        upserts=[IncomingFile("deck.pptx", make_pptx())],
        removals=["data/costs.xlsx"],
    )

    assert sorted(second.tree) == ["assets/logo.png", "deck.pptx", "report.docx"]
    assert second.diff_json["summary"]["added"] == 1
    assert second.diff_json["summary"]["removed"] == 1


async def test_the_folder_diff_names_each_changed_file(db, user) -> None:
    repository, branch, _first = await make_folder(db, user)

    second, _, _ = await repo_service.commit_files_to_folder(
        db,
        repository=repository,
        branch=branch,
        author=user,
        message="edit the report",
        upserts=[IncomingFile("report.docx", make_docx(["Original report, revised."]))],
    )

    changed = {f["path"]: f for f in second.diff_json["files"]}
    assert set(changed) == {"report.docx"}
    assert changed["report.docx"]["change"] == "modified"
    # A docx has a structural diff engine, so the folder diff carries it through.
    assert changed["report.docx"]["diff"]["summary"]["modified"] == 1
    assert second.diff_json["summary"]["line"] == "~1"


async def test_an_image_change_is_reported_without_a_structural_diff(db, user) -> None:
    """Honest reporting: the file changed, and we do not pretend to say how."""
    other_png = PNG[:-1] + bytes([PNG[-1] ^ 0xFF])
    repository, branch, _ = await make_folder(
        db, user, files=[IncomingFile("logo.png", PNG), IncomingFile("a.docx", make_docx(["A."]))]
    )

    second, _, _ = await repo_service.commit_files_to_folder(
        db,
        repository=repository,
        branch=branch,
        author=user,
        message="new logo",
        upserts=[IncomingFile("logo.png", other_png)],
    )

    entry = next(f for f in second.diff_json["files"] if f["path"] == "logo.png")
    assert entry["change"] == "modified"
    assert "diff" not in entry


async def test_recommitting_identical_files_is_a_no_op(db, user) -> None:
    repository, branch, first = await make_folder(db, user)

    commit, created, _ = await repo_service.commit_files_to_folder(
        db,
        repository=repository,
        branch=branch,
        author=user,
        message="nothing changed",
        upserts=[
            IncomingFile("report.docx", repo_service.read_commit_entry(first.tree["report.docx"]))
        ],
    )

    assert not created
    assert commit.id == first.id


async def test_unchanged_files_do_not_duplicate_blobs(db, user) -> None:
    """Content addressing is the whole point: a hundred commits, one logo."""
    from sqlalchemy import func, select

    from app.models.repository import Blob

    repository, branch, _ = await make_folder(db, user)
    before = (await db.execute(select(func.count()).select_from(Blob))).scalar_one()

    for index in range(3):
        await repo_service.commit_files_to_folder(
            db,
            repository=repository,
            branch=branch,
            author=user,
            message=f"edit {index}",
            upserts=[IncomingFile("report.docx", make_docx([f"Revision {index}."]))],
        )

    after = (await db.execute(select(func.count()).select_from(Blob))).scalar_one()
    assert after == before + 3, "only the changed file should add blobs"


async def test_paths_are_validated_before_anything_is_stored(db, user) -> None:
    """A folder with one bad path must fail whole, not half-commit."""
    with pytest.raises(repo_service.ValidationError, match="escapes"):
        await repo_service.create_folder_repository(
            db,
            name="Bad Pack",
            files=[
                IncomingFile("fine.docx", make_docx(["Fine."])),
                IncomingFile("../escape.docx", make_docx(["Escape."])),
            ],
            author=user,
        )


async def test_the_same_path_twice_is_rejected(db, user) -> None:
    with pytest.raises(repo_service.ValidationError, match="more than once"):
        await repo_service.create_folder_repository(
            db,
            name="Duplicate Pack",
            files=[
                IncomingFile("report.docx", make_docx(["One."])),
                IncomingFile("REPORT.docx", make_docx(["Two."])),
            ],
            author=user,
        )


async def test_a_folder_cannot_be_emptied(db, user) -> None:
    repository, branch, first = await make_folder(db, user)

    with pytest.raises(repo_service.ValidationError, match="no files"):
        await repo_service.commit_files_to_folder(
            db,
            repository=repository,
            branch=branch,
            author=user,
            message="delete everything",
            removals=list(first.tree),
        )


async def test_removing_a_file_that_is_not_there_is_refused(db, user) -> None:
    repository, branch, _ = await make_folder(db, user)

    with pytest.raises(repo_service.NotFoundError):
        await repo_service.commit_files_to_folder(
            db,
            repository=repository,
            branch=branch,
            author=user,
            message="remove a ghost",
            removals=["nowhere.docx"],
        )


async def test_folder_commits_are_refused_on_a_document_repository(db, user) -> None:
    repository, branch, _ = await repo_service.create_repository(
        db, name="Just One", filename="Just One.docx", data=make_docx(["Solo."]), author=user
    )

    with pytest.raises(repo_service.ValidationError, match="single document"):
        await repo_service.commit_files_to_folder(
            db,
            repository=repository,
            branch=branch,
            author=user,
            message="treat it as a folder",
            upserts=[IncomingFile("extra.docx", make_docx(["Extra."]))],
        )
