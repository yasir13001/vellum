"""Tests for the WOPI host.

Collabora is not running in CI, so these drive the protocol directly — which is
the right level anyway: what matters is that this server answers exactly what the
spec says, including the failure codes that make an editor silently refuse to
save when a host gets them wrong.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient

from app.diffing import extract
from app.storage.filetypes import FileType
from app.wopi import discovery
from app.wopi.tokens import (
    WopiFileId,
    WopiFileIdError,
    WopiTokenError,
    create_access_token,
    decode_access_token,
)
from tests.factories import make_docx
from tests.test_repositories_api import create_repo

DISCOVERY_XML = """<?xml version="1.0" encoding="utf-8"?>
<wopi-discovery>
  <net-zone name="external-http">
    <app name="writer" favIconUrl="http://collabora/favicon.ico">
      <action ext="docx" name="view" urlsrc="http://collabora/browser/abc/cool.html?"/>
      <action ext="docx" name="edit" urlsrc="http://collabora/browser/abc/cool.html?"/>
      <action ext="odt" name="edit" urlsrc="http://collabora/browser/abc/cool.html?"/>
    </app>
    <app name="calc">
      <action ext="xlsx" name="edit" urlsrc="http://collabora/browser/abc/cool.html?"/>
    </app>
    <app name="impress">
      <action ext="pptx" name="edit" urlsrc="http://collabora/browser/abc/cool.html?"/>
    </app>
  </net-zone>
