"""Server-rendered pages.

These routes call the same service layer the JSON API does — the UI is a second
presentation of one system, not a parallel implementation. The differences are
only in shape: forms instead of JSON bodies, and a redirect after every mutation
so a refresh does not re-submit (POST/redirect/GET).
"""

from __future__ import annotations

import uuid
from typing import Annotated
from urllib.parse import quote, urlparse

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select

from app.api.deps import DbSession
from app.config import settings
from app.models.repository import Commit
from app.models.user import User, UserRole, UserStatus
from app.services import auth as auth_service
from app.services import merges as merge_service
from app.services import repositories as repo_service
from app.services import save_messages
from app.storage.blanks import CREATABLE_TYPES, TYPE_LABELS
from app.storage.filetypes import DOCUMENT_TYPES, FileType
from app.storage.paths import strip_common_root
from app.web.deps import WebAdmin, WebUser
from app.web.templates import render
from app.wopi import discovery
from app.wopi.tokens import WopiFileId
from app.wopi.tokens import create_access_token as create_wopi_token

router = APIRouter(tags=["web"], include_in_schema=False)

MAX_HISTORY = 100

# Formats Collabora can open. Images are versioned but not editable in place,
# and a PDF opens read-only, so neither gets an Edit button in a folder listing.
EDITABLE_TYPES = DOCUMENT_TYPES - {FileType.pdf}


def _redirect(path: str, message: str | None = None, kind: str = "success") -> RedirectResponse:
    """POST/redirect/GET, carrying a flash message in the query string.

    A query parameter rather than a session store: this app has no server-side
    session, and a one-line status message does not justify adding one.
    """
    if message:
        separator = "&" if "?" in path else "?"
        path = f"{path}{separator}message={quote(message, safe='')}&kind={kind}"
    return RedirectResponse(path, status_code=303)


@router.get("/")
async def home():
    return RedirectResponse("/repositories", status_code=303)


# ------------------------------------------------------------ repository list


