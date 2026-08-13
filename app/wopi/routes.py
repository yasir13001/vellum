"""WOPI host endpoints.

This is the contract Collabora speaks to fetch a document, lock it, and save it
back. Three endpoints do the work:

* ``GET  /wopi/files/{id}``           - CheckFileInfo: metadata and permissions
* ``GET  /wopi/files/{id}/contents``  - GetFile: the bytes
* ``POST /wopi/files/{id}/contents``  - PutFile: a save, which becomes a commit
* ``POST /wopi/files/{id}``           - lock operations, selected by a header

The important integration point is PutFile: **every save from the editor becomes
a commit**, authored by whoever the access token belongs to. That is what turns
an ordinary document server into a versioned one.

These routes are called by Collabora, not by a browser, and they authenticate
with a WOPI access token rather than a session cookie — so they deliberately do
not use the normal auth dependencies.
"""

from __future__ import annotations

import logging
from datetime import UTC
from typing import Annotated
from urllib.parse import urlparse

from fastapi import APIRouter, Header, Query, Request, Response
from fastapi.responses import JSONResponse

from app.api.deps import DbSession
from app.config import settings
from app.models.repository import Repository
from app.models.user import User, UserStatus
from app.services import locks as lock_service
from app.services import repositories as repo_service
from app.services import save_messages
from app.storage import get_blob_store
from app.storage.filetypes import mime_type_for
from app.wopi.tokens import (
    WopiClaims,
    WopiFileId,
    WopiFileIdError,
    WopiTokenError,
    decode_access_token,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/wopi", tags=["wopi"], include_in_schema=False)

# WOPI signals errors with bare status codes; bodies are ignored by the client.
UNAUTHORIZED = Response(status_code=401)
NOT_FOUND = Response(status_code=404)


class WopiContext:
    """Everything a WOPI request needs, resolved from the id and token."""

    __slots__ = ("claims", "repository", "branch", "user")

    def __init__(self, claims: WopiClaims, repository: Repository, branch, user: User) -> None:  # noqa: ANN001
        self.claims = claims
        self.repository = repository
        self.branch = branch
        self.user = user


async def _resolve(session: DbSession, file_id: str, token: str) -> WopiContext | Response:
    """Authenticate a WOPI call, or return the status code to send back."""
    try:
        identifier = WopiFileId.decode(file_id)
    except WopiFileIdError:
        return NOT_FOUND

    try:
        claims = decode_access_token(token, expected_file_id=identifier)
    except WopiTokenError as exc:
        logger.info("rejected WOPI request: %s", exc)
        return UNAUTHORIZED

    try:
        repository = await repo_service.get_repository(session, identifier.repository_id)
        branch = await repo_service.get_branch(
            session, identifier.repository_id, identifier.branch
        )
    except repo_service.RepositoryError:
        return NOT_FOUND

    user = await session.get(User, claims.user_id)
    # A token stays valid until it expires, so an account disabled mid-session
    # has to be re-checked here rather than trusted from the token.
    if user is None or user.status is not UserStatus.active:
        return UNAUTHORIZED

    return WopiContext(claims, repository, branch, user)


def _filename(repository: Repository, file_id: WopiFileId) -> str:
    if file_id.path:
        return file_id.path.rsplit("/", 1)[-1]
    suffix = f".{repository.file_type.value}"
    return repository.name if repository.name.lower().endswith(suffix) else repository.name + suffix


def _resolve_entry(commit, file_id: WopiFileId):  # noqa: ANN001
    """The tree entry this identifier addresses, or None if it is gone.

    A file can be deleted from a folder while someone still has it open, so this
    is a normal outcome rather than an error to raise through.
    """
    if file_id.path:
        return commit.tree.get(file_id.path)
    entries = commit.entries
    return entries[0] if len(entries) == 1 else None


@router.get("/files/{file_id}")
async def check_file_info(
    file_id: str, session: DbSession, access_token: Annotated[str, Query()] = ""
):
    """CheckFileInfo — metadata plus what this user is allowed to do."""
    resolved = await _resolve(session, file_id, access_token)
    if isinstance(resolved, Response):
        return resolved

    commit = await repo_service.get_commit(session, resolved.branch.head_commit_id)
    lock = await lock_service.get_lock(
        session,
        repository_id=resolved.repository.id,
        branch=resolved.branch.name,
    )
    await session.commit()  # get_lock may have reaped an expired row

    modified = commit.created_at if commit.created_at.tzinfo else commit.created_at.replace(
        tzinfo=UTC
    )

    entry = _resolve_entry(commit, resolved.claims.file_id)
    if entry is None:
        # The file was removed from the folder while this editor was open.
        return NOT_FOUND

    return {
        "BaseFileName": _filename(resolved.repository, resolved.claims.file_id),
        "Size": entry.blob.size if entry.blob else 0,
        "OwnerId": str(resolved.repository.owner_id),
        "UserId": str(resolved.user.id),
        "UserFriendlyName": resolved.user.display_name or resolved.user.username,
        # Version must change whenever the content does, or Collabora will serve
        # a stale cached copy. The head commit id is exactly that signal.
        "Version": str(resolved.branch.head_commit_id),
        "LastModifiedTime": modified.isoformat(),
        "UserCanWrite": resolved.claims.can_write,
        "UserCanNotWriteRelative": True,  # "Save As" would sidestep versioning
        "SupportsUpdate": True,
        "SupportsLocks": True,
        "SupportsGetLock": True,
        "SupportsExtendedLockLength": True,
        "DisablePrint": False,
        "HidePrintOption": False,
        # Must be the origin the BROWSER is on, not wopi_host_url — that is the
        # address Collabora uses to reach us, and the two differ by design.
        # Getting this wrong silently blocks every host/editor message.
        "PostMessageOrigin": resolved.claims.origin or settings.wopi_host_url,
        "BreadcrumbBrandName": settings.app_name,
        "BreadcrumbDocName": resolved.claims.file_id.path or resolved.repository.name,
        "IsUserLocked": bool(lock and lock.held_by_id != resolved.user.id),
    }


@router.get("/files/{file_id}/contents")
async def get_file(
    file_id: str, session: DbSession, access_token: Annotated[str, Query()] = ""
):
    """GetFile — the current bytes of the branch head."""
    resolved = await _resolve(session, file_id, access_token)
    if isinstance(resolved, Response):
        return resolved

    commit = await repo_service.get_commit(session, resolved.branch.head_commit_id)
    entry = _resolve_entry(commit, resolved.claims.file_id)
    if entry is None:
        return NOT_FOUND

    try:
        data = get_blob_store().get_bytes(entry.content_hash)
    except Exception:
        logger.exception("blob missing for commit %s", commit.id)
        return Response(status_code=404)

    return Response(
        content=data,
        media_type=mime_type_for(entry.file_type),
        headers={"X-WOPI-ItemVersion": str(commit.id)},
    )


@router.post("/files/{file_id}/contents")
async def put_file(
    file_id: str,
    request: Request,
    session: DbSession,
    access_token: Annotated[str, Query()] = "",
    x_wopi_lock: Annotated[str | None, Header()] = None,
):
    """PutFile — the editor saved, so record a commit.

    Autosave fires often, so an unchanged save is a no-op rather than an empty
    commit (the service layer already collapses identical content).
    """
    resolved = await _resolve(session, file_id, access_token)
    if isinstance(resolved, Response):
        return resolved
    if not resolved.claims.can_write:
        return Response(status_code=404)

    lock = await lock_service.get_lock(
        session, repository_id=resolved.repository.id, branch=resolved.branch.name
    )
    if lock is not None and x_wopi_lock and lock.lock_value != x_wopi_lock:
        # Someone else's editing session owns this document right now.
        await session.commit()
        return Response(status_code=409, headers={"X-WOPI-Lock": lock.lock_value})

    data = await request.body()
    if not data:
        return Response(status_code=400)

    # A message the user typed in the editor before saving, if any. Autosaves
    # have none and fall back to a generic description.
    typed = await save_messages.consume_message(
        session,
        repository_id=resolved.repository.id,
        branch=resolved.branch.name,
        user_id=resolved.user.id,
    )

    message = typed or f"Edited in Collabora by {resolved.user.username}"
    path = resolved.claims.file_id.path

    try:
        if resolved.repository.is_folder:
            # Only the edited path changes; every other file in the folder is
            # carried forward, so an edit here is not a whole-folder replacement.
            commit, created, _ = await repo_service.commit_files_to_folder(
                session,
                repository=resolved.repository,
                branch=resolved.branch,
                author=resolved.user,
                message=message,
                upserts=[repo_service.IncomingFile(path=path, data=data)],
            )
        else:
            commit, created = await repo_service.commit_to_branch(
                session,
                repository=resolved.repository,
                branch=resolved.branch,
                data=data,
                author=resolved.user,
                message=message,
            )
    except repo_service.RepositoryError as exc:
        await session.rollback()
        logger.warning("WOPI save rejected: %s", exc.message)
        return Response(status_code=500)

    await session.commit()
    logger.info(
        "WOPI save on %s/%s by %s: %s",
        resolved.repository.name,
        resolved.branch.name,
        resolved.user.username,
        "committed" if created else "no change",
    )
    # A bare 200 makes Collabora log "Invalid or missing JSON in WOPI::PutFile
    # HTTP_OK response"; the spec wants LastModifiedTime so the client can tell
    # its own write apart from someone else's.
    saved_at = commit.created_at if commit.created_at.tzinfo else commit.created_at.replace(
        tzinfo=UTC
    )
    return JSONResponse(
        {"LastModifiedTime": saved_at.isoformat()},
        headers={"X-WOPI-ItemVersion": str(commit.id)},
    )


@router.post("/files/{file_id}")
async def file_operation(
    file_id: str,
    session: DbSession,
    access_token: Annotated[str, Query()] = "",
    x_wopi_override: Annotated[str, Header()] = "",
    x_wopi_lock: Annotated[str | None, Header()] = None,
    x_wopi_oldlock: Annotated[str | None, Header()] = None,
):
    """Lock operations, dispatched on the X-WOPI-Override header."""
    resolved = await _resolve(session, file_id, access_token)
    if isinstance(resolved, Response):
        return resolved

    operation = x_wopi_override.upper()
    repository_id = resolved.repository.id
    branch = resolved.branch.name

    def conflict(exc: lock_service.LockConflict) -> Response:
        return Response(status_code=409, headers={"X-WOPI-Lock": exc.current_lock})

    if operation == "GET_LOCK":
        lock = await lock_service.get_lock(
            session, repository_id=repository_id, branch=branch
        )
        await session.commit()
        # An unlocked file answers with an empty lock string, not a 404.
        return Response(status_code=200, headers={"X-WOPI-Lock": lock.lock_value if lock else ""})

    if operation in {"LOCK", "REFRESH_LOCK", "UNLOCK"} and not x_wopi_lock:
        return Response(status_code=400)

    try:
        if operation == "LOCK":
            if x_wopi_oldlock:
                # UnlockAndRelock: swap one lock for another atomically.
                await lock_service.release(
                    session,
                    repository_id=repository_id,
                    branch=branch,
                    lock_value=x_wopi_oldlock,
                )
            await lock_service.acquire(
                session,
                repository_id=repository_id,
                branch=branch,
                lock_value=x_wopi_lock,
                user_id=resolved.user.id,
            )
        elif operation == "REFRESH_LOCK":
            await lock_service.refresh(
                session, repository_id=repository_id, branch=branch, lock_value=x_wopi_lock
            )
        elif operation == "UNLOCK":
            await lock_service.release(
                session, repository_id=repository_id, branch=branch, lock_value=x_wopi_lock
            )
        elif operation in {"PUT_RELATIVE", "RENAME_FILE"}:
            # Deliberately unsupported: both create a document outside the
            # repository's history, which is the one thing this system exists to
            # prevent. 501 makes Collabora hide the menu entry.
            return Response(status_code=501)
        else:
            return Response(status_code=501)
    except lock_service.LockConflict as exc:
        await session.rollback()
        return conflict(exc)

    await session.commit()
    return Response(status_code=200)


@router.get("/status")
async def wopi_status():
    """Whether in-browser editing is configured — used by the UI and for debugging."""
    from app.wopi import discovery

    if not settings.editing_enabled:
        return JSONResponse(
            {
                "enabled": False,
                "reason": "set COLLAB_COLLABORA_PUBLIC_URL and COLLAB_WOPI_HOST_URL "
                "to enable in-browser editing",
            }
        )

    try:
        actions = await discovery.get_actions()
    except discovery.DiscoveryError as exc:
        return JSONResponse({"enabled": False, "reason": str(exc)}, status_code=503)

    return JSONResponse(
        {
            "enabled": True,
            "collabora": settings.collabora_public_url,
            "wopi_host": settings.wopi_host_url,
            "editable_types": sorted(actions),
            "warnings": configuration_warnings(),
        }
    )


LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]", "0.0.0.0"}


def configuration_warnings() -> list[str]:
    """Misconfigurations that produce confusing errors much later.

    A loopback callback address is the big one: Collabora runs in a container
    where 127.0.0.1 is the container itself, so it cannot call back and reports
    "Unauthorized WOPI host" — an error that says nothing about the real cause.
    """
    warnings: list[str] = []
    host = urlparse(settings.wopi_host_url or "").hostname
    if host in LOOPBACK_HOSTS:
        warnings.append(
            f"COLLAB_WOPI_HOST_URL is {settings.wopi_host_url!r}. Collabora calls this "
            "address from inside its own container, where loopback means the container "
            "itself, so every save will fail with 'Unauthorized WOPI host'. Use "
            "host.docker.internal or this machine's LAN address."
        )
    return warnings