</wopi-discovery>
"""


@pytest.fixture(autouse=True)
def clean_discovery_cache():
    discovery.reset_cache()
    yield
    discovery.reset_cache()


# ------------------------------------------------------------ file ids/tokens


def test_file_id_round_trips_awkward_branch_names() -> None:
    """Branch names contain '/' and '.', which cannot go in a path segment raw."""
    for branch in ("main", "feature/alice-review", "release.2026", "a-b_c"):
        identifier = WopiFileId(repository_id=uuid.uuid4(), branch=branch)

        decoded = WopiFileId.decode(identifier.encode())

        assert decoded == identifier
        assert "/" not in identifier.encode()


@pytest.mark.parametrize("value", ["", "not-base64!!", "YWJj", "!!!!"])
def test_malformed_file_ids_are_rejected(value: str) -> None:
    with pytest.raises(WopiFileIdError):
        WopiFileId.decode(value)


def test_token_round_trip() -> None:
    user_id = uuid.uuid4()
    file_id = WopiFileId(repository_id=uuid.uuid4(), branch="main")

    token, expires_at = create_access_token(user_id=user_id, file_id=file_id)
    claims = decode_access_token(token, expected_file_id=file_id)

    assert claims.user_id == user_id
    assert claims.can_write is True
    assert expires_at > datetime.now(UTC)


def test_a_token_for_one_document_cannot_open_another() -> None:
    """Scoping is the whole point of a separate WOPI token."""
    file_id = WopiFileId(repository_id=uuid.uuid4(), branch="main")
    other = WopiFileId(repository_id=uuid.uuid4(), branch="main")
    token, _ = create_access_token(user_id=uuid.uuid4(), file_id=file_id)

    with pytest.raises(WopiTokenError, match="different document"):
        decode_access_token(token, expected_file_id=other)


def test_a_token_for_one_branch_cannot_open_another_branch() -> None:
    repository_id = uuid.uuid4()
    main = WopiFileId(repository_id=repository_id, branch="main")
    feature = WopiFileId(repository_id=repository_id, branch="alice")
    token, _ = create_access_token(user_id=uuid.uuid4(), file_id=main)

    with pytest.raises(WopiTokenError):
        decode_access_token(token, expected_file_id=feature)


def test_a_session_token_is_not_accepted_as_a_wopi_token() -> None:
    """Otherwise the narrow scoping above could be bypassed entirely."""
    from app.core.security import create_access_token as create_session_token

    file_id = WopiFileId(repository_id=uuid.uuid4(), branch="main")
    session_token, _ = create_session_token(uuid.uuid4(), role="admin")

    with pytest.raises(WopiTokenError, match="not a WOPI access token"):
        decode_access_token(session_token, expected_file_id=file_id)


def test_expired_tokens_are_rejected(monkeypatch) -> None:
    from app.config import settings as app_settings

    monkeypatch.setattr(app_settings, "wopi_token_ttl_minutes", -1)
    file_id = WopiFileId(repository_id=uuid.uuid4(), branch="main")
    token, _ = create_access_token(user_id=uuid.uuid4(), file_id=file_id)

    with pytest.raises(WopiTokenError):
        decode_access_token(token, expected_file_id=file_id)


# ------------------------------------------------------------------ discovery


def test_discovery_prefers_the_editing_action() -> None:
    actions = discovery.parse_discovery(DISCOVERY_XML)

    assert actions["docx"].name == "edit"
    assert set(actions) == {"docx", "odt", "xlsx", "pptx"}


def test_unparseable_discovery_is_reported_clearly() -> None:
    with pytest.raises(discovery.DiscoveryError):
        discovery.parse_discovery("<not-xml")
    with pytest.raises(discovery.DiscoveryError):
        discovery.parse_discovery("<wopi-discovery></wopi-discovery>")


def test_editor_src_drops_collaboras_placeholder_query() -> None:
    """The urlsrc ends in an unsubstituted placeholder that Collabora rejects."""
    built = discovery.build_editor_src(
        "http://collabora/browser/abc/cool.html?<ui=UI_LLCC&>",
        wopi_src="http://host:8000/wopi/files/XYZ",
    )

    assert "<" not in built and ">" not in built
    assert built.startswith("http://collabora/browser/abc/cool.html?")
    assert "WOPISrc=http%3A%2F%2Fhost%3A8000%2Fwopi%2Ffiles%2FXYZ" in built


def test_editor_src_is_rewritten_to_the_browser_facing_host() -> None:
    """The reported "refused to connect" bug.

    Collabora builds `urlsrc` from the Host header of the discovery request, and
    discovery is fetched over the internal address — under Docker that is a
    service name the browser cannot resolve. Only the path belongs to Collabora;
    the origin must be the one a browser can reach.
    """
    from_internal_discovery = "http://collabora:9980/browser/2229109277/cool.html?"

    built = discovery.build_editor_src(
        from_internal_discovery,
        wopi_src="http://192.168.1.50:8000/wopi/files/XYZ",
        public_base="http://192.168.1.50:9980",
    )

    assert built.startswith("http://192.168.1.50:9980/browser/2229109277/cool.html?")
    assert "collabora:9980" not in built, "the internal service name must not reach the browser"


def test_editor_src_preserves_the_build_path_and_scheme_when_rewriting() -> None:
    built = discovery.build_editor_src(
        "http://collabora:9980/browser/deadbeef/cool.html?",
        wopi_src="https://docs.office.local/wopi/files/XYZ",
        public_base="https://docs.office.local:9980/",
    )

    assert built.startswith("https://docs.office.local:9980/browser/deadbeef/cool.html?")


def test_editor_src_without_a_public_base_is_left_alone() -> None:
    """Single-host setups where internal and public are the same address."""
    built = discovery.build_editor_src(
        "http://127.0.0.1:9980/browser/abc/cool.html?",
        wopi_src="http://127.0.0.1:8000/wopi/files/XYZ",
    )

    assert built.startswith("http://127.0.0.1:9980/browser/abc/cool.html?")


# ------------------------------------------------------------------ protocol


async def wopi_setup(client: AsyncClient, admin: dict, *, branch: str = "main"):
    repo = await create_repo(client, admin["headers"], data=make_docx(["Original text."]))
    repository_id = repo["repository"]["id"]
    if branch != "main":
        await client.post(
            f"/api/repositories/{repository_id}/branches",
            headers=admin["headers"],
            json={"name": branch},
        )
    file_id = WopiFileId(repository_id=uuid.UUID(repository_id), branch=branch)
    token, _ = create_access_token(user_id=uuid.UUID(admin["user"]["id"]), file_id=file_id)
    return repository_id, file_id.encode(), token


async def test_check_file_info_reports_the_document(client: AsyncClient, admin: dict) -> None:
    _, file_id, token = await wopi_setup(client, admin)

    response = await client.get(f"/wopi/files/{file_id}?access_token={token}")

    assert response.status_code == 200
    body = response.json()
    assert body["BaseFileName"] == "Q3 Report.docx"
    assert body["UserCanWrite"] is True
    assert body["SupportsLocks"] is True
    assert body["UserFriendlyName"] == admin["user"]["username"]
    assert body["Size"] > 0


async def test_version_changes_when_the_document_changes(
    client: AsyncClient, admin: dict
) -> None:
    """Collabora caches on Version; a stale one serves an out-of-date document."""
    repository_id, file_id, token = await wopi_setup(client, admin)
    before = (await client.get(f"/wopi/files/{file_id}?access_token={token}")).json()["Version"]

    await client.post(
        f"/wopi/files/{file_id}/contents?access_token={token}", content=make_docx(["Changed."])
    )

    after = (await client.get(f"/wopi/files/{file_id}?access_token={token}")).json()["Version"]
    assert after != before


async def test_get_file_returns_the_current_bytes(client: AsyncClient, admin: dict) -> None:
    data = make_docx(["Fetch me."])
    repo = await create_repo(client, admin["headers"], data=data)
    file_id = WopiFileId(
        repository_id=uuid.UUID(repo["repository"]["id"]), branch="main"
    ).encode()
    token, _ = create_access_token(
        user_id=uuid.UUID(admin["user"]["id"]),
        file_id=WopiFileId(repository_id=uuid.UUID(repo["repository"]["id"]), branch="main"),
    )

    response = await client.get(f"/wopi/files/{file_id}/contents?access_token={token}")

    assert response.status_code == 200
    assert response.content == data


async def test_put_file_creates_a_commit(client: AsyncClient, admin: dict) -> None:
    """The integration that makes this a versioned editor rather than a plain one."""
    repository_id, file_id, token = await wopi_setup(client, admin)

    response = await client.post(
        f"/wopi/files/{file_id}/contents?access_token={token}",
        # A small edit to the existing sentence, so the diff engine pairs it as a
        # modification — which is what an editor save normally looks like.
        content=make_docx(["Original text, revised."]),
    )

    assert response.status_code == 200
    history = (
        await client.get(f"/api/repositories/{repository_id}/commits", headers=admin["headers"])
    ).json()
    assert len(history) == 2
    assert "Collabora" in history[0]["message"]
    assert history[0]["diff_summary"]["summary"]["modified"] == 1
    assert history[0]["author"]["username"] == admin["user"]["username"]


async def test_saved_content_is_what_comes_back_out(client: AsyncClient, admin: dict) -> None:
    repository_id, file_id, token = await wopi_setup(client, admin)

    await client.post(
        f"/wopi/files/{file_id}/contents?access_token={token}",
        content=make_docx(["Line one.", "Line two."]),
    )

    download = await client.get(
        f"/api/repositories/{repository_id}/content", headers=admin["headers"]
    )
    assert [b.text for b in extract(download.content, FileType.docx).blocks] == [
        "Line one.",
        "Line two.",
    ]


async def test_repeated_identical_saves_do_not_pile_up_commits(
    client: AsyncClient, admin: dict
) -> None:
    """Collabora autosaves frequently; unchanged saves must not spam history."""
    repository_id, file_id, token = await wopi_setup(client, admin)
    edited = make_docx(["Edited once."])

    for _ in range(3):
        response = await client.post(
            f"/wopi/files/{file_id}/contents?access_token={token}", content=edited
        )
        assert response.status_code == 200

    history = (
        await client.get(f"/api/repositories/{repository_id}/commits", headers=admin["headers"])
    ).json()
    assert len(history) == 2


async def test_put_file_returns_the_json_body_the_spec_requires(
    client: AsyncClient, admin: dict
) -> None:
    """A bare 200 makes Collabora log 'Invalid or missing JSON in PutFile response'."""
    _, file_id, token = await wopi_setup(client, admin)

    response = await client.post(
        f"/wopi/files/{file_id}/contents?access_token={token}",
        content=make_docx(["Saved with a body."]),
    )

    assert response.status_code == 200
    assert "LastModifiedTime" in response.json()
    assert response.headers["X-WOPI-ItemVersion"]


async def test_post_message_origin_is_the_browser_origin_not_the_callback_url(
    client: AsyncClient, admin: dict, monkeypatch
) -> None:
    """These are different addresses by design.

    ``wopi_host_url`` is how Collabora reaches this server; the browser may be on
    a completely different origin (an IP vs a .local name). Returning the wrong
    one silently blocks every message between the host page and the editor.
    """
    from app.config import settings as app_settings

    monkeypatch.setattr(app_settings, "wopi_host_url", "http://host.docker.internal:8000")

    repository_id, file_id_str, _ = await wopi_setup(client, admin)
    file_id = WopiFileId(repository_id=uuid.UUID(repository_id), branch="main")
    token, _ = create_access_token(
        user_id=uuid.UUID(admin["user"]["id"]),
        file_id=file_id,
        origin="http://192.168.1.50:8000",
    )

    body = (await client.get(f"/wopi/files/{file_id_str}?access_token={token}")).json()

    assert body["PostMessageOrigin"] == "http://192.168.1.50:8000"


async def test_post_message_origin_falls_back_when_the_token_has_none(
    client: AsyncClient, admin: dict, monkeypatch
) -> None:
    from app.config import settings as app_settings

    monkeypatch.setattr(app_settings, "wopi_host_url", "http://fallback:8000")
    _, file_id, token = await wopi_setup(client, admin)

    body = (await client.get(f"/wopi/files/{file_id}?access_token={token}")).json()

    assert body["PostMessageOrigin"] == "http://fallback:8000"


# ------------------------------------------------- commit messages from the editor


async def set_message(client: AsyncClient, admin: dict, repository_id: str, message: str):
    """Park a message the way the editor page does, using the cookie session."""
    client.cookies.set("access_token", admin["tokens"]["access_token"])
    return await client.post(
        f"/repositories/{repository_id}/editor-message",
        data={"branch": "main", "message": message},
    )


async def test_a_typed_message_becomes_the_commit_message(
    client: AsyncClient, admin: dict
) -> None:
    """WOPI carries no message field, so it has to travel separately."""
    repository_id, file_id, token = await wopi_setup(client, admin)

    parked = await set_message(client, admin, repository_id, "Corrected the delivery terms")
    assert parked.status_code == 200

    await client.post(
        f"/wopi/files/{file_id}/contents?access_token={token}",
        content=make_docx(["Original text, revised."]),
    )

    history = (
        await client.get(f"/api/repositories/{repository_id}/commits", headers=admin["headers"])
    ).json()
    assert history[0]["message"] == "Corrected the delivery terms"


async def test_a_message_is_used_once_and_not_reapplied_to_the_next_save(
    client: AsyncClient, admin: dict
) -> None:
    """Autosave must not keep restamping an old description onto new edits."""
    repository_id, file_id, token = await wopi_setup(client, admin)
    await set_message(client, admin, repository_id, "Deliberate edit")

    await client.post(
        f"/wopi/files/{file_id}/contents?access_token={token}",
        content=make_docx(["First revision."]),
    )
    await client.post(
        f"/wopi/files/{file_id}/contents?access_token={token}",
        content=make_docx(["Second revision, autosaved."]),
    )

    history = (
        await client.get(f"/api/repositories/{repository_id}/commits", headers=admin["headers"])
    ).json()
    assert history[1]["message"] == "Deliberate edit"
    assert "Collabora" in history[0]["message"], "the autosave falls back to the default"


async def test_saves_without_a_message_use_the_default(
    client: AsyncClient, admin: dict
) -> None:
    repository_id, file_id, token = await wopi_setup(client, admin)

    await client.post(
        f"/wopi/files/{file_id}/contents?access_token={token}",
        content=make_docx(["No message given."]),
    )

    history = (
        await client.get(f"/api/repositories/{repository_id}/commits", headers=admin["headers"])
    ).json()
    assert history[0]["message"] == f"Edited in Collabora by {admin['user']['username']}"


async def test_an_empty_message_clears_a_previously_parked_one(
    client: AsyncClient, admin: dict
) -> None:
    """Clearing the box must not silently reuse what was typed before."""
    repository_id, file_id, token = await wopi_setup(client, admin)
    await set_message(client, admin, repository_id, "Typed then cleared")
    await set_message(client, admin, repository_id, "   ")

    await client.post(
        f"/wopi/files/{file_id}/contents?access_token={token}",
        content=make_docx(["Edited anyway."]),
    )

    history = (
        await client.get(f"/api/repositories/{repository_id}/commits", headers=admin["headers"])
    ).json()
    assert "Collabora" in history[0]["message"]


async def test_one_users_message_is_not_taken_by_another(
    client: AsyncClient, admin: dict, db
) -> None:
    """Two people editing the same document must not swap descriptions."""
    from app.models.user import User, UserRole, UserStatus
    from app.services import save_messages

    repository_id, file_id, token = await wopi_setup(client, admin)

    colleague = User(
        username="colleague",
        email="colleague@office.local",
        password_hash="x",
        role=UserRole.user,
        status=UserStatus.active,
    )
    db.add(colleague)
    await db.flush()

    await save_messages.set_message(
        db,
        repository_id=uuid.UUID(repository_id),
        branch="main",
        user_id=colleague.id,
        message="Someone else's message",
    )
    await db.commit()

    await client.post(
        f"/wopi/files/{file_id}/contents?access_token={token}",
        content=make_docx(["My own edit."]),
    )

    history = (
        await client.get(f"/api/repositories/{repository_id}/commits", headers=admin["headers"])
    ).json()
    assert "Collabora" in history[0]["message"], "the other user's message must not be consumed"


async def test_a_long_message_is_truncated_rather_than_rejected(
    client: AsyncClient, admin: dict
) -> None:
    repository_id, _, _ = await wopi_setup(client, admin)

    response = await set_message(client, admin, repository_id, "x" * 900)

    assert response.status_code == 200
    assert len(response.json()["message"]) == 500


async def test_empty_saves_are_refused(client: AsyncClient, admin: dict) -> None:
    _, file_id, token = await wopi_setup(client, admin)

    response = await client.post(
        f"/wopi/files/{file_id}/contents?access_token={token}", content=b""
    )

    assert response.status_code == 400


# --------------------------------------------------------------------- auth


async def test_requests_without_a_token_are_unauthorized(
    client: AsyncClient, admin: dict
) -> None:
    _, file_id, _ = await wopi_setup(client, admin)

    assert (await client.get(f"/wopi/files/{file_id}")).status_code == 401
    assert (
        await client.get(f"/wopi/files/{file_id}/contents?access_token=rubbish")
    ).status_code == 401


async def test_a_token_for_another_document_is_refused(
    client: AsyncClient, admin: dict
) -> None:
    _, first_file_id, _ = await wopi_setup(client, admin)
    other = await create_repo(client, admin["headers"], name="Other", data=make_docx(["Other."]))
    other_token, _ = create_access_token(
        user_id=uuid.UUID(admin["user"]["id"]),
        file_id=WopiFileId(
            repository_id=uuid.UUID(other["repository"]["id"]), branch="main"
        ),
    )

    response = await client.get(f"/wopi/files/{first_file_id}?access_token={other_token}")

    assert response.status_code == 401


async def test_unknown_documents_are_not_found(client: AsyncClient, admin: dict) -> None:
    missing = WopiFileId(repository_id=uuid.uuid4(), branch="main")
    token, _ = create_access_token(user_id=uuid.UUID(admin["user"]["id"]), file_id=missing)

    response = await client.get(f"/wopi/files/{missing.encode()}?access_token={token}")

    assert response.status_code == 404


async def test_a_read_only_token_cannot_save(client: AsyncClient, admin: dict) -> None:
    repo = await create_repo(client, admin["headers"], data=make_docx(["Read only."]))
    file_id = WopiFileId(repository_id=uuid.UUID(repo["repository"]["id"]), branch="main")
    token, _ = create_access_token(
        user_id=uuid.UUID(admin["user"]["id"]), file_id=file_id, can_write=False
    )

    info = await client.get(f"/wopi/files/{file_id.encode()}?access_token={token}")
    save = await client.post(
        f"/wopi/files/{file_id.encode()}/contents?access_token={token}",
        content=make_docx(["Sneaky edit."]),
    )

    assert info.json()["UserCanWrite"] is False
    assert save.status_code == 404


# -------------------------------------------------------------------- locks


async def lock_call(client, file_id, token, override, lock=None, old_lock=None):
    headers = {"X-WOPI-Override": override}
    if lock is not None:
        headers["X-WOPI-Lock"] = lock
    if old_lock is not None:
        headers["X-WOPI-OldLock"] = old_lock
    return await client.post(f"/wopi/files/{file_id}?access_token={token}", headers=headers)


async def test_lock_unlock_cycle(client: AsyncClient, admin: dict) -> None:
    _, file_id, token = await wopi_setup(client, admin)

    assert (await lock_call(client, file_id, token, "LOCK", "LOCK-1")).status_code == 200

    held = await lock_call(client, file_id, token, "GET_LOCK")
    assert held.headers["X-WOPI-Lock"] == "LOCK-1"

    assert (await lock_call(client, file_id, token, "REFRESH_LOCK", "LOCK-1")).status_code == 200
    assert (await lock_call(client, file_id, token, "UNLOCK", "LOCK-1")).status_code == 200

    released = await lock_call(client, file_id, token, "GET_LOCK")
    assert released.headers["X-WOPI-Lock"] == ""


async def test_relocking_with_the_same_value_is_a_refresh_not_a_conflict(
    client: AsyncClient, admin: dict
) -> None:
    _, file_id, token = await wopi_setup(client, admin)
    await lock_call(client, file_id, token, "LOCK", "LOCK-1")

    again = await lock_call(client, file_id, token, "LOCK", "LOCK-1")

    assert again.status_code == 200


async def test_a_competing_lock_conflicts_and_reports_the_current_holder(
    client: AsyncClient, admin: dict
) -> None:
    """WOPI requires the existing lock in the response, or clients cannot recover."""
    _, file_id, token = await wopi_setup(client, admin)
    await lock_call(client, file_id, token, "LOCK", "LOCK-1")

    response = await lock_call(client, file_id, token, "LOCK", "LOCK-2")

    assert response.status_code == 409
    assert response.headers["X-WOPI-Lock"] == "LOCK-1"


async def test_unlocking_with_the_wrong_value_conflicts(
    client: AsyncClient, admin: dict
) -> None:
    _, file_id, token = await wopi_setup(client, admin)
    await lock_call(client, file_id, token, "LOCK", "LOCK-1")

    response = await lock_call(client, file_id, token, "UNLOCK", "WRONG")

    assert response.status_code == 409
    assert response.headers["X-WOPI-Lock"] == "LOCK-1"


async def test_refreshing_a_lock_that_is_gone_conflicts_with_an_empty_lock(
    client: AsyncClient, admin: dict
) -> None:
    _, file_id, token = await wopi_setup(client, admin)

    response = await lock_call(client, file_id, token, "REFRESH_LOCK", "LOCK-1")

    assert response.status_code == 409
    assert response.headers["X-WOPI-Lock"] == ""


async def test_unlock_and_relock_swaps_the_lock(client: AsyncClient, admin: dict) -> None:
    _, file_id, token = await wopi_setup(client, admin)
    await lock_call(client, file_id, token, "LOCK", "OLD")

    swapped = await lock_call(client, file_id, token, "LOCK", "NEW", old_lock="OLD")

    assert swapped.status_code == 200
    assert (await lock_call(client, file_id, token, "GET_LOCK")).headers["X-WOPI-Lock"] == "NEW"


async def test_saving_while_another_session_holds_the_lock_is_refused(
    client: AsyncClient, admin: dict
) -> None:
    repository_id, file_id, token = await wopi_setup(client, admin)
    await lock_call(client, file_id, token, "LOCK", "SOMEONE-ELSE")

    response = await client.post(
        f"/wopi/files/{file_id}/contents?access_token={token}",
        headers={"X-WOPI-Lock": "MINE"},
        content=make_docx(["Should not land."]),
    )

    assert response.status_code == 409
    assert response.headers["X-WOPI-Lock"] == "SOMEONE-ELSE"
    history = (
        await client.get(f"/api/repositories/{repository_id}/commits", headers=admin["headers"])
    ).json()
    assert len(history) == 1, "the refused save must not have created a commit"


async def test_saving_with_the_matching_lock_succeeds(
    client: AsyncClient, admin: dict
) -> None:
    _, file_id, token = await wopi_setup(client, admin)
    await lock_call(client, file_id, token, "LOCK", "MINE")

    response = await client.post(
        f"/wopi/files/{file_id}/contents?access_token={token}",
        headers={"X-WOPI-Lock": "MINE"},
        content=make_docx(["Saved by the lock holder."]),
    )

    assert response.status_code == 200


async def test_an_expired_lock_does_not_block_a_new_editor(
    client: AsyncClient, admin: dict, db
) -> None:
    """A browser that died must not lock a document permanently."""
    from sqlalchemy import select

    from app.models.lock import EditorLock

    _, file_id, token = await wopi_setup(client, admin)
    await lock_call(client, file_id, token, "LOCK", "STALE")

    lock = (await db.execute(select(EditorLock))).scalar_one()
    lock.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    await db.commit()

    response = await lock_call(client, file_id, token, "LOCK", "FRESH")

    assert response.status_code == 200


async def test_save_as_and_rename_are_declined(client: AsyncClient, admin: dict) -> None:
    """Both would create a document outside the repository's history."""
    _, file_id, token = await wopi_setup(client, admin)

    for override in ("PUT_RELATIVE", "RENAME_FILE"):
        response = await lock_call(client, file_id, token, override, "LOCK-1")
        assert response.status_code == 501, override


