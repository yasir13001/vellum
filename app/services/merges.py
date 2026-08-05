"""Merge orchestration: analyse, resolve, complete.

The interesting decisions live here rather than in the merge algorithm:

* **Fast-forward when possible.** If the target has not moved since the source
  branched, there is nothing to merge — the branch pointer just advances. This
  keeps history readable instead of littering it with empty merge commits.
* **Analysis is pinned to three commits.** A merge that waits on human
  resolution can go stale; completing it re-checks that both branches are still
  where the analysis assumed, and refuses rather than merging against a version
  nobody reviewed.
* **A merge commit records both parents**, target first. That ordering is what
  makes "which branch was this merged into" answerable later.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import diffing, merging
from app.models.merge import MergeRequest, MergeStatus
from app.models.repository import Branch, Commit, CommitParent, Repository
from app.models.user import User
from app.services import repositories as repo_service
from app.services.repositories import NotFoundError, RepositoryError, ValidationError
from app.storage import get_blob_store
from app.storage.blobs import BlobStore


class MergeError(RepositoryError):
    pass


class NothingToMergeError(MergeError):
    status_code = 409


class MergeConflictError(MergeError):
    status_code = 409


class StaleMergeError(MergeError):
    """A branch moved after the analysis was computed."""

    status_code = 409


async def get_merge_request(session: AsyncSession, merge_id: uuid.UUID) -> MergeRequest:
    merge = await session.get(MergeRequest, merge_id)
    if merge is None:
        raise NotFoundError("merge request not found")
    return merge


async def list_merge_requests(
    session: AsyncSession, repository_id: uuid.UUID
) -> list[MergeRequest]:
    stmt = (
        select(MergeRequest)
        .where(MergeRequest.repository_id == repository_id)
        .order_by(MergeRequest.created_at.desc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def start_merge(
    session: AsyncSession,
    *,
    repository: Repository,
    source_branch: str,
    target_branch: str,
    author: User,
    store: BlobStore | None = None,
) -> tuple[MergeRequest, merging.MergeResult | None]:
    """Analyse a merge and persist the result.

    Returns the request plus the in-memory analysis (None for a fast-forward or
    an already-merged branch, where there is nothing to resolve).
    """
    if source_branch == target_branch:
        raise ValidationError("a branch cannot be merged into itself")

    store = store or get_blob_store()
    source = await repo_service.get_branch(session, repository.id, source_branch)
    target = await repo_service.get_branch(session, repository.id, target_branch)

    if source.head_commit_id == target.head_commit_id:
        raise NothingToMergeError(f"{target_branch!r} already contains {source_branch!r}")

    if await repo_service.is_ancestor(
        session, ancestor_id=source.head_commit_id, descendant_id=target.head_commit_id
    ):
        raise NothingToMergeError(f"{target_branch!r} already contains {source_branch!r}")

    base_commit_id = await repo_service.find_merge_base(
        session, target.head_commit_id, source.head_commit_id
    )
    if base_commit_id is None:
        raise ValidationError("these branches share no history and cannot be merged")

    # Fast-forward: the target has not moved since the source branched off it.
    if base_commit_id == target.head_commit_id:
        merge = MergeRequest(
            repository_id=repository.id,
            source_branch=source_branch,
            target_branch=target_branch,
            base_commit_id=base_commit_id,
            source_commit_id=source.head_commit_id,
            target_commit_id=target.head_commit_id,
            status=MergeStatus.clean,
            summary="fast-forward",
            conflict_data={"summary": {"conflicts": 0}, "fast_forward": True, "conflicts": []},
            created_by_id=author.id,
        )
        session.add(merge)
        await session.flush()
        return merge, None

    if not merging.supports(repository.file_type):
        raise ValidationError(
            f"merging is not implemented for .{repository.file_type.value} files yet"
        )

    result = await _analyse(
        session,
        repository=repository,
        base_commit_id=base_commit_id,
        target_commit_id=target.head_commit_id,
        source_commit_id=source.head_commit_id,
        store=store,
    )

    merge = MergeRequest(
        repository_id=repository.id,
        source_branch=source_branch,
        target_branch=target_branch,
        base_commit_id=base_commit_id,
        source_commit_id=source.head_commit_id,
        target_commit_id=target.head_commit_id,
        status=MergeStatus.conflicted if result.has_conflicts else MergeStatus.clean,
        conflict_data=result.to_dict(),
        summary=_summary_line(result),
        created_by_id=author.id,
    )
    session.add(merge)
    await session.flush()
    return merge, result


async def _analyse(
    session: AsyncSession,
    *,
    repository: Repository,
    base_commit_id: uuid.UUID,
    target_commit_id: uuid.UUID,
    source_commit_id: uuid.UUID,
    store: BlobStore,
) -> merging.MergeResult:
    """Run the three-way merge. "Ours" is the target — the branch being merged into."""
    contents = {}
    for name, commit_id in (
        ("base", base_commit_id),
        ("ours", target_commit_id),
        ("theirs", source_commit_id),
    ):
        commit = await repo_service.get_commit(session, commit_id)
        contents[name] = store.get_bytes(commit.content_hash)

    try:
        return merging.merge_documents(
            contents["base"], contents["ours"], contents["theirs"], repository.file_type
        )
    except diffing.DocumentParseError as exc:
        raise ValidationError(f"could not merge: {exc}") from exc


def _summary_line(result: merging.MergeResult) -> str:
    if result.has_conflicts:
        count = len(result.unresolved)
        return f"{count} conflict{'s' if count != 1 else ''} to resolve"
    return (
        f"clean merge: {result.taken_from_theirs} change(s) from the source branch, "
        f"{result.taken_from_ours} kept from the target"
    )


def rebuild_result(merge: MergeRequest) -> merging.MergeResult:
    """Reconstruct the analysis from its stored form.

    Only the conflicts need to survive a round trip; the block sequence is
    recomputed at completion time from the same three pinned commits, so it is
    not duplicated into the database.
    """
    data = merge.conflict_data or {}
    conflicts = [
        merging.Conflict(
            id=item["id"],
            kind=merging.ConflictKind(item["kind"]),
            label=item["label"],
            base=item["base"],
            ours=item["ours"],
            theirs=item["theirs"],
            resolution=item.get("resolution"),
            resolved_with=(
                merging.Side(item["resolved_with"]) if item.get("resolved_with") else None
            ),
        )
        for item in data.get("conflicts", [])
    ]
    return merging.MergeResult(blocks=[], conflicts=conflicts)


async def resolve_conflicts(
    session: AsyncSession,
    *,
    merge: MergeRequest,
    resolutions: dict[str, dict],
    user: User,
) -> MergeRequest:
    """Record a user's answers to some or all outstanding conflicts."""
    if not merge.is_open:
        raise ValidationError(f"merge request is already {merge.status.value}")

    stored = rebuild_result(merge)
    try:
        merging.apply_resolutions(stored, resolutions)
    except KeyError as exc:
        raise NotFoundError(str(exc)) from exc
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    data = dict(merge.conflict_data or {})
    data["conflicts"] = [c.to_dict() for c in stored.conflicts]
    data["has_conflicts"] = stored.has_conflicts
    merge.conflict_data = data
    merge.status = MergeStatus.conflicted if stored.has_conflicts else MergeStatus.clean
    merge.summary = (
        f"{len(stored.unresolved)} conflict(s) still to resolve"
        if stored.has_conflicts
        else "all conflicts resolved; ready to complete"
    )
    if not stored.has_conflicts:
        merge.resolved_by_id = user.id
        merge.resolved_at = datetime.now(UTC)
    return merge


