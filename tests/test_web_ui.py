"""Integration tests for the server-rendered UI.

Driven the way a browser drives it: form posts, cookies, and redirects followed.
The assertions are about what a person would see and be able to do, not about
markup details that will churn.
"""

from __future__ import annotations

import re

import pytest
from httpx import ASGITransport, AsyncClient

from app.diffing import extract
from app.storage.filetypes import FileType
from tests.factories import make_docx

REPO_ID = re.compile(r"/repositories/([0-9a-f-]{36})")
MERGE_ID = re.compile(r"/merges/([0-9a-f-]{36})")
HEAD_INPUT = re.compile(r'name="expected_head_id" value="([0-9a-f-]{36})"')
CONFLICT_FIELD = re.compile(r'name="choice__(c\d+)"')

CREDENTIALS = {
    "username": "alice",
    "email": "alice@office.local",
    "password": "correct-horse-battery",
    "display_name": "Alice Ng",
}


@pytest.fixture
def application(session_factory):
    """One app instance per test, bound to that test's database."""
    from app.db import get_session
    from app.main import create_app

    app = create_app()

    async def _override():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = _override
    return app


@pytest.fixture
def open_browser(application):
    """Factory for independent browser sessions against the same server.

    Several tests need a second person signed in at the same time, and cookie
    jars must not be shared between them.
    """
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _open():
        async with AsyncClient(
            transport=ASGITransport(app=application),
            base_url="http://testserver",
            follow_redirects=True,
        ) as client:
            yield client

    return _open


@pytest.fixture
async def browser(open_browser) -> AsyncClient:
    """A client that behaves like a browser: keeps cookies, follows redirects."""
    async with open_browser() as client:
        yield client


@pytest.fixture
async def signed_in(browser: AsyncClient) -> AsyncClient:
    response = await browser.post("/register", data=CREDENTIALS)
    assert "Documents" in response.text
    return browser


async def make_document(client: AsyncClient, paragraphs: list[str], name="Q3 Report") -> str:
    response = await client.post(
        "/repositories",
        files={"file": ("Q3_Report.docx", make_docx(paragraphs))},
        data={"name": name},
    )
    assert response.status_code == 200, response.text
    return REPO_ID.search(str(response.url)).group(1)


async def head_of(client: AsyncClient, repo_id: str, branch: str) -> str:
    page = await client.get(f"/repositories/{repo_id}?branch={branch}")
    return HEAD_INPUT.search(page.text).group(1)


async def commit(
    client: AsyncClient, repo_id: str, branch: str, paragraphs: list[str], message: str
):
    return await client.post(
        f"/repositories/{repo_id}/commits",
        files={"file": ("q.docx", make_docx(paragraphs))},
        data={
            "branch": branch,
            "message": message,
            "expected_head_id": await head_of(client, repo_id, branch),
        },
    )


# ------------------------------------------------------------------- sessions


async def test_signed_out_visitors_are_sent_to_the_login_form(browser: AsyncClient) -> None:
    response = await browser.get("/repositories")

    assert "/login" in str(response.url)
    assert "Sign in" in response.text


async def test_first_visitor_is_told_they_will_become_the_administrator(
    browser: AsyncClient,
) -> None:
    response = await browser.get("/login")

    assert "first one created becomes the administrator" in response.text


async def test_registering_signs_you_in(browser: AsyncClient) -> None:
    response = await browser.post("/register", data=CREDENTIALS)

    assert "/repositories" in str(response.url)
    assert "Alice Ng" in response.text
    assert 'href="/admin/users"' in response.text, "the first user is an admin"


async def test_registration_errors_are_shown_on_the_form(browser: AsyncClient) -> None:
    response = await browser.post(
        "/register", data={"username": "al", "email": "a@b.local", "password": "correct-horse"}
    )

    assert response.status_code == 422
    assert "Create an account" in response.text, "the form is redisplayed, not a raw error"


async def test_wrong_password_redisplays_the_login_form(signed_in: AsyncClient) -> None:
    await signed_in.post("/logout")

    response = await signed_in.post(
        "/login", data={"identifier": "alice", "password": "wrong-password"}
    )

    assert response.status_code == 401
    assert "invalid username or password" in response.text


async def test_logout_ends_the_session(signed_in: AsyncClient) -> None:
    await signed_in.post("/logout")

    response = await signed_in.get("/repositories")

    assert "Sign in" in response.text