@router.get("/repositories")
async def repository_list(
    request: Request,
    user: WebUser,
    session: DbSession,
    q: str | None = None,
):
    repositories = await repo_service.list_repositories(session, query=q)

    rows = []
    for repository in repositories:
        branches = await repo_service.list_branches(session, repository.id)
        latest = (
            await session.execute(
                select(Commit)
                .where(Commit.repository_id == repository.id)
                .order_by(Commit.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        rows.append(
            {
                "repository": repository,
                "branch_count": len(branches),
                "commit_count": await repo_service.count_commits(session, repository.id),
                "updated_at": latest.created_at if latest else repository.created_at,
                "last_author": latest.author if latest else None,
                "file_count": len(latest.entries) if latest else 0,
            }
        )

    rows.sort(key=lambda row: row["updated_at"], reverse=True)
    return render(
        request,
        "repos/list.html",
        {
            "user": user,
            "nav": "repositories",
            "repositories": rows,
            "max_upload_mb": settings.max_upload_mb,
            "max_folder_files": settings.max_folder_files,
            "query": q or "",
            "creatable_types": [(t.value, TYPE_LABELS[t]) for t in CREATABLE_TYPES],
        },
    )


@router.post("/repositories")
async def create_repository(
    user: WebUser,
    session: DbSession,
    file: Annotated[UploadFile, File()],
    name: Annotated[str | None, Form()] = None,
    description: Annotated[str | None, Form()] = None,
):
    """Create a document.

    Failures redirect back rather than re-rendering the list inline: a rollback
    expires every ORM object loaded in this session, and rendering an expired
    `user` would trigger a lazy load from inside the template — which cannot run
    async and blows up. Redirecting also keeps the POST/redirect/GET pattern
    consistent with every other mutation here.
    """
    data = await file.read()
    if not data:
        return _redirect("/repositories", "The uploaded file was empty.", "error")
    if len(data) > settings.max_upload_bytes:
        return _redirect(
            "/repositories", f"File is larger than {settings.max_upload_mb} MB.", "error"
        )

    try:
        repository, _, _ = await repo_service.create_repository(
            session,
            name=name or (file.filename or "untitled"),
            filename=file.filename or "untitled",
            data=data,
            author=user,
            description=description or None,
        )
    except repo_service.RepositoryError as exc:
        await session.rollback()
        return _redirect("/repositories", exc.message, "error")

    await session.commit()
    return _redirect(f"/repositories/{repository.id}", "Document created.")


@router.post("/repositories/folder")
async def create_folder(
    user: WebUser,
    session: DbSession,
    files: Annotated[list[UploadFile], File()],
    name: Annotated[str | None, Form()] = None,
    description: Annotated[str | None, Form()] = None,
):
    """Create a repository from a folder of files.

    Unsupported files are skipped rather than failing the upload. A real folder
    contains .DS_Store, thumbs.db and whatever else the operating system leaves
    lying around, and refusing the whole thing over one of those would make the
    feature unusable. What was skipped is reported so nothing disappears quietly.
    """
    if len(files) > settings.max_folder_files:
        return _redirect(
            "/repositories",
            f"That folder has {len(files)} files; the limit is "
            f"{settings.max_folder_files}.",
            "error",
        )

    # Everything readable goes to the service, which is the single place that
    # decides what can be versioned. Filtering here as well would leave two sets
    # of rules to keep in step.
    incoming, oversized = await _read_folder_uploads(files)
    if oversized:
        return _redirect("/repositories", oversized, "error")
    if not incoming:
        return _redirect("/repositories", "That folder had no readable files.", "error")

    paths = strip_common_root([f.path.replace("\\", "/") for f in incoming])
    incoming = [
        repo_service.IncomingFile(path=path, data=f.data)
        for path, f in zip(paths, incoming, strict=True)
    ]

    try:
        repository, _, _, unusable = await repo_service.create_folder_repository(
            session,
            name=name or _folder_name(files) or "untitled folder",
            files=incoming,
            author=user,
            description=description or None,
        )
    except repo_service.RepositoryError as exc:
        await session.rollback()
        return _redirect("/repositories", exc.message, "error")

    await session.commit()
    return _redirect(
        f"/repositories/{repository.id}",
        _folder_note(f"Folder created with {len(incoming) - len(unusable)} file(s).", unusable),
    )


async def _read_folder_uploads(
    files: list[UploadFile],
) -> tuple[list[repo_service.IncomingFile], str | None]:
    """Read every upload, refusing the batch if it is collectively too large."""
    incoming: list[repo_service.IncomingFile] = []
    total = 0
    for upload in files:
        # webkitdirectory puts the relative path in the filename field.
        data = await upload.read()
        if not data:
            continue
        total += len(data)
        if total > settings.max_folder_bytes:
            return [], f"That is larger than {settings.max_folder_mb} MB in one go."
        incoming.append(repo_service.IncomingFile(path=upload.filename or "", data=data))
    return incoming, None


def _folder_note(headline: str, skipped: list[repo_service.SkippedFile]) -> str:
    """Report only the files the user chose, never the housekeeping ones."""
    notable = [s for s in skipped if not s.housekeeping]
    if not notable:
        return headline
    shown = "; ".join(f"{s.path} ({s.reason})" for s in sorted(notable, key=lambda s: s.path)[:3])
    more = f" and {len(notable) - 3} more" if len(notable) > 3 else ""
    return f"{headline} Skipped {len(notable)}: {shown}{more}."


def _folder_name(files: list[UploadFile]) -> str | None:
    """The folder the user picked, taken from the shared first path segment."""
    roots = {
        (upload.filename or "").replace("\\", "/").split("/")[0]
        for upload in files
        if "/" in (upload.filename or "").replace("\\", "/")
    }
    return roots.pop() if len(roots) == 1 else None


@router.post("/repositories/folder/blank")
async def create_blank_folder(
    user: WebUser,
    session: DbSession,
    name: Annotated[str, Form()],
    file_type: Annotated[str, Form()],
    first_file: Annotated[str | None, Form()] = None,
    description: Annotated[str | None, Form()] = None,
):
    """Start an empty folder holding one blank document."""
    try:
        chosen = FileType(file_type)
    except ValueError:
        return _redirect("/repositories", f"Unknown document type {file_type!r}.", "error")

    try:
        repository, _, _ = await repo_service.create_blank_folder_repository(
            session,
            name=name,
            first_file=(first_file or "").strip() or "Untitled",
            file_type=chosen,
            author=user,
            description=description or None,
        )
    except repo_service.RepositoryError as exc:
        await session.rollback()
        return _redirect("/repositories", exc.message, "error")

    await session.commit()
    return _redirect(f"/repositories/{repository.id}", "Folder created.")


@router.post("/repositories/{repository_id}/files")
async def add_files_to_folder(
    repository_id: uuid.UUID,
    user: WebUser,
    session: DbSession,
    files: Annotated[list[UploadFile], File()],
    branch: Annotated[str, Form()],
):
    """Add or replace files in an existing folder."""
    back = f"/repositories/{repository_id}?branch={quote(branch)}"

    incoming, oversized = await _read_folder_uploads(files)
    if oversized:
        return _redirect(back, oversized, "error")
    if not incoming:
        return _redirect(back, "None of those files could be read.", "error")

    try:
        repository = await repo_service.get_repository(session, repository_id)
        target = await repo_service.get_branch(session, repository_id, branch)
        _, created, unusable = await repo_service.commit_files_to_folder(
            session,
            repository=repository,
            branch=target,
            author=user,
            message=f"Add {len(incoming)} file(s)",
            upserts=incoming,
        )
    except repo_service.RepositoryError as exc:
        await session.rollback()
        return _redirect(back, exc.message, "error")

    await session.commit()
    if not created:
        return _redirect(back, "No changes - those files are already in the folder.", "info")
    return _redirect(
        back, _folder_note(f"Added {len(incoming) - len(unusable)} file(s).", unusable)
    )


@router.post("/repositories/{repository_id}/files/blank")
async def add_blank_file(
    repository_id: uuid.UUID,
    user: WebUser,
    session: DbSession,
    branch: Annotated[str, Form()],
    path: Annotated[str, Form()],
    file_type: Annotated[str, Form()],
):
    """Add a new empty document inside a folder."""
    back = f"/repositories/{repository_id}?branch={quote(branch)}"
    try:
        chosen = FileType(file_type)
    except ValueError:
        return _redirect(back, f"Unknown document type {file_type!r}.", "error")

    try:
        repository = await repo_service.get_repository(session, repository_id)
        target = await repo_service.get_branch(session, repository_id, branch)
        await repo_service.add_blank_file_to_folder(
            session,
            repository=repository,
            branch=target,
            path=path,
            file_type=chosen,
            author=user,
        )
    except repo_service.RepositoryError as exc:
        await session.rollback()
        return _redirect(back, exc.message, "error")

    await session.commit()
    return _redirect(back, "File added.")


@router.post("/repositories/{repository_id}/files/remove")
async def remove_file_from_folder(
    repository_id: uuid.UUID,
    user: WebUser,
    session: DbSession,
    branch: Annotated[str, Form()],
    path: Annotated[str, Form()],
):
    """Remove a file from a folder, as a new commit.

    The file stays in history and in every commit that contained it; only the
    current version stops listing it.
    """
    back = f"/repositories/{repository_id}?branch={quote(branch)}"
    try:
        repository = await repo_service.get_repository(session, repository_id)
        target = await repo_service.get_branch(session, repository_id, branch)
        await repo_service.commit_files_to_folder(
            session,
            repository=repository,
            branch=target,
            author=user,
            message=f"Remove {path}",
            removals=[path],
        )
    except repo_service.RepositoryError as exc:
        await session.rollback()
        return _redirect(back, exc.message, "error")

    await session.commit()
    return _redirect(back, f"Removed {path}. Earlier versions still have it.")


@router.post("/repositories/blank")
async def create_blank_document(
    user: WebUser,
    session: DbSession,
    name: Annotated[str, Form()],
    file_type: Annotated[str, Form()],
    description: Annotated[str | None, Form()] = None,
):
    """Start a new empty document instead of uploading one."""
    try:
        chosen = FileType(file_type)
    except ValueError:
        return _redirect("/repositories", f"Unknown document type {file_type!r}.", "error")

    try:
        repository, _, _ = await repo_service.create_blank_repository(
            session,
            name=name,
            file_type=chosen,
            author=user,
            description=description or None,
        )
    except repo_service.RepositoryError as exc:
        await session.rollback()
        return _redirect("/repositories", exc.message, "error")

    await session.commit()
    return _redirect(
        f"/repositories/{repository.id}", f"Blank {chosen.value} document created."
    )


# ---------------------------------------------------------- repository detail


@router.get("/repositories/{repository_id}")
async def repository_detail(
    request: Request,
    repository_id: uuid.UUID,
    user: WebUser,
    session: DbSession,
    branch: str | None = None,
):
    try:
        repository = await repo_service.get_repository(session, repository_id)
        branches = await repo_service.list_branches(session, repository_id)
        current = await repo_service.get_branch(
            session, repository_id, branch or repository.default_branch
        )
        commits = await repo_service.commit_history(
            session,
            repository_id=repository_id,
            head_commit_id=current.head_commit_id,
            limit=MAX_HISTORY,
        )
        merges = await merge_service.list_merge_requests(session, repository_id)
        head = await repo_service.get_commit(session, current.head_commit_id)
    except repo_service.RepositoryError as exc:
        return _redirect("/repositories", exc.message, "error")

    return render(
        request,
        "repos/detail.html",
        {
            "user": user,
            "nav": "repositories",
            "repository": repository,
            "branches": branches,
            "branch": current,
            "commits": commits,
            "merges": merges,
            # Sorted so directories read together rather than in insertion order.
            "files": sorted(head.entries, key=lambda entry: entry.path.lower()),
            "editable_types": EDITABLE_TYPES,
            "creatable_types": [(t.value, TYPE_LABELS[t]) for t in CREATABLE_TYPES],
            "error": request.query_params.get("error"),
        },
    )


@router.post("/repositories/{repository_id}/commits")
async def create_commit(
    repository_id: uuid.UUID,
    user: WebUser,
    session: DbSession,
    file: Annotated[UploadFile, File()],
    branch: Annotated[str, Form()],
    message: Annotated[str, Form()] = "",
    expected_head_id: Annotated[uuid.UUID | None, Form()] = None,
):
    back = f"/repositories/{repository_id}?branch={branch}"
    data = await file.read()
    if not data:
        return _redirect(back, "The uploaded file was empty.", "error")

    try:
        repository = await repo_service.get_repository(session, repository_id)
        target = await repo_service.get_branch(session, repository_id, branch)
        if repository.is_folder:
            # Reached only by a hand-made request; the page offers "Add files"
            # instead. Say which one to use rather than failing obscurely deeper
            # down, where a folder has no single format to validate against.
            return _redirect(
                back,
                "This is a folder — use Add files to put a file into it.",
                "error",
            )
        _, created = await repo_service.commit_to_branch(
            session,
            repository=repository,
            branch=target,
            data=data,
            author=user,
            message=message or "Update",
            expected_head_id=expected_head_id,
        )
    except repo_service.RepositoryError as exc:
        await session.rollback()
        return _redirect(back, exc.message, "error")

    await session.commit()
    return _redirect(
        back,
        "Committed." if created else "No changes — that file is identical to the current version.",
        "success" if created else "info",
    )


@router.post("/repositories/{repository_id}/branches")
async def create_branch(
    repository_id: uuid.UUID,
    user: WebUser,
    session: DbSession,
    name: Annotated[str, Form()],
    from_branch: Annotated[str | None, Form()] = None,
):
    try:
        repository = await repo_service.get_repository(session, repository_id)
        created = await repo_service.create_branch(
            session, repository=repository, name=name, author=user, from_branch=from_branch
        )
    except repo_service.RepositoryError as exc:
        await session.rollback()
        return _redirect(f"/repositories/{repository_id}", exc.message, "error")

    await session.commit()
    return _redirect(
        f"/repositories/{repository_id}?branch={created.name}",
        f"Branch {created.name!r} created. Your edits here will not affect other branches.",
    )


@router.post("/repositories/{repository_id}/branches/{branch_name:path}/delete")
async def delete_branch(
    repository_id: uuid.UUID, branch_name: str, _: WebUser, session: DbSession
):
    try:
        repository = await repo_service.get_repository(session, repository_id)
        branch = await repo_service.get_branch(session, repository_id, branch_name)
        await repo_service.delete_branch(session, repository=repository, branch=branch)
    except repo_service.RepositoryError as exc:
        await session.rollback()
        return _redirect(f"/repositories/{repository_id}", exc.message, "error")

    await session.commit()
    return _redirect(f"/repositories/{repository_id}", f"Branch {branch_name!r} deleted.")


# ------------------------------------------------------------- commit + diff


@router.get("/repositories/{repository_id}/commits/{commit_id}")
async def commit_detail(
    request: Request,
    repository_id: uuid.UUID,
    commit_id: uuid.UUID,
    user: WebUser,
    session: DbSession,
):
    try:
        repository = await repo_service.get_repository(session, repository_id)
        commit = await repo_service.get_commit(session, commit_id)
    except repo_service.RepositoryError as exc:
        return _redirect("/repositories", exc.message, "error")

    if commit.repository_id != repository.id:
        return _redirect(f"/repositories/{repository_id}", "Commit not found.", "error")

    parents = [await repo_service.get_commit(session, pid) for pid in commit.parent_ids]
    return render(
        request,
        "repos/commit.html",
        {
            "user": user,
            "nav": "repositories",
            "repository": repository,
            "commit": commit,
            "parents": parents,
            "diff": commit.diff_json,
        },
    )


@router.get("/repositories/{repository_id}/compare")
async def compare(
    request: Request,
    repository_id: uuid.UUID,
    user: WebUser,
    session: DbSession,
    base: str | None = None,
    other: str | None = None,
):
    try:
        repository = await repo_service.get_repository(session, repository_id)
        branches = await repo_service.list_branches(session, repository_id)
    except repo_service.RepositoryError as exc:
        return _redirect("/repositories", exc.message, "error")

    base = base or repository.default_branch
    other = other or next(
        (b.name for b in branches if b.name != base), repository.default_branch
    )

    context = {
        "user": user,
        "nav": "repositories",
        "repository": repository,
        "branches": branches,
        "base": base,
        "other": other,
        "diff": None,
        "error": None,
    }

    try:
        base_commit = await repo_service.resolve_revision(session, repository, base)
        other_commit = await repo_service.resolve_revision(session, repository, other)
        result = await repo_service.diff_commits(
            session,
            repository=repository,
            base_commit_id=base_commit.id,
            other_commit_id=other_commit.id,
        )
        context["diff"] = result.to_dict()
    except repo_service.RepositoryError as exc:
        context["error"] = exc.message

    return render(request, "repos/compare.html", context)


@router.post("/repositories/{repository_id}/revert")
async def revert_document(
    repository_id: uuid.UUID,
    user: WebUser,
    session: DbSession,
    commit: Annotated[str, Form()],
    branch: Annotated[str, Form()] = "",
    message: Annotated[str | None, Form()] = None,
):
    """Put an earlier version back, as a new commit on top."""
    back = f"/repositories/{repository_id}"
    try:
        repository = await repo_service.get_repository(session, repository_id)
        target_branch = await repo_service.get_branch(
            session, repository_id, branch or repository.default_branch
        )
        back = f"/repositories/{repository_id}?branch={quote(target_branch.name)}"
        new_commit, restored = await repo_service.revert_branch_to_commit(
            session,
            repository=repository,
            branch=target_branch,
            reference=commit,
            author=user,
            message=message or None,
        )
    except repo_service.RepositoryError as exc:
        await session.rollback()
        return _redirect(back, exc.message, "error")

    await session.commit()
    return _redirect(
        back,
        f"Reverted to {restored.id.hex[:8]} as commit {new_commit.id.hex[:8]}.",
    )


# ---------------------------------------------------------- in-browser editor


@router.get("/repositories/{repository_id}/edit")
async def edit_document(
    request: Request,
    repository_id: uuid.UUID,
    user: WebUser,
    session: DbSession,
    branch: str | None = None,
    path: str | None = None,
):
    """Open the document in Collabora.

    The page always renders: if editing is not configured or Collabora cannot be
    reached, it explains why and points at the download/upload path, which keeps
    working regardless. A blank iframe with no explanation would look like a bug.
    """
    try:
        repository = await repo_service.get_repository(session, repository_id)
        current = await repo_service.get_branch(
            session, repository_id, branch or repository.default_branch
        )
        head = await repo_service.get_commit(session, current.head_commit_id)
        # A folder needs to know which file; a document has only one, so its path
        # is resolved here rather than asked for.
        entry = repo_service.entry_at(head, path) if path else _sole_entry(head, repository)
    except repo_service.RepositoryError as exc:
        return _redirect(f"/repositories/{repository_id}", exc.message, "error")

    context = {
        "user": user,
        "nav": "repositories",
        "repository": repository,
        "branch": current,
        "entry": entry,
        "error": None,
        "editor_src": None,
        "access_token": None,
        "access_token_ttl": 0,
        "collabora_origin": "",
    }

    if not settings.editing_enabled:
        context["error"] = (
            "In-browser editing is not configured on this server. An administrator "
            "needs to set COLLAB_COLLABORA_PUBLIC_URL and COLLAB_WOPI_HOST_URL."
        )
        return render(request, "repos/edit.html", context)

    try:
        urlsrc = await discovery.editor_url_for(entry.file_type)
    except discovery.DiscoveryError as exc:
        context["error"] = str(exc)
        return render(request, "repos/edit.html", context)

    # Follow whichever loopback spelling the user typed, so the page and the
    # editor iframe are never on two different hostnames.
    collabora_base = _matching_loopback_base(settings.collabora_public_url, request)

    file_id = WopiFileId(
        repository_id=repository.id,
        branch=current.name,
        path=entry.path if repository.is_folder else "",
    )
    # The origin this particular browser is using — an IP for one colleague, a
    # .local name for another. It rides in the token so CheckFileInfo can hand it
    # back to Collabora as PostMessageOrigin.
    browser_origin = _origin(str(request.base_url))
    token, expires_at = create_wopi_token(
        user_id=user.id, file_id=file_id, can_write=True, origin=browser_origin
    )
    wopi_src = f"{settings.wopi_host_url.rstrip('/')}/wopi/files/{file_id.encode()}"

    context.update(
        {
            "editor_src": discovery.build_editor_src(
                urlsrc, wopi_src=wopi_src, public_base=collabora_base
            ),
            "access_token": token,
            # Collabora expects milliseconds since the epoch.
            "access_token_ttl": int(expires_at.timestamp() * 1000),
            # Must be the iframe's real origin: the page compares it against
            # every postMessage it receives.
            "collabora_origin": _origin(collabora_base),
        }
    )
    return render(request, "repos/edit.html", context)


def _sole_entry(commit, repository):  # noqa: ANN001
    """The one file in a document repository, or an error naming the problem."""
    entries = commit.entries
    if len(entries) == 1:
        return entries[0]
    raise repo_service.ValidationError(
        f"{repository.name!r} holds several files; choose one to edit"
    )


def _origin(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


# All of these mean "this machine", but a browser treats them as different hosts.
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}


def _matching_loopback_base(configured: str, request: Request) -> str:
    """Serve the editor from the same loopback name the user typed.

    Opening the app at ``http://localhost:8000`` while the editor iframe points
    at ``http://127.0.0.1:9980`` puts the two on different hosts as far as the
    browser is concerned, and the iframe can be refused outright — reported as a
    bare "127.0.0.1 refused to connect" with nothing to act on.

    Only loopback spellings are swapped for one another. A configured LAN
    address is deliberate and left alone.
    """
    parsed = urlparse(configured or "")
    configured_host = (parsed.hostname or "").lower()
    if configured_host not in LOOPBACK_HOSTS:
        return configured

    request_host = (urlparse(str(request.base_url)).hostname or "").lower()
    if request_host not in LOOPBACK_HOSTS or request_host == configured_host:
        return configured

    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme}://{request_host}{port}"


@router.post("/repositories/{repository_id}/editor-message")
async def set_editor_message(
    repository_id: uuid.UUID,
    user: WebUser,
    session: DbSession,
    branch: Annotated[str, Form()],
    message: Annotated[str, Form()] = "",
):
    """Park a commit message for the editor's next save.

    Called by the editor page immediately before it asks Collabora to save.
    WOPI has no field for a message, so it has to travel separately.
    """
    try:
        repository = await repo_service.get_repository(session, repository_id)
        await repo_service.get_branch(session, repository_id, branch)
    except repo_service.RepositoryError as exc:
        return JSONResponse({"ok": False, "detail": exc.message}, status_code=exc.status_code)

    await save_messages.set_message(
        session,
        repository_id=repository.id,
        branch=branch,
        user_id=user.id,
        message=message,
    )
    await session.commit()
    stored = message.strip()[: save_messages.MAX_MESSAGE_LENGTH]
    return JSONResponse({"ok": True, "message": stored})


# ------------------------------------------------------------------- merges


@router.post("/repositories/{repository_id}/merges")
async def start_merge(
    repository_id: uuid.UUID,
    user: WebUser,
    session: DbSession,
    source: Annotated[str, Form()],
    target: Annotated[str, Form()],
):
    try:
        repository = await repo_service.get_repository(session, repository_id)
        merge, _ = await merge_service.start_merge(
            session,
            repository=repository,
            source_branch=source,
            target_branch=target,
            author=user,
        )
    except repo_service.RepositoryError as exc:
        await session.rollback()
        return _redirect(f"/repositories/{repository_id}", exc.message, "error")

    await session.commit()
    return _redirect(f"/repositories/{repository_id}/merges/{merge.id}")


@router.get("/repositories/{repository_id}/merges/{merge_id}")
async def merge_detail(
    request: Request,
    repository_id: uuid.UUID,
    merge_id: uuid.UUID,
    user: WebUser,
    session: DbSession,
):
    try:
        repository = await repo_service.get_repository(session, repository_id)
        merge = await merge_service.get_merge_request(session, merge_id)
    except repo_service.RepositoryError as exc:
        return _redirect(f"/repositories/{repository_id}", exc.message, "error")

    if merge.repository_id != repository.id:
        return _redirect(f"/repositories/{repository_id}", "Merge not found.", "error")

    data = merge.conflict_data or {}
    conflicts = data.get("conflicts", [])
    return render(
        request,
        "merges/detail.html",
        {
            "user": user,
            "nav": "repositories",
            "repository": repository,
            "merge": merge,
            "conflicts": conflicts,
            "unresolved": sum(1 for c in conflicts if c.get("resolution") is None),
            "fast_forward": bool(data.get("fast_forward")),
            "error": request.query_params.get("error"),
        },
    )


@router.post("/repositories/{repository_id}/merges/{merge_id}/resolve")
async def resolve_merge(
    request: Request,
    repository_id: uuid.UUID,
    merge_id: uuid.UUID,
    user: WebUser,
    session: DbSession,
):
    """Collect the radio/textarea pairs the conflict form posts.

    Fields are named ``choice__<id>`` and ``text__<id>`` because a conflict id is
    not known until the merge is analysed, so the form cannot use fixed names.
    """
    form = await request.form()
    resolutions: dict[str, dict] = {}
    for key, value in form.items():
        if not key.startswith("choice__") or not value:
            continue
        conflict_id = key.removeprefix("choice__")
        entry: dict = {"choice": value}
        if value == "manual":
            entry["text"] = form.get(f"text__{conflict_id}") or ""
        resolutions[conflict_id] = entry

    back = f"/repositories/{repository_id}/merges/{merge_id}"
    if not resolutions:
        return _redirect(back, "Nothing selected.", "info")

    try:
        merge = await merge_service.get_merge_request(session, merge_id)
        await merge_service.resolve_conflicts(
            session, merge=merge, resolutions=resolutions, user=user
        )
    except repo_service.RepositoryError as exc:
        await session.rollback()
        return _redirect(back, exc.message, "error")

    await session.commit()
    return _redirect(back, "Decisions saved.")


@router.post("/repositories/{repository_id}/merges/{merge_id}/complete")
async def complete_merge(
    repository_id: uuid.UUID,
    merge_id: uuid.UUID,
    user: WebUser,
    session: DbSession,
    message: Annotated[str | None, Form()] = None,
):
    back = f"/repositories/{repository_id}/merges/{merge_id}"
    try:
        repository = await repo_service.get_repository(session, repository_id)
        merge = await merge_service.get_merge_request(session, merge_id)
        merge, commit = await merge_service.complete_merge(
            session, repository=repository, merge=merge, author=user, message=message
        )
    except repo_service.RepositoryError as exc:
        await session.rollback()
        return _redirect(back, exc.message, "error")

    await session.commit()
    return _redirect(
        f"/repositories/{repository_id}",
        f"Merged into {merge.target_branch!r}."
        if commit
        else f"Fast-forwarded {merge.target_branch!r}.",
    )


@router.post("/repositories/{repository_id}/merges/{merge_id}/abandon")
async def abandon_merge(
    repository_id: uuid.UUID, merge_id: uuid.UUID, _: WebUser, session: DbSession
):
    back = f"/repositories/{repository_id}/merges/{merge_id}"
    try:
        merge = await merge_service.get_merge_request(session, merge_id)
        await merge_service.abandon_merge(session, merge)
    except repo_service.RepositoryError as exc:
        await session.rollback()
        return _redirect(back, exc.message, "error")

    await session.commit()
    return _redirect(back, "Merge abandoned. Nothing was written.")


# -------------------------------------------------------------------- admin


@router.get("/admin/users")
async def admin_users(request: Request, admin: WebAdmin, session: DbSession):
    users = list(
        (await session.execute(select(User).order_by(User.created_at))).scalars().all()
    )
    return render(
        request,
        "admin/users.html",
        {
            "user": admin,
            "nav": "admin",
            "users": users,
            "pending": [u for u in users if u.status is UserStatus.pending],
            "min_password_length": settings.min_password_length,
            "error": request.query_params.get("error"),
        },
    )


async def _admin_action(session, admin: User, user_id: uuid.UUID, **changes):
    user = await session.get(User, user_id)
    if user is None:
        return _redirect("/admin/users", "User not found.", "error")
    try:
        await auth_service.set_user_state(session, user, acting_admin_id=admin.id, **changes)
    except auth_service.AuthError as exc:
        await session.rollback()
        return _redirect("/admin/users", exc.message, "error")
    await session.commit()
    return None


@router.post("/admin/users/{user_id}/approve")
async def approve_user(user_id: uuid.UUID, admin: WebAdmin, session: DbSession):
    failure = await _admin_action(session, admin, user_id, status=UserStatus.active)
    return failure or _redirect("/admin/users", "Account activated.")


@router.post("/admin/users/{user_id}/disable")
async def disable_user(user_id: uuid.UUID, admin: WebAdmin, session: DbSession):
    failure = await _admin_action(session, admin, user_id, status=UserStatus.disabled)
    return failure or _redirect("/admin/users", "Account disabled and signed out everywhere.")


@router.post("/admin/users/{user_id}/promote")
async def promote_user(user_id: uuid.UUID, admin: WebAdmin, session: DbSession):
    failure = await _admin_action(session, admin, user_id, role=UserRole.admin)
    return failure or _redirect("/admin/users", "Account promoted to administrator.")


@router.post("/admin/users/{user_id}/password")
async def reset_password(
    user_id: uuid.UUID,
    admin: WebAdmin,
    session: DbSession,
    new_password: Annotated[str, Form()],
):
    if len(new_password) < settings.min_password_length:
        return _redirect(
            "/admin/users",
            f"Password must be at least {settings.min_password_length} characters.",
            "error",
        )

    user = await session.get(User, user_id)
    if user is None:
        return _redirect("/admin/users", "User not found.", "error")

    await auth_service.admin_reset_password(session, user, new_password=new_password)
    await session.commit()
    return _redirect(
        "/admin/users", f"Password reset for {user.username}. Their sessions were signed out."
    )