# ------------------------------------------------- full editing session replay


async def test_a_complete_editing_session_in_the_order_collabora_performs_it(
    client: AsyncClient, admin: dict
) -> None:
    """The whole handshake end to end.

    Collabora is not available in CI, so the exact call sequence it makes when a
    user opens, edits and closes a document is replayed against the real app:
    CheckFileInfo, GetFile, Lock, PutFile, CheckFileInfo again, Unlock.
    """
    repository_id, file_id, token = await wopi_setup(client, admin)
    query = f"?access_token={token}"

    # 1. The editor asks what the file is and whether it may be written.
    info = await client.get(f"/wopi/files/{file_id}{query}")
    assert info.status_code == 200
    assert info.json()["UserCanWrite"] is True
    original_version = info.json()["Version"]

    # 2. It fetches the bytes.
    fetched = await client.get(f"/wopi/files/{file_id}/contents{query}")
    assert fetched.status_code == 200
    assert extract(fetched.content, FileType.docx).blocks[0].text == "Original text."

    # 3. It takes a lock for the editing session.
    lock_value = "collabora-session-1"
    assert (await lock_call(client, file_id, token, "LOCK", lock_value)).status_code == 200

    # 4. The user edits; the editor autosaves.
    saved = await client.post(
        f"/wopi/files/{file_id}/contents{query}",
        headers={"X-WOPI-Lock": lock_value},
        content=make_docx(["Original text, now edited in the browser."]),
    )
    assert saved.status_code == 200

    # 5. It re-checks the file; Version must have moved or it serves a stale copy.
    refreshed = await client.get(f"/wopi/files/{file_id}{query}")
    assert refreshed.json()["Version"] != original_version

    # 6. The user closes the document and the lock is released.
    assert (await lock_call(client, file_id, token, "UNLOCK", lock_value)).status_code == 200
    assert (await lock_call(client, file_id, token, "GET_LOCK")).headers["X-WOPI-Lock"] == ""

    # The edit is now an ordinary commit with an ordinary diff.
    history = (
        await client.get(f"/api/repositories/{repository_id}/commits", headers=admin["headers"])
    ).json()
    assert len(history) == 2
    assert history[0]["diff_summary"]["summary"]["modified"] == 1
    download = await client.get(
        f"/api/repositories/{repository_id}/content", headers=admin["headers"]
    )
    assert [b.text for b in extract(download.content, FileType.docx).blocks] == [
        "Original text, now edited in the browser."
    ]