async def test_an_expired_access_token_is_refreshed_without_signing_the_user_out(
    signed_in: AsyncClient,
) -> None:
    """Access tokens are short-lived; the UI must not log people out every 30 minutes."""
    await make_document(signed_in, ["Content."])
    signed_in.cookies.delete("access_token")

    response = await signed_in.get("/repositories")

    assert response.status_code == 200
    assert "Q3 Report" in response.text
    assert signed_in.cookies.get("access_token"), "a fresh access cookie should be issued"


async def test_a_dead_refresh_token_lands_on_login_rather_than_looping(
    signed_in: AsyncClient,
) -> None:
    signed_in.cookies.delete("access_token")
    signed_in.cookies.set("refresh_token", "not-a-real-token")

    response = await signed_in.get("/repositories")

    assert "Sign in" in response.text
    assert "expired" in response.text


async def test_the_next_parameter_cannot_be_used_as_an_open_redirect(
    browser: AsyncClient,
) -> None:
    response = await browser.post(
        "/login",
        data={
            "identifier": CREDENTIALS["username"],
            "password": CREDENTIALS["password"],
            "next": "https://evil.example.com/phish",
        },
    )

    assert "evil.example.com" not in str(response.url)


# ----------------------------------------------------------------- documents


async def test_creating_and_listing_a_document(signed_in: AsyncClient) -> None:
    await make_document(signed_in, ["Intro.", "Body."])

    listing = await signed_in.get("/repositories")

    assert "Q3 Report" in listing.text
    assert ".docx" in listing.text


async def test_upload_errors_are_shown_on_the_page(signed_in: AsyncClient) -> None:
    response = await signed_in.post(
        "/repositories", files={"file": ("notes.txt", b"plain text")}, data={"name": "Notes"}
    )

    assert "unsupported file type" in response.text


async def test_committing_a_new_version_shows_it_in_history(signed_in: AsyncClient) -> None:
    repo_id = await make_document(signed_in, ["First draft."])

    response = await commit(signed_in, repo_id, "main", ["Second draft."], "revise the draft")

    assert "Committed" in response.text
    assert "revise the draft" in response.text


async def test_an_unchanged_upload_is_reported_as_no_change(signed_in: AsyncClient) -> None:
    paragraphs = ["Unchanged."]
    repo_id = await make_document(signed_in, paragraphs)

    response = await commit(signed_in, repo_id, "main", paragraphs, "same again")

    assert "No changes" in response.text


async def test_a_concurrent_save_is_refused_with_an_explanation(
    signed_in: AsyncClient,
) -> None:
    """Two people editing from the same version: the second must not overwrite silently."""
    repo_id = await make_document(signed_in, ["Original."])
    stale_head = await head_of(signed_in, repo_id, "main")
    await commit(signed_in, repo_id, "main", ["First edit."], "first")

    response = await signed_in.post(
        f"/repositories/{repo_id}/commits",
        files={"file": ("q.docx", make_docx(["Second edit."]))},
        data={"branch": "main", "message": "second", "expected_head_id": stale_head},
    )

    assert "moved on" in response.text
    assert "second" not in response.text, "the rejected save must not reach history"


# ------------------------------------------------------------------ branches


async def test_branching_and_switching_view(signed_in: AsyncClient) -> None:
    repo_id = await make_document(signed_in, ["Shared."])

    created = await signed_in.post(
        f"/repositories/{repo_id}/branches", data={"name": "alice-review", "from_branch": "main"}
    )
    assert "alice-review" in created.text

    await commit(signed_in, repo_id, "alice-review", ["Shared.", "A branch line."], "add a line")

    on_branch = await signed_in.get(f"/repositories/{repo_id}?branch=alice-review")
    on_main = await signed_in.get(f"/repositories/{repo_id}?branch=main")

    assert "add a line" in on_branch.text
    assert "add a line" not in on_main.text, "main must be unaffected"


async def test_invalid_branch_names_are_rejected_with_a_message(
    signed_in: AsyncClient,
) -> None:
    repo_id = await make_document(signed_in, ["Content."])

    response = await signed_in.post(
        f"/repositories/{repo_id}/branches", data={"name": "not a valid name"}
    )

    assert "branch name must" in response.text


async def test_the_default_branch_cannot_be_deleted_from_the_ui(
    signed_in: AsyncClient,
) -> None:
    repo_id = await make_document(signed_in, ["Content."])

    response = await signed_in.post(f"/repositories/{repo_id}/branches/main/delete")

    assert "default branch cannot be deleted" in response.text


# -------------------------------------------------------------- diff screens


