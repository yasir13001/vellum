"""Collabora discovery: which editor URL handles which file type.

Collabora publishes an XML document at ``/hosting/discovery`` mapping file
extensions to an editor URL (``urlsrc``). Hard-coding those URLs breaks whenever
Collabora changes them, so they are fetched and cached instead.

The cache matters for a second reason: this runs on a LAN where the document
server may be a container that is slow to start or briefly unreachable, and
re-fetching the XML on every page load would make the editor feel broken.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from urllib.parse import urlencode, urlparse, urlunparse
from xml.etree import ElementTree

import httpx

from app.config import Settings, settings
from app.storage.filetypes import FileType

logger = logging.getLogger(__name__)


class DiscoveryError(Exception):
    """Collabora could not be reached, or returned something unusable."""


@dataclass(frozen=True)
class EditorAction:
    extension: str
    name: str  # "edit", "view", "editnotypes"…
    urlsrc: str


@dataclass
class _CachedDiscovery:
    actions: dict[str, EditorAction]
    fetched_at: float


_cache: _CachedDiscovery | None = None


def parse_discovery(xml: str) -> dict[str, EditorAction]:
    """Extract one action per extension, preferring an editing action.

    Collabora lists several actions per type (``view``, ``edit``, ``editnotypes``);
    an editing one is chosen when present so the iframe opens read-write.
    """
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError as exc:
        raise DiscoveryError(f"discovery XML could not be parsed: {exc}") from exc

    actions: dict[str, EditorAction] = {}
    for action in root.iter("action"):
        extension = (action.get("ext") or "").lower()
        urlsrc = action.get("urlsrc")
        name = action.get("name") or ""
        if not extension or not urlsrc:
            continue

        existing = actions.get(extension)
        if existing is None or (not existing.name.startswith("edit") and name.startswith("edit")):
            actions[extension] = EditorAction(extension=extension, name=name, urlsrc=urlsrc)

    if not actions:
        raise DiscoveryError("discovery XML listed no usable actions")
    return actions


async def fetch_discovery(cfg: Settings | None = None) -> dict[str, EditorAction]:
    cfg = cfg or settings
    url = cfg.collabora_discovery_url
    if not url:
        raise DiscoveryError("no Collabora URL is configured")

    # LAN deployments routinely run Collabora behind a self-signed certificate,
    # so certificate verification is a setting rather than a hard requirement —
    # see COLLAB_COLLABORA_VERIFY_TLS.
    try:
        async with httpx.AsyncClient(timeout=10.0, verify=cfg.collabora_verify_tls) as client:
            response = await client.get(url)
            response.raise_for_status()
    except httpx.HTTPError as exc:
        raise DiscoveryError(f"could not reach Collabora at {url}: {exc}") from exc

    return parse_discovery(response.text)


async def get_actions(
    cfg: Settings | None = None, *, force: bool = False
) -> dict[str, EditorAction]:
    global _cache
    cfg = cfg or settings

    fresh = (
        _cache is not None
        and time.monotonic() - _cache.fetched_at < cfg.discovery_cache_seconds
    )
    if not force and fresh:
        return _cache.actions

    actions = await fetch_discovery(cfg)
    _cache = _CachedDiscovery(actions=actions, fetched_at=time.monotonic())
    return actions


async def editor_url_for(file_type: FileType, cfg: Settings | None = None) -> str:
    actions = await get_actions(cfg)
    action = actions.get(file_type.value)
    if action is None:
        raise DiscoveryError(
            f"Collabora does not offer an editor for .{file_type.value} files"
        )
    return action.urlsrc


def build_editor_src(
    urlsrc: str,
    *,
    wopi_src: str,
    public_base: str | None = None,
    extra: dict[str, str] | None = None,
) -> str:
    """Combine Collabora's urlsrc with the WOPI source and options.

    Two corrections are applied to what discovery returns:

    * The trailing placeholder query (``?<ui=UI_LLCC&...>``) is stripped —
      Collabora rejects the URL if anything is left unsubstituted.
    * **The host is rewritten to** ``public_base``. Collabora builds ``urlsrc``
      from the ``Host`` header of the discovery request, and this server fetches
      discovery over its *internal* address — a Docker service name such as
      ``http://collabora:9980``. Handed to a browser unchanged, that resolves to
      nothing and the editor iframe fails with "refused to connect". Only the
      path is Collabora's to decide; the origin has to be the one the browser
      can actually reach.
    """
    parsed = urlparse(urlsrc.split("?", 1)[0])
    if public_base:
        public = urlparse(public_base.rstrip("/"))
        parsed = parsed._replace(
            scheme=public.scheme or parsed.scheme, netloc=public.netloc or parsed.netloc
        )

    base = urlunparse(parsed._replace(query="", fragment=""))
    params = {"WOPISrc": wopi_src, **(extra or {})}
    separator = "&" if "?" in base else "?"
    return f"{base}{separator}{urlencode(params)}"


def reset_cache() -> None:
    """Drop the cached discovery — used by tests and by an admin refresh."""
    global _cache
    _cache = None
