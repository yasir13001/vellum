"""Jinja environment and the presentation helpers the templates rely on."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.templating import Jinja2Templates

from app.config import BASE_DIR
from app.models.user import User

TEMPLATE_DIR = Path(BASE_DIR) / "app" / "templates"

templates = Jinja2Templates(directory=str(TEMPLATE_DIR))


def short_id(value: Any) -> str:
    """Commit ids are UUIDs; show the first 8 characters, as git shows 7."""
    return str(value)[:8] if value else ""


def relative_time(value: datetime | None) -> str:
    if value is None:
        return ""
    moment = value if value.tzinfo else value.replace(tzinfo=UTC)
    seconds = (datetime.now(UTC) - moment).total_seconds()

    if seconds < 60:
        return "just now"
    for limit, divisor, unit in (
        (3600, 60, "minute"),
        (86400, 3600, "hour"),
        (2592000, 86400, "day"),
        (31536000, 2592000, "month"),
    ):
        if seconds < limit:
            count = int(seconds // divisor)
            return f"{count} {unit}{'s' if count != 1 else ''} ago"
    years = int(seconds // 31536000)
    return f"{years} year{'s' if years != 1 else ''} ago"


def absolute_time(value: datetime | None) -> str:
    if value is None:
        return ""
    moment = value if value.tzinfo else value.replace(tzinfo=UTC)
    return moment.strftime("%d %b %Y, %H:%M UTC")


def file_size(value: int | None) -> str:
    if not value:
        return "0 B"
    size = float(value)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def display_name(user: User | Any) -> str:
    if user is None:
        return "unknown"
    return getattr(user, "display_name", None) or getattr(user, "username", "unknown")


def initials(user: User | Any) -> str:
    name = display_name(user)
    parts = [p for p in name.replace("_", " ").replace(".", " ").split() if p]
    if not parts:
        return "?"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


templates.env.filters.update(
    {
        "short_id": short_id,
        "relative_time": relative_time,
        "absolute_time": absolute_time,
        "file_size": file_size,
        "display_name": display_name,
        "initials": initials,
    }
)


def render(
    request: Request, template: str, context: dict[str, Any] | None = None, **kwargs: Any
):
    """Render a page with the values every template expects in scope."""
    data = {
        "request": request,
        # Set by the flash-message helpers below; templates always read it.
        "flash": request.query_params.get("message"),
        "flash_kind": request.query_params.get("kind", "info"),
        **(context or {}),
    }
    return templates.TemplateResponse(request, template, data, **kwargs)