async def test_commit_page_shows_the_word_level_diff(signed_in: AsyncClient) -> None:
    repo_id = await make_document(signed_in, ["Revenue grew by 5%."])
    await commit(signed_in, repo_id, "main", ["Revenue grew by 12%."], "update the figure")

    page = await signed_in.get(f"/repositories/{repo_id}?branch=main")
    commit_url = re.search(rf"/repositories/{repo_id}/commits/([0-9a-f-]{{36}})", page.text)
    detail = await signed_in.get(f"/repositories/{repo_id}/commits/{commit_url.group(1)}")

    assert "<del class=" in detail.text and "<ins class=" in detail.text
    assert "5%" in detail.text and "12%" in detail.text


async def test_compare_screen_shows_what_a_branch_would_change(
    signed_in: AsyncClient,
) -> None:
    repo_id = await make_document(signed_in, ["Shared intro."])
    await signed_in.post(f"/repositories/{repo_id}/branches", data={"name": "alice"})
    # No apostrophes in the fixture text: Jinja escapes them, and asserting on
    # escaped entities would test the templating engine rather than the feature.
    await commit(signed_in, repo_id, "alice", ["Shared intro.", "A new closing line."], "add")

    response = await signed_in.get(f"/repositories/{repo_id}/compare?base=main&other=alice")

    assert "Compare revisions" in response.text
    assert "A new closing line." in response.text


# --------------------------------------------------------------- merge screen


async def diverge(client: AsyncClient) -> tuple[str, str]:
    """Create a repo whose branch and main both edited the same paragraph."""
    repo_id = await make_document(client, ["Revenue grew by 5%.", "Costs were flat."])
    await client.post(f"/repositories/{repo_id}/branches", data={"name": "alice"})
    await commit(client, repo_id, "alice", ["Revenue grew by 12%.", "Costs were flat."], "alice")
    await commit(client, repo_id, "main", ["Revenue grew by 9%.", "Costs were flat."], "bob")

    response = await client.post(
        f"/repositories/{repo_id}/merges", data={"source": "alice", "target": "main"}
    )
    return repo_id, MERGE_ID.search(str(response.url)).group(1)


async def test_a_clean_merge_offers_to_complete(signed_in: AsyncClient) -> None:
    repo_id = await make_document(signed_in, ["Intro.", "Body.", "Outro."])
    await signed_in.post(f"/repositories/{repo_id}/branches", data={"name": "alice"})
    await commit(signed_in, repo_id, "alice", ["Intro by Alice.", "Body.", "Outro."], "alice")
    await commit(signed_in, repo_id, "main", ["Intro.", "Body.", "Outro by Bob."], "bob")

    response = await signed_in.post(
        f"/repositories/{repo_id}/merges", data={"source": "alice", "target": "main"}
    )

    assert "Clean merge" in response.text
    assert "No overlapping edits" in response.text


async def test_conflict_screen_shows_ours_theirs_and_the_common_ancestor(
    signed_in: AsyncClient,
) -> None:
    repo_id, merge_id = await diverge(signed_in)

    response = await signed_in.get(f"/repositories/{repo_id}/merges/{merge_id}")

    assert "needs a decision" in response.text
    assert "main (ours)" in response.text
    assert "alice (theirs)" in response.text
    assert "Common ancestor" in response.text
    assert "Revenue grew by 9%." in response.text  # ours
    assert "Revenue grew by 12%." in response.text  # theirs
    assert "Revenue grew by 5%." in response.text  # base


async def test_a_conflicted_merge_cannot_be_completed(signed_in: AsyncClient) -> None:
    repo_id, merge_id = await diverge(signed_in)

    response = await signed_in.post(
        f"/repositories/{repo_id}/merges/{merge_id}/complete", data={"message": "force it"}
    )

    assert "must be resolved" in response.text


async def test_choosing_a_side_then_completing_the_merge(signed_in: AsyncClient) -> None:
    repo_id, merge_id = await diverge(signed_in)
    page = await signed_in.get(f"/repositories/{repo_id}/merges/{merge_id}")
    conflict_id = CONFLICT_FIELD.search(page.text).group(1)

    resolved = await signed_in.post(
        f"/repositories/{repo_id}/merges/{merge_id}/resolve",
        data={f"choice__{conflict_id}": "theirs"},
    )
    assert "Decisions saved" in resolved.text
    assert "Ready to merge" in resolved.text

    completed = await signed_in.post(
        f"/repositories/{repo_id}/merges/{merge_id}/complete", data={"message": "merge it"}
    )
    assert "Merged into" in completed.text

    content = await signed_in.get(f"/api/repositories/{repo_id}/content?branch=main")
    assert [b.text for b in extract(content.content, FileType.docx).blocks] == [
        "Revenue grew by 12%.",
        "Costs were flat.",
    ]