async def test_the_editor_page_embeds_a_token_that_actually_works(
    client: AsyncClient, admin: dict, monkeypatch
) -> None:
    """Ties the browser-facing page to the protocol endpoints.

    The iframe is launched with a WOPISrc and an access token; if either is built
    wrong the editor opens to an error that is painful to debug. This asserts the
    page's own values authenticate against the real WOPI endpoint.
    """
    import re

    from app.config import settings as app_settings

    # Deliberately three different addresses, as a real Docker deployment has:
    # the browser reaches Collabora on the LAN IP, this server reaches it by
    # service name (what DISCOVERY_XML returns), and Collabora reaches us by yet
    # another. Setting them all the same hid a real bug.
    monkeypatch.setattr(app_settings, "collabora_public_url", "http://192.168.1.50:9980")
    monkeypatch.setattr(app_settings, "collabora_internal_url", "http://collabora:9980")
    monkeypatch.setattr(app_settings, "wopi_host_url", "http://host.docker.internal:8000")

    async def fake_actions(*_args, **_kwargs):
        return discovery.parse_discovery(DISCOVERY_XML)

    monkeypatch.setattr(discovery, "get_actions", fake_actions)

    repo = await create_repo(client, admin["headers"], data=make_docx(["Editable."]))
    client.cookies.set("access_token", admin["tokens"]["access_token"])

    page = await client.get(f"/repositories/{repo['repository']['id']}/edit")

    assert page.status_code == 200
    assert "not configured" not in page.text
    # The iframe must point at the browser-reachable host, never the internal one.
    assert "http://192.168.1.50:9980/browser/abc/cool.html" in page.text
    assert "http://collabora/browser" not in page.text
    assert "WOPISrc=http%3A%2F%2Fhost.docker.internal%3A8000%2Fwopi%2Ffiles%2F" in page.text

    # The token is POSTed, never placed in the URL, so it stays out of history,
    # referrer headers and access logs.
    embedded = re.search(r'name="access_token" value="([^"]+)"', page.text).group(1)
    assert embedded not in str(page.url)

    wopi_src = re.search(r"WOPISrc=([^&\"]+)", page.text).group(1)
    from urllib.parse import unquote

    file_path = unquote(wopi_src).split("/wopi/")[1]

    check = await client.get(f"/wopi/{file_path}?access_token={embedded}")

    assert check.status_code == 200, "the page's own WOPISrc and token must authenticate"
    assert check.json()["BaseFileName"].endswith(".docx")


