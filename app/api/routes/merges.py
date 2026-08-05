"""Merge workflow endpoints: analyse, resolve, complete, abandon."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, status

from app.api.deps import CurrentUser, DbSession
from app.schemas.merge import (
    CompleteMergeRequest,
    CompleteMergeResponse,
    MergeOut,
    ResolveRequest,
    StartMergeRequest,
)
from app.services import merges as merge_service
from app.services import repositories as repo_service

router = APIRouter(prefix="/repositories/{repository_id}/merges", tags=["merges"])


def _http_error(exc: repo_service.RepositoryError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.message)


async def _load(session: DbSession, repository_id: uuid.UUID, merge_id: uuid.UUID):
    repository = await repo_service.get_repository(session, repository_id)
    merge = await merge_service.get_merge_request(session, merge_id)
    if merge.repository_id != repository.id:
        raise repo_service.NotFoundError("merge request not found in this repository")
    return repository, merge


@router.get("", response_model=list[MergeOut])
async def list_merges(repository_id: uuid.UUID, _: CurrentUser, session: DbSession):
    try:
        await repo_service.get_repository(session, repository_id)
        merges = await merge_service.list_merge_requests(session, repository_id)
    except repo_service.RepositoryError as exc:
        raise _http_error(exc) from exc
    return [MergeOut.from_model(m) for m in merges]


@router.post("", response_model=MergeOut, status_code=status.HTTP_201_CREATED)
async def start_merge(
    repository_id: uuid.UUID,
    payload: StartMergeRequest,
    user: CurrentUser,
    session: DbSession,
):
    """Analyse merging one branch into another.

    Nothing is written to the target branch here — this only reports whether the
    merge is clean and, if not, exactly which blocks are contested.
    """
    try:
        repository = await repo_service.get_repository(session, repository_id)
        merge, _ = await merge_service.start_merge(
            session,
            repository=repository,
            source_branch=payload.source,
            target_branch=payload.target,
            author=user,
        )
    except repo_service.RepositoryError as exc:
        raise _http_error(exc) from exc

    await session.commit()
    return MergeOut.from_model(merge)


@router.get("/{merge_id}", response_model=MergeOut)
async def get_merge(
    repository_id: uuid.UUID, merge_id: uuid.UUID, _: CurrentUser, session: DbSession
):
    try:
        _, merge = await _load(session, repository_id, merge_id)
    except repo_service.RepositoryError as exc:
        raise _http_error(exc) from exc
    return MergeOut.from_model(merge)


@router.post("/{merge_id}/resolve", response_model=MergeOut)
async def resolve(
    repository_id: uuid.UUID,
    merge_id: uuid.UUID,
    payload: ResolveRequest,
    user: CurrentUser,
    session: DbSession,
):
    """Record decisions about conflicts. Partial resolution is allowed."""
    try:
        _, merge = await _load(session, repository_id, merge_id)
        await merge_service.resolve_conflicts(
            session,
            merge=merge,
            resolutions={k: v.model_dump() for k, v in payload.resolutions.items()},
            user=user,
        )
    except repo_service.RepositoryError as exc:
        raise _http_error(exc) from exc

    await session.commit()
    return MergeOut.from_model(merge)


@router.post("/{merge_id}/complete", response_model=CompleteMergeResponse)
async def complete(
    repository_id: uuid.UUID,
    merge_id: uuid.UUID,
    payload: CompleteMergeRequest,
    user: CurrentUser,
    session: DbSession,
):
    """Apply a resolved merge and move the target branch."""
    try:
        repository, merge = await _load(session, repository_id, merge_id)
        merge, commit = await merge_service.complete_merge(
            session, repository=repository, merge=merge, author=user, message=payload.message
        )
        target = await repo_service.get_branch(session, repository.id, merge.target_branch)
        head = target.head_commit_id
    except repo_service.RepositoryError as exc:
        raise _http_error(exc) from exc

    await session.commit()
    return CompleteMergeResponse(
        merge=MergeOut.from_model(merge),
        merge_commit_id=commit.id if commit else None,
        target_branch_head=head,
        message=(
            f"merged into {merge.target_branch!r}"
            if commit
            else f"fast-forwarded {merge.target_branch!r}"
        ),
    )


@router.post("/{merge_id}/abandon", response_model=MergeOut)
async def abandon(
    repository_id: uuid.UUID, merge_id: uuid.UUID, _: CurrentUser, session: DbSession
):
    try:
        _, merge = await _load(session, repository_id, merge_id)
        await merge_service.abandon_merge(session, merge)
    except repo_service.RepositoryError as exc:
        raise _http_error(exc) from exc

    await session.commit()
    return MergeOut.from_model(merge)
