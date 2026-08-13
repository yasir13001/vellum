"""Repository, branch and commit endpoints."""

from __future__ import annotations

import uuid
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, File, Form, HTTPException, Query, Response, UploadFile, status

from app.api.deps import CurrentUser, DbSession
from app.config import settings
from app.models.repository import Branch, Commit, Repository
from app.schemas.repository import (
    BranchOut,
    CommitDetailOut,
    CommitOut,
    CommitResponse,
    CreateBranchRequest,
    CreateRepositoryResponse,
    RepositoryDetailOut,
    RepositoryOut,
)
from app.services import repositories as repo_service
from app.storage.blobs import BlobNotFoundError
from app.storage.filetypes import FileType, mime_type_for

router = APIRouter(prefix="/repositories", tags=["repositories"])


def _http_error(exc: repo_service.RepositoryError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.message)


async def _read_upload(upload: UploadFile) -> bytes:
    """Read an upload, refusing anything over the configured ceiling.

    Checked here as well as in the blob store so an oversized body is rejected
    before it is buffered any further.
    """
    data = await upload.read()
    if len(data) > settings.max_upload_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"file exceeds the maximum upload size of {settings.max_upload_mb} MB",
        )
    if not data:
        raise HTTPException(status_code=422, detail="uploaded file is empty")
    return data


def _branch_out(branch: Branch, repository: Repository) -> BranchOut:
    return BranchOut.from_branch(branch, default_branch=repository.default_branch)


def _content_response(
    commit: Commit, repository: Repository, *, filename: str, path: str | None = None
) -> Response:
    """Return the bytes of a commit, or of one file inside it.

    ``path`` is required for a folder, which has no single content of its own.
    """
    if path is None and repository.is_folder:
        # There is no single thing to send. Say which files there are rather than
        # leaving the caller to guess the parameter's name.
        available = ", ".join(sorted(commit.tree)[:5]) or "none"
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"this repository holds several files; add ?path= (for example: {available})",
        )

    try:
        if path is not None:
            entry = repo_service.entry_at(commit, path)
            data = repo_service.read_commit_entry(entry)
            media_type = mime_type_for(entry.file_type)
            filename = entry.name
            content_hash = entry.content_hash
        else:
            data = repo_service.read_commit_content(commit)
            media_type = mime_type_for(repository.file_type)
            content_hash = commit.content_hash or ""
    except repo_service.RepositoryError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    except BlobNotFoundError as exc:
        # The DB says this version exists but its bytes are gone — a restore from
        # backup that missed the blob directory, or manual tampering.
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="stored content for this version is missing from the blob store",
        ) from exc

    return Response(
        content=data,
        media_type=media_type,
        headers={
            # RFC 5987 encoding keeps non-ASCII document names intact.
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
            "X-Commit-Id": str(commit.id),
            "X-Content-Hash": content_hash,
        },
    )


# ---------------------------------------------------------------- repositories


@router.get("", response_model=list[RepositoryOut])
async def list_repositories(
    _: CurrentUser,
    session: DbSession,
    q: Annotated[str | None, Query(description="Search name and description")] = None,
):
    return [
        RepositoryOut.model_validate(r)
        for r in await repo_service.list_repositories(session, query=q)
    ]


@router.post(
    "/blank", response_model=CreateRepositoryResponse, status_code=status.HTTP_201_CREATED
)
async def create_blank_repository(
    user: CurrentUser,
    session: DbSession,
    name: Annotated[str, Form()],
    file_type: Annotated[FileType, Form(description="docx, xlsx or pptx")],
    description: Annotated[str | None, Form()] = None,
):
    """Start a document from an empty file rather than an upload.

    Blank PDFs are refused: a PDF is a rendering of something else, and an empty
    one cannot be authored in the editor.
    """
    try:
        repository, branch, commit = await repo_service.create_blank_repository(
            session, name=name, file_type=file_type, author=user, description=description
        )
    except repo_service.RepositoryError as exc:
        raise _http_error(exc) from exc

    await session.commit()
    await session.refresh(commit)
    return CreateRepositoryResponse(
        repository=RepositoryOut.model_validate(repository),
        branch=_branch_out(branch, repository),
        commit=CommitOut.from_commit(commit),
    )


@router.post("", response_model=CreateRepositoryResponse, status_code=status.HTTP_201_CREATED)
async def create_repository(
    user: CurrentUser,
    session: DbSession,
    file: Annotated[UploadFile, File(description="The initial .docx/.xlsx/.pptx/.pdf")],
    name: Annotated[str | None, Form()] = None,
    description: Annotated[str | None, Form()] = None,
    message: Annotated[str, Form()] = "Initial commit",
):
    data = await _read_upload(file)
    try:
        repository, branch, commit = await repo_service.create_repository(
            session,
            name=name or (file.filename or "untitled"),
            filename=file.filename or "untitled",
            data=data,
            author=user,
            description=description,
            message=message,
        )
    except repo_service.RepositoryError as exc:
        raise _http_error(exc) from exc

    await session.commit()
    await session.refresh(commit)
    return CreateRepositoryResponse(
        repository=RepositoryOut.model_validate(repository),
        branch=_branch_out(branch, repository),
        commit=CommitOut.from_commit(commit),
    )