# ------------------------------------------------------------------- status


class _FakeRequest:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url


@pytest.mark.parametrize(
    ("configured", "browser_at", "expected"),
    [
        # The reported fault: opening the app at localhost while the editor was
        # pinned to 127.0.0.1 put the two on different hosts.
        ("http://127.0.0.1:9980", "http://localhost:8000/", "http://localhost:9980"),
        ("http://localhost:9980", "http://127.0.0.1:8000/", "http://127.0.0.1:9980"),
        # Same spelling already: nothing to do.
        ("http://127.0.0.1:9980", "http://127.0.0.1:8000/", "http://127.0.0.1:9980"),
        # A configured LAN address is deliberate and must survive untouched.
        ("http://192.168.1.50:9980", "http://localhost:8000/", "http://192.168.1.50:9980"),
        ("http://192.168.1.50:9980", "http://192.168.1.50:8000/", "http://192.168.1.50:9980"),
        # Reached over the LAN but configured for loopback: still wrong, but not
        # something this rule can repair, so it must not invent an answer.
        ("http://127.0.0.1:9980", "http://192.168.1.50:8000/", "http://127.0.0.1:9980"),
    ],
)
def test_the_editor_follows_the_loopback_name_the_user_typed(
    configured: str, browser_at: str, expected: str
) -> None:
    from app.web.routes import _matching_loopback_base

    assert _matching_loopback_base(configured, _FakeRequest(browser_at)) == expected


