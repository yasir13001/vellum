"""Repository, branch and commit operations — the git-like core.

Every function here takes an ``AsyncSession`` and leaves committing the
transaction to the caller (the route), so a whole operation — store blob, write
commit, move branch head — either lands completely or not at all (§5).

Ordering matters for durability: the blob is written to disk *before* the commit
row that references it. A crash between the two leaves an unreferenced blob,
which is harmless and reclaimable. The reverse order would leave a commit
pointing at bytes that do not exist.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from typing import BinaryIO

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import diffing
from app.models.repository import (
    DEFAULT_BRANCH_NAME,
    Blob,
    Branch,
    Commit,
    CommitEntry,
    CommitParent,
    Repository,
    RepositoryKind,
)
from app.models.user import User
from app.storage import get_blob_store
from app.storage.blanks import BlankNotSupportedError, create_blank
from app.storage.blobs import BlobNotFoundError, BlobStore, BlobTooLargeError, StoredBlob
from app.storage.filetypes import (
    FileContentMismatchError,
    FileType,
    UnsupportedFileTypeError,
    file_type_from_name,
    is_ignorable,
    validate_content,
)
from app.storage.paths import InvalidPathError, normalise_path

logger = logging.getLogger(__name__)

# Same shape as a git ref: no spaces, no leading punctuation, no path tricks.
BRANCH_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
REPOSITORY_NAME_PATTERN = re.compile(r"^[^\x00-\x1f/\\:*?\"<>|]{1,255}$")


class RepositoryError(Exception):
    status_code = 400

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class NotFoundError(RepositoryError):
    status_code = 404


class DuplicateNameError(RepositoryError):
    status_code = 409


class StaleHeadError(RepositoryError):
    """Someone else committed to this branch since the client last looked.

    This is the optimistic-concurrency check from §5: rather than locking a file
    for the duration of an edit, a save states which commit it was based on and
    is rejected if the branch has moved on. Nothing is silently overwritten.
    """

    status_code = 409


class ValidationError(RepositoryError):
    status_code = 422


class ProtectedBranchError(RepositoryError):
    status_code = 409


# --------------------------------------------------------------------- lookups


async def get_repository(session: AsyncSession, repository_id: uuid.UUID) -> Repository:
    repository = await session.get(Repository, repository_id)
    if repository is None:
        raise NotFoundError("repository not found")
    return repository


async def list_repositories(
    session: AsyncSession, *, query: str | None = None
) -> list[Repository]:
    """All documents, or those matching a search term.

    Matched case-insensitively against name and description. Lowercasing both
    sides rather than relying on ILIKE keeps the behaviour identical on SQLite
    and Postgres, whose default collations disagree.
    """
    stmt = select(Repository).order_by(Repository.name)

    term = (query or "").strip().lower()
    if term:
        # Escape the LIKE wildcards so searching for "report_v2" does not treat
        # the underscore as "any character".
        pattern = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        stmt = stmt.where(
            or_(
                func.lower(Repository.name).like(pattern, escape="\\"),
                func.lower(Repository.description).like(pattern, escape="\\"),
            )
        )

    return list((await session.execute(stmt)).scalars().all())


async def get_branch(session: AsyncSession, repository_id: uuid.UUID, name: str) -> Branch:
    stmt = select(Branch).where(Branch.repository_id == repository_id, Branch.name == name)
    branch = (await session.execute(stmt)).scalar_one_or_none()
    if branch is None:
        raise NotFoundError(f"branch {name!r} not found")
    return branch


async def list_branches(session: AsyncSession, repository_id: uuid.UUID) -> list[Branch]:
    stmt = (
        select(Branch).where(Branch.repository_id == repository_id).order_by(Branch.created_at)
    )
    return list((await session.execute(stmt)).scalars().all())


async def get_commit(session: AsyncSession, commit_id: uuid.UUID) -> Commit:
    commit = await session.get(Commit, commit_id)
    if commit is None:
        raise NotFoundError("commit not found")
    return commit


# The history view shows commits by their first eight characters, so that is the
# shortest thing a person can reasonably be asked to type back in.
MIN_COMMIT_REFERENCE = 4


async def resolve_commit(
    session: AsyncSession, repository_id: uuid.UUID, reference: str
) -> Commit:
    """Find a commit from what a person typed.

    Accepts a full UUID or a leading fragment of one, in any case and with or
    without dashes, because the id shown in the history is an abbreviation and
    that is what gets copied.
    """
    text = (reference or "").strip().lower().replace("-", "")
    if len(text) < MIN_COMMIT_REFERENCE:
        raise ValidationError(
            f"enter at least {MIN_COMMIT_REFERENCE} characters of a commit id"
        )
    if any(c not in "0123456789abcdef" for c in text):
        raise ValidationError(f"{reference!r} is not a commit id")

    stmt = select(Commit).where(Commit.repository_id == repository_id)
    candidates = [
        commit
        for commit in (await session.execute(stmt)).scalars().all()
        if commit.id.hex.startswith(text)
    ]

    if not candidates:
        raise NotFoundError(f"no commit in this document starts with {reference!r}")
    if len(candidates) > 1:
        # Refusing beats guessing: reverting to the wrong version silently would
        # be worse than asking for another character.
        shown = ", ".join(sorted(c.id.hex[:8] for c in candidates)[:5])
        raise ValidationError(
            f"{reference!r} matches {len(candidates)} commits ({shown}); type more characters"
        )
    return candidates[0]


async def revert_branch_to_commit(
    session: AsyncSession,
    *,
    repository: Repository,
    branch: Branch,
    reference: str,
    author: User,
    message: str | None = None,
    store: BlobStore | None = None,
) -> tuple[Commit, Commit]:
    """Restore a branch to the contents of an earlier commit, as a new commit.

    History is append-only here, so a revert does not remove anything: it puts
    the old bytes back on top as an ordinary commit. The reverted-away work stays
    in the log and can itself be restored the same way.

    Returns the new commit and the one it restored.
    """
    target = await resolve_commit(session, repository.id, reference)

    store = store or get_blob_store()
    try:
        data = store.get_bytes(target.content_hash)
    except BlobNotFoundError as exc:  # pragma: no cover - corrupted store
        raise NotFoundError(
            f"the stored content for commit {target.id.hex[:8]} is missing"
        ) from exc

    short = target.id.hex[:8]
    commit, created = await commit_to_branch(
        session,
        repository=repository,
        branch=branch,
        data=data,
        author=author,
        message=message or f"Revert to {short}",
        store=store,
    )
    if not created:
        raise ValidationError(
            f"{branch.name} already matches commit {short}; nothing to revert"
        )
    return commit, target


# ---------------------------------------------------------------- blob helpers


async def record_blob(session: AsyncSession, stored: StoredBlob, store: BlobStore) -> Blob:
    """Upsert the metadata row for a stored blob.

    Deduplication means the row usually already exists; when it does, the bytes
    are byte-identical by definition of content addressing, so there is nothing
    to update.
    """
    existing = await session.get(Blob, stored.content_hash)
    if existing is not None:
        return existing

    blob = Blob(
        content_hash=stored.content_hash,
        storage_path=stored.path.relative_to(store.root).as_posix(),
        size=stored.size,
    )
    session.add(blob)
    await session.flush()
    return blob


def _store_upload(
    data: bytes, *, file_type: FileType, store: BlobStore | None = None
) -> tuple[StoredBlob, BlobStore]:
    store = store or get_blob_store()
    try:
        validate_content(data, file_type)
    except FileContentMismatchError as exc:
        raise ValidationError(str(exc)) from exc
    try:
        return store.put_bytes(data), store
    except BlobTooLargeError as exc:
        raise ValidationError(str(exc)) from exc


def _summarize_change(
    *, parent_data: bytes | None, new_data: bytes, file_type: FileType
) -> dict | None:
    """Compute the diff stored on a commit, or None when there is nothing to store.

    Diffing is best-effort by design: a document the parser chokes on must still
    be committable, because the user's file is the thing that matters and losing
    a save over an unreadable diff would be the worse failure. The reason is
    recorded on the commit so the UI can explain the missing diff.
    """
    if parent_data is None or not diffing.supports(file_type):
        return None

    try:
        return diffing.diff_documents(parent_data, new_data, file_type).to_dict()
    except diffing.DocumentParseError as exc:
        return {"format": file_type.value, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - never block a save on diff failure
        logger.exception("diff failed for a .%s commit", file_type.value)
        return {"format": file_type.value, "error": f"diff could not be computed: {exc}"}


# ------------------------------------------------------------------- mutations


def _document_path(repository_name: str, file_type: FileType) -> str:
    """The single file's path inside a document repository.

    Derived from the repository name so the tree reads the way the user thinks of
    the document, and normalised because a name may contain characters that are
    legal in a title but not in a filename.
    """
    suffix = f".{file_type.value}"
    stem = repository_name[: -len(suffix)] if repository_name.lower().endswith(suffix) else (
        repository_name
    )
    cleaned = "".join("-" if character in '<>:"|?*\\/' else character for character in stem).strip()
    cleaned = cleaned.rstrip(". ") or "document"
    return f"{cleaned}{suffix}"


def _validate_repository_name(name: str) -> str:
    name = name.strip()
    if not REPOSITORY_NAME_PATTERN.match(name):
        raise ValidationError(
            "repository name must be 1-255 characters and must not contain path separators "
            "or control characters"
        )
    return name


def _validate_branch_name(name: str) -> str:
    name = name.strip()
    if not BRANCH_NAME_PATTERN.match(name) or ".." in name or name.endswith("/"):
        raise ValidationError(
            "branch name must start with a letter or digit and may contain only letters, "
            "digits, '.', '_', '-' and '/'"
        )
    return name


async def create_blank_repository(
    session: AsyncSession,
    *,
    name: str,
    file_type: FileType,
    author: User,
    description: str | None = None,
    store: BlobStore | None = None,
) -> tuple[Repository, Branch, Commit]:
    """Start a document from nothing, rather than from an uploaded file.

    The generated file goes through exactly the same path as an upload, so its
    first commit, diff and history are indistinguishable from one.
    """
    try:
        data = create_blank(file_type, title=name)
    except BlankNotSupportedError as exc:
        raise ValidationError(str(exc)) from exc

    return await create_repository(
        session,
        name=name,
        filename=f"blank.{file_type.value}",
        data=data,
        author=author,
        description=description,
        message=f"Create blank {file_type.value} document",
        store=store,
    )


async def create_repository(
    session: AsyncSession,
    *,
    name: str,
    filename: str,
    data: bytes,
    author: User,
    description: str | None = None,
    message: str = "Initial commit",
    store: BlobStore | None = None,
) -> tuple[Repository, Branch, Commit]:
    """Create a document repository seeded with its first version."""
    name = _validate_repository_name(name)

    try:
        file_type = file_type_from_name(filename)
    except UnsupportedFileTypeError as exc:
        raise ValidationError(str(exc)) from exc

    duplicate = (
        await session.execute(select(Repository).where(func.lower(Repository.name) == name.lower()))
    ).scalar_one_or_none()
    if duplicate is not None:
        raise DuplicateNameError(f"a repository named {name!r} already exists")

    stored, store = _store_upload(data, file_type=file_type, store=store)
    blob = await record_blob(session, stored, store)

    repository = Repository(
        name=name,
        description=description,
        kind=RepositoryKind.document,
        file_type=file_type,
        owner_id=author.id,
        default_branch=DEFAULT_BRANCH_NAME,
    )
    session.add(repository)
    await session.flush()

    commit = Commit(
        repository_id=repository.id,
        author_id=author.id,
        message=message,
        content_hash=blob.content_hash,
        diff_json=None,  # a root commit has no parent to diff against
        # A document repository is a tree of one, so listings, per-file downloads
        # and folder diffing all work against it without a second code path.
        entries=_tree([(_document_path(name, file_type), blob.content_hash, file_type)]),
    )
    session.add(commit)
    await session.flush()

    branch = Branch(
        repository_id=repository.id,
        name=DEFAULT_BRANCH_NAME,
        head_commit_id=commit.id,
        created_by_id=author.id,
    )
    session.add(branch)
    await session.flush()
    return repository, branch, commit


# --------------------------------------------------------------- folder trees


@dataclass(frozen=True)
class IncomingFile:
    """One file on its way into a commit, before it has been stored."""

    path: str
    data: bytes


@dataclass(frozen=True)
class SkippedFile:
    """A file left out of a folder, and why.

    ``housekeeping`` marks the ones nobody chose to upload — Word's ``~$`` lock
    files, .DS_Store, a .git directory. They are counted but not reported: a
    listing full of those would bury the files a user actually cares about
    hearing were left behind.
    """

    path: str
    reason: str
    housekeeping: bool = False


async def _store_tree(
    session: AsyncSession,
    files: list[IncomingFile],
    *,
    store: BlobStore | None = None,
    skip_unusable: bool = False,
) -> tuple[list[tuple[str, str, FileType]], BlobStore, list[SkippedFile]]:
    """Validate, store and record every file, returning tree rows.

    Everything is validated before anything is written, so a folder with one bad
    file fails whole rather than half-committing.

    ``skip_unusable`` is what a folder upload passes. A real working folder
    contains files nobody chose to put there — Word's ``~$`` lock files carry a
    .docx extension while being a few bytes of binary — and failing the whole
    upload because one document happened to be open makes the feature unusable.
    A single-document upload leaves it off: there the user picked exactly that
    file, and silence about a rejection would be worse than an error.

    It covers only what a real folder is *expected* to contain: housekeeping
    files, unsupported formats, and content that does not match its name. Path
    problems still fail the whole upload either way — see below.
    """
    store = store or get_blob_store()
    prepared: list[tuple[str, bytes, FileType]] = []
    skipped: list[SkippedFile] = []
    seen: set[str] = set()

    for incoming in files:
        if skip_unusable and is_ignorable(incoming.path):
            skipped.append(SkippedFile(incoming.path, "housekeeping file", housekeeping=True))
            continue

        # Path problems are never skipped, however lenient the caller asked to
        # be. Junk in a folder is expected; a path that escapes the repository or
        # collides with another is a malformed upload, and quietly dropping one
        # of two files that claim the same name could lose work.
        try:
            path = normalise_path(incoming.path)
        except InvalidPathError as exc:
            raise ValidationError(str(exc)) from exc

        if path.lower() in seen:
            # Case-insensitive: the same repository must be checkable out onto
            # Windows, where these two paths are one file.
            raise ValidationError(f"{path!r} appears more than once in this upload")
        seen.add(path.lower())

        try:
            file_type = file_type_from_name(path)
        except UnsupportedFileTypeError as exc:
            if not skip_unusable:
                raise ValidationError(str(exc)) from exc
            skipped.append(SkippedFile(path, "unsupported file type"))
            continue

        if skip_unusable:
            # Check the bytes now rather than at storage time, so a file whose
            # content does not match its name joins the skip list instead of
            # aborting everything after it.
            try:
                validate_content(incoming.data, file_type)
            except FileContentMismatchError as exc:
                skipped.append(SkippedFile(path, str(exc)))
                continue

        prepared.append((path, incoming.data, file_type))

    rows: list[tuple[str, str, FileType]] = []
    for path, data, file_type in prepared:
        stored, store = _store_upload(data, file_type=file_type, store=store)
        blob = await record_blob(session, stored, store)
        rows.append((path, blob.content_hash, file_type))
    return rows, store, skipped


def _tree(rows: list[tuple[str, str, FileType]]) -> list[CommitEntry]:
    """Build the tree to pass to ``Commit(entries=...)``.

    Handed to the constructor rather than appended afterwards: appending to the
    collection of an already-flushed commit makes SQLAlchemy load it first, and
    that lazy load cannot be serviced from async code. Building it up front also
    keeps the in-memory commit readable straight away.
    """
    return [
        CommitEntry(path=path, content_hash=content_hash, file_type=file_type)
        for path, content_hash, file_type in rows
    ]


async def create_folder_repository(
    session: AsyncSession,
    *,
    name: str,
    files: list[IncomingFile],
    author: User,
    description: str | None = None,
    message: str = "Initial commit",
    store: BlobStore | None = None,
) -> tuple[Repository, Branch, Commit, list[SkippedFile]]:
    """Create a repository holding a folder of files under one history.

    Returns the skip list alongside the commit: what a folder upload left out is
    part of its result, not an error, and the caller has to be able to say so.
    """
    name = _validate_repository_name(name)
    if not files:
        raise ValidationError("a folder repository needs at least one file")

    duplicate = (
        await session.execute(select(Repository).where(func.lower(Repository.name) == name.lower()))
    ).scalar_one_or_none()
    if duplicate is not None:
        raise DuplicateNameError(f"a repository named {name!r} already exists")

    rows, _, skipped = await _store_tree(session, files, store=store, skip_unusable=True)
    if not rows:
        # Name what was rejected: "nothing usable" on its own leaves the user
        # with no idea which of their files the server disliked, or why.
        notable = [s for s in skipped if not s.housekeeping] or skipped
        listed = "; ".join(f"{s.path} ({s.reason})" for s in notable[:3])
        raise ValidationError(
            "None of those files can be versioned" + (f": {listed}" if listed else "")
        )

    repository = Repository(
        name=name,
        description=description,
        kind=RepositoryKind.folder,
        file_type=None,  # a folder holds whatever mix the user put in it
        owner_id=author.id,
        default_branch=DEFAULT_BRANCH_NAME,
    )
    session.add(repository)
    await session.flush()

    commit = Commit(
        repository_id=repository.id,
        author_id=author.id,
        message=message,
        content_hash=None,  # the tree is the content
        diff_json=None,  # a root commit has no parent to diff against
        entries=_tree(rows),
    )
    session.add(commit)
    await session.flush()

    branch = Branch(
        repository_id=repository.id,
        name=DEFAULT_BRANCH_NAME,
        head_commit_id=commit.id,
        created_by_id=author.id,
    )
    session.add(branch)
    await session.flush()
    return repository, branch, commit, skipped


async def create_blank_folder_repository(
    session: AsyncSession,
    *,
    name: str,
    first_file: str,
    file_type: FileType,
    author: User,
    description: str | None = None,
    store: BlobStore | None = None,
) -> tuple[Repository, Branch, Commit]:
    """Start an empty folder holding one blank document.

    A repository cannot hold nothing — a commit with no files has no content to
    restore and nothing to diff — so a new folder starts with one file the user
    can open immediately, rather than an empty shell they then have to fill.
    """
    try:
        data = create_blank(file_type, title=first_file)
    except BlankNotSupportedError as exc:
        raise ValidationError(str(exc)) from exc

    path = first_file.strip() or f"Untitled.{file_type.value}"
    if not path.lower().endswith(f".{file_type.value}"):
        path = f"{path}.{file_type.value}"

    repository, branch, commit, _skipped = await create_folder_repository(
        session,
        name=name,
        files=[IncomingFile(path=path, data=data)],
        author=author,
        description=description,
        message="Initial commit",
        store=store,
    )
    return repository, branch, commit


async def add_blank_file_to_folder(
    session: AsyncSession,
    *,
    repository: Repository,
    branch: Branch,
    path: str,
    file_type: FileType,
    author: User,
    store: BlobStore | None = None,
) -> tuple[Commit, bool]:
    """Add a new empty document to an existing folder."""
    if not repository.is_folder:
        raise ValidationError("this repository holds a single document, not a folder")

    cleaned = (path or "").strip()
    if not cleaned:
        raise ValidationError("give the new file a name")
    if not cleaned.lower().endswith(f".{file_type.value}"):
        cleaned = f"{cleaned}.{file_type.value}"

    head = await session.get(Commit, branch.head_commit_id)
    if head is not None:
        try:
            existing = normalise_path(cleaned)
        except InvalidPathError as exc:
            raise ValidationError(str(exc)) from exc
        if existing in head.tree:
            # Silently replacing a file with an empty one would destroy work.
            raise ValidationError(f"{existing!r} is already in this folder")

    try:
        data = create_blank(file_type, title=cleaned.rsplit("/", 1)[-1])
    except BlankNotSupportedError as exc:
        raise ValidationError(str(exc)) from exc

    return await commit_files_to_folder(
        session,
        repository=repository,
        branch=branch,
        author=author,
        message=f"Add {cleaned}",
        upserts=[IncomingFile(path=cleaned, data=data)],
        store=store,
    )


async def commit_files_to_folder(
    session: AsyncSession,
    *,
    repository: Repository,
    branch: Branch,
    author: User,
    message: str,
    upserts: list[IncomingFile] | None = None,
    removals: list[str] | None = None,
    expected_head_id: uuid.UUID | None = None,
    store: BlobStore | None = None,
) -> tuple[Commit, bool, list[SkippedFile]]:
    """Add, replace or remove files, committing the resulting tree.

    A commit is a whole snapshot, so the parent's tree is carried forward and
    only the named paths change. Unchanged files cost one row each and no new
    bytes, because they point at the blobs they already had.
    """
    if not repository.is_folder:
        raise ValidationError("this repository holds a single document, not a folder")
    if expected_head_id is not None and expected_head_id != branch.head_commit_id:
        raise StaleHeadError(
            "branch has moved on since this edit began; reload the latest version "
            "or commit to your own branch"
        )

    parent = await session.get(Commit, branch.head_commit_id)
    tree = dict(parent.tree) if parent is not None else {}

    for raw in removals or []:
        try:
            path = normalise_path(raw)
        except InvalidPathError as exc:
            raise ValidationError(str(exc)) from exc
        if path not in tree:
            raise NotFoundError(f"{path!r} is not in this repository")
        del tree[path]

    rows, _, skipped = await _store_tree(
        session, upserts or [], store=store, skip_unusable=True
    )

    changed = bool(removals)
    for path, content_hash, _file_type in rows:
        existing = tree.get(path)
        if existing is None or existing.content_hash != content_hash:
            changed = True

    if not changed:
        # Every uploaded file is byte-identical to what is already there.
        return parent, False, skipped
    if not tree and not rows:
        raise ValidationError("a repository cannot be left with no files")

    new_rows: list[tuple[str, str, FileType]] = []
    replaced = {path for path, _hash, _ft in rows}
    for path, entry in tree.items():
        if path in replaced:
            continue
        # Carried forward unchanged: the same blob, referenced again.
        new_rows.append((path, entry.content_hash, entry.file_type))
    new_rows.extend(rows)

    commit = Commit(
        repository_id=repository.id,
        author_id=author.id,
        message=message,
        content_hash=None,
        diff_json=await _summarize_tree_change(parent, new_rows, store=store),
        entries=_tree(new_rows),
    )
    session.add(commit)
    await session.flush()

    if parent is not None:
        session.add(CommitParent(commit_id=commit.id, parent_id=parent.id, position=0))

    branch.head_commit_id = commit.id
    await session.flush()
    return commit, True, skipped


async def _summarize_tree_change(
    parent: Commit | None,
    rows: list[tuple[str, str, FileType]],
    *,
    store: BlobStore | None = None,
) -> dict | None:
    """Which files were added, changed or removed, with a per-file diff summary."""
    if parent is None:
        return None

    store = store or get_blob_store()
    before = parent.tree
    after = {path: (content_hash, file_type) for path, content_hash, file_type in rows}

    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    modified = sorted(
        path
        for path in set(before) & set(after)
        if before[path].content_hash != after[path][0]
    )

    files: list[dict] = []
    for path in modified:
        file_type = after[path][1]
        entry = {"path": path, "change": "modified", "file_type": file_type.value}
        summary = _summarize_change(
            parent_data=store.get_bytes(before[path].content_hash),
            new_data=store.get_bytes(after[path][0]),
            file_type=file_type,
        )
        if summary is not None:
            entry["diff"] = summary
        files.append(entry)

    files.extend({"path": p, "change": "added", "file_type": after[p][1].value} for p in added)
    files.extend(
        {"path": p, "change": "removed", "file_type": before[p].file_type.value} for p in removed
    )

    return {
        "format": "folder",
        "summary": {
            "added": len(added),
            "removed": len(removed),
            "modified": len(modified),
            "unchanged": len(set(before) & set(after)) - len(modified),
            "total_changes": len(added) + len(removed) + len(modified),
            "line": _folder_diff_line(len(added), len(modified), len(removed)),
        },
        "files": files,
    }


def _folder_diff_line(added: int, modified: int, removed: int) -> str:
    parts = []
    if added:
        parts.append(f"+{added}")
    if modified:
        parts.append(f"~{modified}")
    if removed:
        parts.append(f"-{removed}")
    return " ".join(parts) if parts else "no content changes"


async def commit_to_branch(
    session: AsyncSession,
    *,
    repository: Repository,
    branch: Branch,
    data: bytes,
    author: User,
    message: str,
    expected_head_id: uuid.UUID | None = None,
    store: BlobStore | None = None,
) -> tuple[Commit, bool]:
    """Save a new version onto ``branch``.

    Returns the commit and whether it is new. Re-saving byte-identical content
    is treated as a no-op rather than an empty commit — document editors fire
    save events liberally, and a history full of "no changes" entries is noise.
    """
    if expected_head_id is not None and expected_head_id != branch.head_commit_id:
        raise StaleHeadError(
            "branch has moved on since this edit began; reload the latest version "
            "or commit to your own branch"
        )

    stored, store = _store_upload(data, file_type=repository.file_type, store=store)

    parent = await session.get(Commit, branch.head_commit_id)
    if parent is not None and parent.content_hash == stored.content_hash:
        return parent, False

    blob = await record_blob(session, stored, store)

    commit = Commit(
        repository_id=repository.id,
        author_id=author.id,
        message=message,
        content_hash=blob.content_hash,
        diff_json=_summarize_change(
            parent_data=read_commit_content(parent, store) if parent is not None else None,
            new_data=data,
            file_type=repository.file_type,
        ),
        entries=_tree(
            [
                (
                    _document_path(repository.name, repository.file_type),
                    blob.content_hash,
                    repository.file_type,
                )
            ]
        ),
    )
    session.add(commit)
    await session.flush()

    if parent is not None:
        session.add(CommitParent(commit_id=commit.id, parent_id=parent.id, position=0))

    branch.head_commit_id = commit.id
    await session.flush()
    return commit, True


async def create_branch(
    session: AsyncSession,
    *,
    repository: Repository,
    name: str,
    author: User,
    from_branch: str | None = None,
    from_commit_id: uuid.UUID | None = None,
) -> Branch:
    """Branch off an existing commit — the "check out a personal copy" action (§3.5)."""
    name = _validate_branch_name(name)

    existing = (
        await session.execute(
            select(Branch).where(Branch.repository_id == repository.id, Branch.name == name)
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise DuplicateNameError(f"branch {name!r} already exists")

    if from_commit_id is not None:
        start = await get_commit(session, from_commit_id)
        if start.repository_id != repository.id:
            raise ValidationError("commit belongs to a different repository")
    else:
        source = await get_branch(session, repository.id, from_branch or repository.default_branch)
        start = await get_commit(session, source.head_commit_id)

    branch = Branch(
        repository_id=repository.id,
        name=name,
        head_commit_id=start.id,
        created_by_id=author.id,
    )
    session.add(branch)
    await session.flush()
    return branch


async def delete_branch(session: AsyncSession, *, repository: Repository, branch: Branch) -> None:
    if branch.name == repository.default_branch:
        raise ProtectedBranchError("the default branch cannot be deleted")
    await session.delete(branch)
    await session.flush()


# --------------------------------------------------------------------- history


async def _parents_of(
    session: AsyncSession, commit_ids: set[uuid.UUID]
) -> dict[uuid.UUID, list[uuid.UUID]]:
    """Parent edges for a set of commits, in position order.

    The edge table is queried directly rather than through ``Commit.parent_links``
    so graph walks never depend on whether a given commit object happens to have
    its relationships loaded — that is a property of the identity map, not of the
    data, and relying on it fails for objects created earlier in the same session.
    """
    if not commit_ids:
        return {}

    stmt = (
        select(CommitParent.commit_id, CommitParent.parent_id)
        .where(CommitParent.commit_id.in_(commit_ids))
        .order_by(CommitParent.commit_id, CommitParent.position)
    )
    edges: dict[uuid.UUID, list[uuid.UUID]] = {}
    for child_id, parent_id in (await session.execute(stmt)).all():
        edges.setdefault(child_id, []).append(parent_id)
    return edges


async def commit_history(
    session: AsyncSession,
    *,
    repository_id: uuid.UUID,
    head_commit_id: uuid.UUID,
    limit: int = 100,
) -> list[Commit]:
    """Walk history from a head, newest first — the `git log` view.

    Merge commits bring in a second parent, so the walk is a breadth-first
    traversal of the DAG ordered by commit time, not a simple linked list.
    """
    reachable = await _reachable_from(session, head_commit_id, limit=limit)
    if not reachable:
        return []

    stmt = (
        select(Commit)
        .where(Commit.id.in_(reachable), Commit.repository_id == repository_id)
        .order_by(Commit.created_at.desc())
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars().all())


async def _reachable_from(
    session: AsyncSession, head_commit_id: uuid.UUID, *, limit: int
) -> set[uuid.UUID]:
    """Breadth-first set of commits reachable from a head, one query per level."""
    reachable: set[uuid.UUID] = {head_commit_id}
    frontier: set[uuid.UUID] = {head_commit_id}

    while frontier and len(reachable) < limit:
        edges = await _parents_of(session, frontier)
        frontier = {p for parents in edges.values() for p in parents} - reachable
        reachable |= frontier

    return reachable


async def ancestry(
    session: AsyncSession, commit_id: uuid.UUID, *, limit: int = 10_000
) -> dict[uuid.UUID, int]:
    """Every ancestor of ``commit_id`` mapped to its shortest distance from it.

    Distance is what lets :func:`find_merge_base` pick the *closest* common
    ancestor rather than any shared one.
    """
    distances: dict[uuid.UUID, int] = {commit_id: 0}
    frontier: set[uuid.UUID] = {commit_id}
    depth = 0

    while frontier and len(distances) < limit:
        depth += 1
        edges = await _parents_of(session, frontier)
        frontier = {p for parents in edges.values() for p in parents} - distances.keys()
        for parent_id in frontier:
            distances[parent_id] = depth

    return distances


async def find_merge_base(
    session: AsyncSession, left_id: uuid.UUID, right_id: uuid.UUID
) -> uuid.UUID | None:
    """The best common ancestor of two commits — the "base" of a three-way merge.

    Returns None when the two commits share no history, which for this system
    means the branches came from different repositories.
    """
    left = await ancestry(session, left_id)
    right = await ancestry(session, right_id)

    shared = set(left) & set(right)
    if not shared:
        return None
    return min(shared, key=lambda cid: (left[cid] + right[cid], left[cid]))


async def is_ancestor(
    session: AsyncSession, *, ancestor_id: uuid.UUID, descendant_id: uuid.UUID
) -> bool:
    """True when ``descendant_id`` already contains ``ancestor_id``.

    A merge in that situation is either a no-op or a fast-forward, so this is
    checked before doing any real merge work.
    """
    return ancestor_id in await ancestry(session, descendant_id)


async def count_commits(session: AsyncSession, repository_id: uuid.UUID) -> int:
    stmt = select(func.count()).select_from(Commit).where(Commit.repository_id == repository_id)
    return int((await session.execute(stmt)).scalar_one())


async def diff_commits(
    session: AsyncSession,
    *,
    repository: Repository,
    base_commit_id: uuid.UUID,
    other_commit_id: uuid.UUID,
    store: BlobStore | None = None,
) -> diffing.DiffResult:
    """Structural diff between any two commits of one repository."""
    if not diffing.supports(repository.file_type):
        raise ValidationError(
            f"structural diffing is not implemented for .{repository.file_type.value} files yet"
        )

    store = store or get_blob_store()
    base = await get_commit(session, base_commit_id)
    other = await get_commit(session, other_commit_id)
    for commit in (base, other):
        if commit.repository_id != repository.id:
            raise NotFoundError("commit not found in this repository")

    try:
        return diffing.diff_documents(
            store.get_bytes(base.content_hash),
            store.get_bytes(other.content_hash),
            repository.file_type,
        )
    except diffing.DocumentParseError as exc:
        raise ValidationError(str(exc)) from exc


async def resolve_revision(
    session: AsyncSession, repository: Repository, revision: str
) -> Commit:
    """Resolve a branch name or a commit id to a commit, like a git revision."""
    try:
        commit_id = uuid.UUID(revision)
    except ValueError:
        branch = await get_branch(session, repository.id, revision)
        return await get_commit(session, branch.head_commit_id)

    commit = await session.get(Commit, commit_id)
    if commit is not None and commit.repository_id == repository.id:
        return commit
    # A UUID that is not a commit here may still be a (weirdly named) branch.
    branch = await get_branch(session, repository.id, revision)
    return await get_commit(session, branch.head_commit_id)


def read_commit_content(commit: Commit, store: BlobStore | None = None) -> bytes:
    store = store or get_blob_store()
    return store.get_bytes(_single_hash(commit))


def open_commit_content(commit: Commit, store: BlobStore | None = None) -> BinaryIO:
    store = store or get_blob_store()
    return store.open(_single_hash(commit))


def _single_hash(commit: Commit) -> str:
    """The blob for a document repository's commit.

    Prefers the tree, which is the source of truth, and falls back to the
    denormalised column so a commit written before trees existed still reads.
    """
    entries = commit.entries
    if len(entries) == 1:
        return entries[0].content_hash
    if commit.content_hash is not None:
        return commit.content_hash
    raise ValidationError(
        "this repository holds several files; ask for one of them by path"
    )


def read_commit_entry(entry: CommitEntry, store: BlobStore | None = None) -> bytes:
    store = store or get_blob_store()
    return store.get_bytes(entry.content_hash)


def open_commit_entry(entry: CommitEntry, store: BlobStore | None = None) -> BinaryIO:
    store = store or get_blob_store()
    return store.open(entry.content_hash)


def entry_at(commit: Commit, path: str) -> CommitEntry:
    """The file at ``path`` in this commit, or NotFoundError."""
    try:
        wanted = normalise_path(path)
    except InvalidPathError as exc:
        raise ValidationError(str(exc)) from exc

    entry = commit.tree.get(wanted)
    if entry is None:
        raise NotFoundError(f"{wanted!r} is not in this version")
    return entry