@router.get("/{repository_id}", response_model=RepositoryDetailOut)
async def get_repository(repository_id: uuid.UUID, _: CurrentUser, session: DbSession):
    try:
        repository = await repo_service.get_repository(session, repository_id)
        branches = await repo_service.list_branches(session, repository_id)
        commit_count = await repo_service.count_commits(session, repository_id)
    except repo_service.RepositoryError as exc:
        raise _http_error(exc) from exc

    return RepositoryDetailOut(
        **RepositoryOut.model_validate(repository).model_dump(),
        branches=[_branch_out(b, repository) for b in branches],
        commit_count=commit_count,
    )


# --------------------------------------------------------------------- branches


@router.get("/{repository_id}/branches", response_model=list[BranchOut])
async def list_branches(repository_id: uuid.UUID, _: CurrentUser, session: DbSession):
    try:
        repository = await repo_service.get_repository(session, repository_id)
        branches = await repo_service.list_branches(session, repository_id)
    except repo_service.RepositoryError as exc:
        raise _http_error(exc) from exc
    return [_branch_out(b, repository) for b in branches]


@router.post(
    "/{repository_id}/branches", response_model=BranchOut, status_code=status.HTTP_201_CREATED
)
async def create_branch(
    repository_id: uuid.UUID,
    payload: CreateBranchRequest,
    user: CurrentUser,
    session: DbSession,
):
    """Check out a personal copy to work on before merging back (§3.5)."""
    try:
        repository = await repo_service.get_repository(session, repository_id)
        branch = await repo_service.create_branch(
            session,
            repository=repository,
            name=payload.name,
            author=user,
            from_branch=payload.from_branch,
            from_commit_id=payload.from_commit_id,
        )
    except repo_service.RepositoryError as exc:
        raise _http_error(exc) from exc

    await session.commit()
    return _branch_out(branch, repository)


@router.delete(
    "/{repository_id}/branches/{branch_name:path}", status_code=status.HTTP_204_NO_CONTENT
)
async def delete_branch(
    repository_id: uuid.UUID, branch_name: str, _: CurrentUser, session: DbSession
):
    try:
        repository = await repo_service.get_repository(session, repository_id)
        branch = await repo_service.get_branch(session, repository_id, branch_name)
        await repo_service.delete_branch(session, repository=repository, branch=branch)
    except repo_service.RepositoryError as exc:
        raise _http_error(exc) from exc
    await session.commit()


# ---------------------------------------------------------------------- commits


@router.get("/{repository_id}/commits", response_model=list[CommitOut])
async def list_commits(
    repository_id: uuid.UUID,
    _: CurrentUser,
    session: DbSession,
    branch: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
):
    """History for a branch, newest first — the `git log` view."""
    try:
        repository = await repo_service.get_repository(session, repository_id)
        target = await repo_service.get_branch(
            session, repository_id, branch or repository.default_branch
        )
        commits = await repo_service.commit_history(
            session,
            repository_id=repository_id,
            head_commit_id=target.head_commit_id,
            limit=limit,
        )
    except repo_service.RepositoryError as exc:
        raise _http_error(exc) from exc
    return [CommitOut.from_commit(c) for c in commits]


@router.post("/{repository_id}/commits", response_model=CommitResponse)
async def create_commit(
    repository_id: uuid.UUID,
    user: CurrentUser,
    session: DbSession,
    file: Annotated[UploadFile, File()],
    message: Annotated[str, Form()] = "",
    branch: Annotated[str | None, Form()] = None,
    expected_head_id: Annotated[uuid.UUID | None, Form()] = None,
):
    """Save a new version.

    Pass ``expected_head_id`` to opt into optimistic concurrency: the save is
    rejected with 409 if someone else committed to the branch in the meantime,
    rather than silently overwriting their work (§5).
    """
    data = await _read_upload(file)
    try:
        repository = await repo_service.get_repository(session, repository_id)
        target = await repo_service.get_branch(
            session, repository_id, branch or repository.default_branch
        )
        commit, created = await repo_service.commit_to_branch(
            session,
            repository=repository,
            branch=target,
            data=data,
            author=user,
            message=message,
            expected_head_id=expected_head_id,
        )
    except repo_service.RepositoryError as exc:
        raise _http_error(exc) from exc

    await session.commit()
    await session.refresh(commit)
    return CommitResponse(
        commit=CommitOut.from_commit(commit),
        branch=_branch_out(target, repository),
        created=created,
        message="committed" if created else "no changes: content is identical to the branch head",
    )