async def test_writing_a_combined_resolution_reaches_the_merged_file(
    signed_in: AsyncClient,
) -> None:
    """Neither branch has to lose — that is the point of the manual option."""
    repo_id, merge_id = await diverge(signed_in)
    page = await signed_in.get(f"/repositories/{repo_id}/merges/{merge_id}")
    conflict_id = CONFLICT_FIELD.search(page.text).group(1)

    await signed_in.post(
        f"/repositories/{repo_id}/merges/{merge_id}/resolve",
        data={
            f"choice__{conflict_id}": "manual",
            f"text__{conflict_id}": "Revenue grew by 9-12% depending on the measure.",
        },
    )
    await signed_in.post(
        f"/repositories/{repo_id}/merges/{merge_id}/complete", data={"message": "merge"}
    )

    content = await signed_in.get(f"/api/repositories/{repo_id}/content?branch=main")
    assert [b.text for b in extract(content.content, FileType.docx).blocks] == [
        "Revenue grew by 9-12% depending on the measure.",
        "Costs were flat.",
    ]


async def test_abandoning_a_merge_leaves_the_target_untouched(
    signed_in: AsyncClient,
) -> None:
    repo_id, merge_id = await diverge(signed_in)

    await signed_in.post(f"/repositories/{repo_id}/merges/{merge_id}/abandon")

    content = await signed_in.get(f"/api/repositories/{repo_id}/content?branch=main")
    assert [b.text for b in extract(content.content, FileType.docx).blocks][0] == (
        "Revenue grew by 9%."
    )


async def test_fast_forward_is_explained_rather_than_creating_a_merge_commit(
    signed_in: AsyncClient,
) -> None:
    repo_id = await make_document(signed_in, ["Original."])
    await signed_in.post(f"/repositories/{repo_id}/branches", data={"name": "alice"})
    await commit(signed_in, repo_id, "alice", ["Original.", "Added."], "alice")

    response = await signed_in.post(
        f"/repositories/{repo_id}/merges", data={"source": "alice", "target": "main"}
    )

    assert "Fast-forward" in response.text
    assert "no merge commit" in response.text.lower()


# ------------------------------------------------------------------- admin


async def test_admin_can_approve_a_pending_account(
    signed_in: AsyncClient, open_browser
) -> None:
    async with open_browser() as visitor:
        await visitor.post(
            "/register",
            data={
                "username": "bob",
                "email": "bob@office.local",
                "password": "correct-horse-battery",
            },
        )

    page = await signed_in.get("/admin/users")
    assert "Waiting for approval" in page.text
    user_id = re.search(r"/admin/users/([0-9a-f-]{36})/approve", page.text).group(1)

    approved = await signed_in.post(f"/admin/users/{user_id}/approve")

    assert "Account activated" in approved.text
    assert "Waiting for approval" not in approved.text


async def test_non_admins_cannot_reach_the_admin_page(
    signed_in: AsyncClient, open_browser
) -> None:
    async with open_browser() as visitor:
        await visitor.post(
            "/register",
            data={
                "username": "carol",
                "email": "carol@office.local",
                "password": "correct-horse-battery",
            },
        )

    page = await signed_in.get("/admin/users")
    user_id = re.search(r"/admin/users/([0-9a-f-]{36})/approve", page.text).group(1)
    await signed_in.post(f"/admin/users/{user_id}/approve")

    async with open_browser() as member:
        await member.post(
            "/login", data={"identifier": "carol", "password": "correct-horse-battery"}
        )
        response = await member.get("/admin/users")

    assert "for administrators only" in response.text
    assert "Documents" in response.text, "they land on the documents page, not the login form"


async def test_admins_cannot_disable_themselves_from_the_ui(signed_in: AsyncClient) -> None:
    page = await signed_in.get("/admin/users")

    assert "that's you" in page.text, "self-service actions are hidden for your own row"


# ------------------------------------------------------------------- assets


async def test_front_end_libraries_are_served_locally(browser: AsyncClient) -> None:
    """A CDN link would break the no-internet requirement."""
    assets = ("/static/vendor/htmx.min.js", "/static/vendor/alpine.min.js", "/static/css/app.css")
    for path in assets:
        response = await browser.get(path)
        assert response.status_code == 200, path
        assert len(response.content) > 1000, path