@pytest.mark.parametrize(
    "wopi_host", ["http://127.0.0.1:8000", "http://localhost:8000", "http://0.0.0.0:8000"]
)
def test_a_loopback_callback_address_is_flagged(monkeypatch, wopi_host: str) -> None:
    """Collabora reports this as "Unauthorized WOPI host", which explains nothing."""
    from app.config import settings as app_settings
    from app.wopi.routes import configuration_warnings

    monkeypatch.setattr(app_settings, "wopi_host_url", wopi_host)

    warnings = configuration_warnings()

    assert len(warnings) == 1
    assert "Unauthorized WOPI host" in warnings[0]
    assert "host.docker.internal" in warnings[0]


@pytest.mark.parametrize(
    "wopi_host", ["http://host.docker.internal:8000", "http://192.168.1.50:8000"]
)
def test_a_routable_callback_address_is_not_flagged(monkeypatch, wopi_host: str) -> None:
    from app.config import settings as app_settings
    from app.wopi.routes import configuration_warnings

    monkeypatch.setattr(app_settings, "wopi_host_url", wopi_host)

    assert configuration_warnings() == []


async def test_status_explains_when_editing_is_not_configured(
    client: AsyncClient,
) -> None:
    response = await client.get("/wopi/status")

    assert response.status_code == 200
    body = response.json()
    assert body["enabled"] is False
    assert "COLLAB_COLLABORA_PUBLIC_URL" in body["reason"]


async def test_editor_page_explains_itself_when_editing_is_unconfigured(
    client: AsyncClient, admin: dict
) -> None:
    """A blank iframe with no explanation would just look broken."""
    repo = await create_repo(client, admin["headers"], data=make_docx(["Text."]))
    # The editor page is part of the cookie-session UI, not the bearer-token API.
    client.cookies.set("access_token", admin["tokens"]["access_token"])

    response = await client.get(f"/repositories/{repo['repository']['id']}/edit")

    assert response.status_code == 200
    assert "not configured" in response.text
    assert "download" in response.text.lower(), "the fallback path must be offered"