async def complete_merge(
    session: AsyncSession,
    *,
    repository: Repository,
    merge: MergeRequest,
    author: User,
    message: str | None = None,
    store: BlobStore | None = None,
) -> tuple[MergeRequest, Commit | None]:
    """Apply a resolved merge, moving the target branch.

    Returns the merge request and the new merge commit — None for a
    fast-forward, which creates no commit because there is nothing new to record.
    """
    if merge.status is MergeStatus.merged:
        raise ValidationError("merge request has already been completed")
    if merge.status is MergeStatus.abandoned:
        raise ValidationError("merge request was abandoned")

    store = store or get_blob_store()
    source = await repo_service.get_branch(session, repository.id, merge.source_branch)
    target = await repo_service.get_branch(session, repository.id, merge.target_branch)

    # The analysis was computed against specific commits; if either branch has
    # moved since, completing would merge content nobody reviewed.
    if source.head_commit_id != merge.source_commit_id:
        raise StaleMergeError(
            f"branch {merge.source_branch!r} has new commits since this merge was analysed; "
            "start the merge again"
        )
    if target.head_commit_id != merge.target_commit_id:
        raise StaleMergeError(
            f"branch {merge.target_branch!r} has new commits since this merge was analysed; "
            "start the merge again"
        )

    if (merge.conflict_data or {}).get("fast_forward"):
        return await _complete_fast_forward(session, merge=merge, target=target, source=source)

    stored = rebuild_result(merge)
    if stored.has_conflicts:
        raise MergeConflictError(
            f"{len(stored.unresolved)} conflict(s) must be resolved before completing this merge"
        )

    # Recompute the block sequence from the pinned commits, then replay the
    # stored resolutions onto it. This keeps the database holding decisions
    # rather than a duplicate copy of the document.
    result = await _analyse(
        session,
        repository=repository,
        base_commit_id=merge.base_commit_id,
        target_commit_id=merge.target_commit_id,
        source_commit_id=merge.source_commit_id,
        store=store,
    )
    _replay_resolutions(result, stored)
    if result.has_conflicts:
        raise MergeConflictError("merge still has unresolved conflicts")

    target_commit = await repo_service.get_commit(session, merge.target_commit_id)
    merged_bytes = merging.build_merged(
        result,
        canvas=store.get_bytes(target_commit.content_hash),
        file_type=repository.file_type,
    )

    stored_blob = store.put_bytes(merged_bytes)
    blob = await repo_service.record_blob(session, stored_blob, store)

    commit = Commit(
        repository_id=repository.id,
        author_id=author.id,
        message=message or f"Merge branch '{merge.source_branch}' into '{merge.target_branch}'",
        content_hash=blob.content_hash,
        is_merge=True,
        diff_json=_merge_diff(
            store.get_bytes(target_commit.content_hash), merged_bytes, repository
        ),
    )
    session.add(commit)
    await session.flush()

    # Position 0 is the branch merged into; position 1 is the branch merged from.
    session.add(CommitParent(commit_id=commit.id, parent_id=merge.target_commit_id, position=0))
    session.add(CommitParent(commit_id=commit.id, parent_id=merge.source_commit_id, position=1))

    target.head_commit_id = commit.id
    source.merged_at = datetime.now(UTC)

    merge.status = MergeStatus.merged
    merge.merge_commit_id = commit.id
    merge.resolved_by_id = merge.resolved_by_id or author.id
    merge.resolved_at = merge.resolved_at or datetime.now(UTC)
    merge.summary = f"merged into {merge.target_branch!r}"
    await session.flush()
    return merge, commit


