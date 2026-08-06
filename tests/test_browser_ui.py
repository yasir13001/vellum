"""Browser-level smoke tests.

The rest of the suite drives the UI with httpx, which never runs JavaScript — so
a broken Alpine expression sails straight through it. Both faults that reached
the user (a dead "New document" button and a mis-scoped `$refs` lookup) were of
exactly that shape. These tests load real pages in a real browser and fail on any
uncaught JavaScript error.

Skipped when no Chrome/Chromium/Edge is installed, so the suite still runs
anywhere; set COLLAB_TEST_BROWSER to point at a specific binary.
"""

from __future__ import annotations

import contextlib
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import pytest

from tests.browser import Browser, find_browser
from tests.factories import make_docx

BROWSER = find_browser()
pytestmark = pytest.mark.skipif(
    BROWSER is None, reason="no Chrome/Chromium/Edge available for browser tests"
)

CREDENTIALS = {
    "username": "browsertester",
    "email": "browser@office.local",
    "password": "correct-horse-battery",
    "display_name": "Browser Tester",
}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def live_server():
    """The real app in its own process, exactly as it runs in production.

    A subprocess rather than an in-process ASGI transport: the browser needs a
    real socket, and this also exercises the startup path (schema creation,
    static mounting) that ASGITransport skips.
    """
    root = Path(tempfile.mkdtemp(prefix="collab-browser-test-"))
    port = _free_port()
    env = {
        **os.environ,
        "COLLAB_ENV_FILE": str(root / "absent.env"),
        "COLLAB_SECRET_KEY": "browser-test-secret-key-long-enough-ok",
        "COLLAB_DATABASE_URL": f"sqlite+aiosqlite:///{(root / 'browser.db').as_posix()}",
        "COLLAB_STORAGE_DIR": str(root / "storage"),
        "COLLAB_ARGON2_TIME_COST": "1",
        "COLLAB_ARGON2_MEMORY_COST_KIB": "8",
        "COLLAB_ARGON2_PARALLELISM": "1",
    }
    # Editing is intentionally left unconfigured: these tests are about our own
    # pages, and the editor page has a documented no-Collabora branch.
    env.pop("COLLAB_COLLABORA_PUBLIC_URL", None)
    env.pop("COLLAB_WOPI_HOST_URL", None)

    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=str(Path(__file__).resolve().parent.parent),
    )

    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 60
    while time.time() < deadline:
        if process.poll() is not None:
            raise RuntimeError("the test server exited during startup")
        try:
            if httpx.get(f"{base}/health", timeout=2).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.3)
    else:
        process.terminate()
        raise RuntimeError("the test server never became ready")

    yield base

    process.terminate()
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=10)


@pytest.fixture(scope="module")
def session(live_server: str) -> dict:
    """Register the admin and seed one document; returns cookies for the browser."""
    with httpx.Client(base_url=live_server, follow_redirects=True, timeout=30) as client:
        client.post("/register", data=CREDENTIALS)
        client.post(
            "/repositories",
            files={"file": ("Seeded.docx", make_docx(["Seeded content."]))},
            data={"name": "Seeded Report"},
        )
        return {
            "access_token": client.cookies.get("access_token"),
            "refresh_token": client.cookies.get("refresh_token"),
        }


@pytest.fixture
async def page(live_server: str, session: dict):
    async with Browser(BROWSER, _free_port()) as browser:
        for name, value in session.items():
            if value:
                await browser.set_cookie(name, value, domain="127.0.0.1")
        yield browser


async def test_new_document_button_opens_the_upload_form(page: Browser, live_server: str) -> None:
    """The reported fault: clicking the button did nothing at all."""
    await page.goto(f"{live_server}/repositories")

    assert not await page.is_visible("form[action='/repositories']"), "form starts hidden"
    assert await page.click_text("New document"), "the button should exist"

    assert await page.wait_for(
        "!!document.querySelector(\"form[action='/repositories']\")"
        ".getClientRects().length"
    ), "clicking New document must reveal the upload form"
    assert page.errors == [], f"JavaScript errors: {page.errors}"


async def test_the_upload_form_can_be_closed_again(page: Browser, live_server: str) -> None:
    await page.goto(f"{live_server}/repositories")
    await page.click_text("New document")
    assert await page.wait_for(
        "!!document.querySelector(\"form[action='/repositories']\").getClientRects().length"
    )

    assert await page.click_text("Cancel")

    assert await page.wait_for(
        "!document.querySelector(\"form[action='/repositories']\").getClientRects().length"
    )
    assert page.errors == []


async def test_alpine_and_htmx_actually_load(page: Browser, live_server: str) -> None:
    """Vendored locally — if a file is missing the whole UI silently stops working."""
    await page.goto(f"{live_server}/repositories")

    assert await page.evaluate("typeof window.Alpine") == "object"
    assert await page.evaluate("typeof window.htmx") == "object"


@pytest.mark.parametrize(
    "path", ["/login", "/register", "/repositories", "/admin/users"]
)
async def test_pages_render_without_javascript_errors(
    page: Browser, live_server: str, path: str
) -> None:
    await page.goto(f"{live_server}{path}")

    assert page.errors == [], f"{path} raised: {page.errors}"


async def test_document_page_and_its_screens_are_error_free(
    page: Browser, live_server: str, session: dict
) -> None:
    with httpx.Client(base_url=live_server, timeout=30) as client:
        repos = client.get(
            "/api/repositories",
            headers={"Authorization": f"Bearer {session['access_token']}"},
        ).json()
    repository_id = repos[0]["id"]

    for path in (
        f"/repositories/{repository_id}",
        f"/repositories/{repository_id}/compare?base=main&other=main",
        f"/repositories/{repository_id}/edit",
    ):
        await page.goto(f"{live_server}{path}")
        assert page.errors == [], f"{path} raised: {page.errors}"


async def test_the_editor_page_explains_itself_without_collabora(
    page: Browser, live_server: str, session: dict
) -> None:
    """With editing unconfigured the page must say so, not show a blank frame."""
    with httpx.Client(base_url=live_server, timeout=30) as client:
        repos = client.get(
            "/api/repositories",
            headers={"Authorization": f"Bearer {session['access_token']}"},
        ).json()

    await page.goto(f"{live_server}/repositories/{repos[0]['id']}/edit")

    body = await page.evaluate("document.body.innerText")
    assert "not configured" in body
    assert page.errors == []
