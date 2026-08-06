"""A very small Chrome DevTools Protocol client for browser-level tests.

Enough of CDP to load a page, click things, read the DOM and — the point of the
whole exercise — collect JavaScript errors. The HTML-string tests cannot see a
broken Alpine expression; these can.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import httpx

CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]


def find_browser() -> str | None:
    override = os.environ.get("COLLAB_TEST_BROWSER")
    if override:
        return override if Path(override).exists() else None
    for candidate in CHROME_CANDIDATES:
        if Path(candidate).exists():
            return candidate
    return shutil.which("google-chrome") or shutil.which("chromium")


class Browser:
    """One headless Chrome with one page attached."""

    def __init__(self, executable: str, port: int) -> None:
        self.executable = executable
        self.port = port
        self.profile = Path(tempfile.mkdtemp(prefix="collab-test-chrome-"))
        self.process: subprocess.Popen | None = None
        self.ws = None
        self._id = 0
        self.errors: list[str] = []

    async def __aenter__(self) -> Browser:
        import websockets

        self.process = subprocess.Popen(
            [
                self.executable, "--headless=new", "--disable-gpu", "--no-first-run",
                "--no-default-browser-check", "--disable-extensions", "--hide-scrollbars",
                f"--remote-debugging-port={self.port}", f"--user-data-dir={self.profile}",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        endpoint = None
        for _ in range(100):
            try:
                targets = httpx.get(f"http://127.0.0.1:{self.port}/json/list", timeout=2).json()
                pages = [t for t in targets if t["type"] == "page"]
                if pages:
                    endpoint = pages[0]["webSocketDebuggerUrl"]
                    break
            except Exception:
                pass
            await asyncio.sleep(0.2)
        if endpoint is None:
            raise RuntimeError("headless browser never exposed a debugging endpoint")

        self.ws = await websockets.connect(endpoint, max_size=32 * 1024 * 1024)
        for domain in ("Page", "Runtime", "Network", "Log"):
            await self.send(f"{domain}.enable")
        return self

    async def __aexit__(self, *_exc) -> None:
        if self.ws is not None:
            await self.ws.close()
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
        shutil.rmtree(self.profile, ignore_errors=True)

    # ------------------------------------------------------------------ CDP

    def _record(self, message: dict) -> None:
        method = message.get("method")
        if method == "Runtime.exceptionThrown":
            details = message["params"]["exceptionDetails"]
            text = (details.get("exception") or {}).get("description") or details.get("text")
            self.errors.append(str(text).split("\n")[0])
        elif method == "Runtime.consoleAPICalled" and message["params"].get("type") == "error":
            self.errors.append(
                " ".join(
                    str(a.get("value", a.get("description", "")))
                    for a in message["params"].get("args", [])
                )
            )

    async def send(self, method: str, **params):
        self._id += 1
        await self.ws.send(json.dumps({"id": self._id, "method": method, "params": params}))
        while True:
            message = json.loads(await self.ws.recv())
            self._record(message)
            if message.get("id") == self._id:
                if "error" in message:
                    raise RuntimeError(f"{method}: {message['error']}")
                return message.get("result", {})

    async def settle(self, seconds: float = 1.0) -> None:
        """Let the page run, collecting any errors it throws."""
        try:
            async with asyncio.timeout(seconds):
                while True:
                    self._record(json.loads(await self.ws.recv()))
        except TimeoutError:
            pass

    # -------------------------------------------------------------- helpers

    async def set_cookie(self, name: str, value: str, *, domain: str) -> None:
        await self.send("Network.setCookie", name=name, value=value, domain=domain, path="/")

    async def goto(self, url: str, *, settle: float = 1.5) -> None:
        await self.send("Page.navigate", url=url)
        await self.settle(settle)
        await self.wait_for_alpine()

    async def wait_for(self, expression: str, *, timeout: float = 10.0) -> bool:
        """Poll a JavaScript expression until it is truthy."""
        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            if await self.evaluate(expression):
                return True
            await asyncio.sleep(0.1)
        return False

    async def wait_for_alpine(self, *, timeout: float = 10.0) -> None:
        """Block until Alpine has initialised the page.

        Clicking before Alpine binds its handlers looks exactly like a dead
        button, which made this suite flaky under load. Alpine strips `x-cloak`
        from every element once it has started, so its absence is the signal.
        """
        await self.wait_for(
            "typeof window.Alpine === 'object' && !document.querySelector('[x-cloak]')",
            timeout=timeout,
        )

    async def evaluate(self, expression: str):
        result = await self.send(
            "Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True
        )
        return result.get("result", {}).get("value")

    async def click_text(self, text: str) -> bool:
        """Click the first button or link whose visible text matches."""
        return await self.evaluate(
            f"""
            (function () {{
              var wanted = {json.dumps(text)};
              var el = Array.from(document.querySelectorAll('button, a'))
                        .find(function (e) {{ return e.textContent.trim() === wanted; }});
              if (!el) return false;
              el.click();
              return true;
            }})()
            """
        )

    async def is_visible(self, selector: str) -> bool:
        """Whether the element is actually laid out on the page.

        Checked via client rects rather than computed style: an element inside a
        `display:none` ancestor still reports its own `display` as normal, so a
        style check would call a hidden panel's contents visible.
        """
        return await self.evaluate(
            f"""
            (function () {{
              var el = document.querySelector({json.dumps(selector)});
              return !!el && el.getClientRects().length > 0;
            }})()
            """
        )