@router.post("/{repository_id}/revert", response_model=CommitResponse)
async def revert_to_commit(
    repository_id: uuid.UUID,
    user: CurrentUser,
    session: DbSession,
    commit: Annotated[str, Form(description="Full or abbreviated commit id")],
    branch: Annotated[str | None, Form()] = None,
    message: Annotated[str | None, Form()] = None,
):
    """Restore a branch to an earlier commit's contents, as a new commit.

    Nothing is erased: the reverted-away versions stay in the log and can be
    restored the same way.
    """
    try:
        repository = await repo_service.get_repository(session, repository_id)
        target_branch = await repo_service.get_branch(
            session, repository_id, branch or repository.default_branch
        )
        new_commit, restored = await repo_service.revert_branch_to_commit(
            session,
            repository=repository,
            branch=target_branch,
            reference=commit,
            author=user,
            message=message,
        )
    except repo_service.RepositoryError as exc:
        await session.rollback()
        raise _http_error(exc) from exc

    await session.commit()
    await session.refresh(new_commit)
    return CommitResponse(
        commit=CommitOut.from_commit(new_commit),
        branch=_branch_out(target_branch, repository),
        # A revert that changed nothing is refused upstream, so reaching here
        # always means a commit was written.
        created=True,
        message=f"Reverted to {restored.id.hex[:8]}.",
    )


@router.get("/{repository_id}/commits/{commit_id}", response_model=CommitDetailOut)
async def get_commit(
    repository_id: uuid.UUID, commit_id: uuid.UUID, _: CurrentUser, session: DbSession
):
    try:
        commit = await repo_service.get_commit(session, commit_id)
    except repo_service.RepositoryError as exc:
        raise _http_error(exc) from exc
    if commit.repository_id != repository_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="commit not found")
    return CommitDetailOut.from_commit(commit)


@router.get("/{repository_id}/diff")
async def diff(
    repository_id: uuid.UUID,
    _: CurrentUser,
    session: DbSession,
    base: Annotated[str, Query(description="Branch name or commit id")],
    other: Annotated[str, Query(description="Branch name or commit id")],
):
    """Structural diff between two revisions — the `git diff` view.

    Both sides accept a branch name or a commit id, so the UI can compare a
    branch against main without first resolving heads itself.
    """
    try:
        repository = await repo_service.get_repository(session, repository_id)
        base_commit = await repo_service.resolve_revision(session, repository, base)
        other_commit = await repo_service.resolve_revision(session, repository, other)
        result = await repo_service.diff_commits(
            session,
            repository=repository,
            base_commit_id=base_commit.id,
            other_commit_id=other_commit.id,
        )
    except repo_service.RepositoryError as exc:
        raise _http_error(exc) from exc

    return {
        "base": {"revision": base, "commit_id": str(base_commit.id)},
        "other": {"revision": other, "commit_id": str(other_commit.id)},
        **result.to_dict(),
    }


# ---------------------------------------------------------------------- content


@router.get("/{repository_id}/commits/{commit_id}/content")
async def download_commit(
    repository_id: uuid.UUID,
    commit_id: uuid.UUID,
    _: CurrentUser,
    session: DbSession,
    path: Annotated[str | None, Query()] = None,
):
    try:
        repository = await repo_service.get_repository(session, repository_id)
        commit = await repo_service.get_commit(session, commit_id)
    except repo_service.RepositoryError as exc:
        raise _http_error(exc) from exc
    if commit.repository_id != repository_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="commit not found")

    if path is None and not repository.is_folder:
        stem = repository.name.rsplit(".", 1)[0]
        filename = f"{stem}-{str(commit.id)[:8]}.{repository.file_type.value}"
    else:
        filename = repository.name
    return _content_response(commit, repository, filename=filename, path=path)


@router.get("/{repository_id}/content")
async def download_branch_head(
    repository_id: uuid.UUID,
    _: CurrentUser,
    session: DbSession,
    branch: Annotated[str | None, Query()] = None,
    path: Annotated[str | None, Query()] = None,
):
    """Download the current version of a branch — the "check out" download.

    ``path`` picks one file out of a folder; without it a folder has nothing
    single to return and says so.
    """
    try:
        repository = await repo_service.get_repository(session, repository_id)
        target = await repo_service.get_branch(
            session, repository_id, branch or repository.default_branch
        )
        commit = await repo_service.get_commit(session, target.head_commit_id)
    except repo_service.RepositoryError as exc:
        raise _http_error(exc) from exc

    filename = repository.name
    if not repository.is_folder and not filename.lower().endswith(
        f".{repository.file_type.value}"
    ):
        filename = f"{filename}.{repository.file_type.value}"
    return _content_response(commit, repository, filename=filename, path=path)