def _replay_resolutions(fresh: merging.MergeResult, stored: merging.MergeResult) -> None:
    """Copy resolutions from the persisted analysis onto a freshly computed one.

    Conflict ids are assigned deterministically in document order, so they line
    up as long as the three source commits are unchanged — which completion has
    already verified.
    """
    by_id = {c.id: c for c in stored.conflicts}
    for conflict in fresh.conflicts:
        saved = by_id.get(conflict.id)
        if saved is None or saved.resolution is None:
            continue
        conflict.resolution = saved.resolution
        conflict.resolved_with = saved.resolved_with

    resolved_by_id = {c.id: c for c in fresh.conflicts if c.resolution is not None}
    for block in fresh.blocks:
        if block.conflict_id:
            resolved = resolved_by_id.get(block.conflict_id)
            if resolved is not None:
                block.text = resolved.resolution or ""


async def _complete_fast_forward(
    session: AsyncSession, *, merge: MergeRequest, target: Branch, source: Branch
) -> tuple[MergeRequest, None]:
    target.head_commit_id = source.head_commit_id
    source.merged_at = datetime.now(UTC)
    merge.status = MergeStatus.merged
    merge.merge_commit_id = None
    merge.resolved_at = datetime.now(UTC)
    merge.summary = f"fast-forwarded {merge.target_branch!r} to {merge.source_branch!r}"
    await session.flush()
    return merge, None


def _merge_diff(before: bytes, after: bytes, repository: Repository) -> dict | None:
    """Diff of the merge result against the target's previous head."""
    if not diffing.supports(repository.file_type):
        return None
    try:
        return diffing.diff_documents(before, after, repository.file_type).to_dict()
    except diffing.DocumentParseError:
        return None


async def abandon_merge(session: AsyncSession, merge: MergeRequest) -> MergeRequest:
    if not merge.is_open:
        raise ValidationError(f"merge request is already {merge.status.value}")
    merge.status = MergeStatus.abandoned
    merge.summary = "abandoned"
    return merge
