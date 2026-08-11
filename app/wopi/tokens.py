"""Access tokens and file identifiers for WOPI.

A WOPI access token is **not** the user's session token. It travels in query
strings, is handed to the document server, and appears in the editor's iframe
URL — so it is issued separately, scoped to exactly one repository and branch,
and carries only the permissions that editing needs. A leaked WOPI token can
edit one document; it cannot touch the rest of the account.
"""

from __future__ import annotations

import base64
import binascii
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import jwt

from app.config import Settings, settings


class WopiTokenError(Exception):
    """The token is missing, malformed, expired, or for a different file."""


class WopiFileIdError(Exception):
    """The file identifier could not be decoded."""


@dataclass(frozen=True)
class WopiFileId:
    """Identifies the thing being edited: one branch of one repository.

    The branch is part of the identifier rather than the token alone so a user
    can have two branches of the same document open in two tabs without the
    editors colliding.
    """

    repository_id: uuid.UUID
    branch: str
    # Which file inside a folder repository. Empty for a single document, whose
    # repository and branch already identify it completely.
    path: str = ""

    def encode(self) -> str:
        raw = f"{self.repository_id}|{self.branch}|{self.path}".encode()
        # base64url without padding: branch names and paths contain '/' and '.',
        # which are awkward inside a path segment.
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    @classmethod
    def decode(cls, value: str) -> WopiFileId:
        padding = "=" * (-len(value) % 4)
        try:
            raw = base64.urlsafe_b64decode(value + padding).decode()
            # Split from the left twice: a path may itself contain '|', which is
            # legal in a filename on Linux.
            repository_id, _, rest = raw.partition("|")
            branch, separator, path = rest.partition("|")
            if not branch:
                raise ValueError("missing branch")
            if not separator and path:  # pragma: no cover - defensive
                raise ValueError("malformed identifier")
            return cls(repository_id=uuid.UUID(repository_id), branch=branch, path=path)
        except (ValueError, binascii.Error, UnicodeDecodeError) as exc:
            raise WopiFileIdError(f"invalid WOPI file id: {value!r}") from exc


@dataclass(frozen=True)
class WopiClaims:
    user_id: uuid.UUID
    file_id: WopiFileId
    can_write: bool
    expires_at: datetime
    # The origin the browser loaded the editor page from, echoed back to
    # Collabora as PostMessageOrigin. See create_access_token.
    origin: str | None = None


def create_access_token(
    *,
    user_id: uuid.UUID,
    file_id: WopiFileId,
    can_write: bool = True,
    origin: str | None = None,
    cfg: Settings | None = None,
) -> tuple[str, datetime]:
    """Mint a token for one user editing one branch of one document.

    ``origin`` is the scheme://host:port the *browser* is using. It is carried in
    the token because CheckFileInfo is called by Collabora, whose request headers
    say nothing about how the user reached this server — and on a LAN the same
    server is reached as an IP, a hostname and a .local name, each of which is a
    different origin to the browser's postMessage check.
    """
    cfg = cfg or settings
    expires_at = datetime.now(UTC) + timedelta(minutes=cfg.wopi_token_ttl_minutes)
    payload = {
        "typ": "wopi",
        "sub": str(user_id),
        "fid": file_id.encode(),
        "wr": can_write,
        "org": origin,
        "iat": int(datetime.now(UTC).timestamp()),
        "exp": int(expires_at.timestamp()),
        "jti": uuid.uuid4().hex,
    }
    return jwt.encode(payload, cfg.secret_key, algorithm=cfg.jwt_algorithm), expires_at


def decode_access_token(
    token: str, *, expected_file_id: WopiFileId, cfg: Settings | None = None
) -> WopiClaims:
    """Verify a token and confirm it was issued for this exact file."""
    cfg = cfg or settings
    if not token:
        raise WopiTokenError("missing access token")

    try:
        payload = jwt.decode(token, cfg.secret_key, algorithms=[cfg.jwt_algorithm])
    except jwt.PyJWTError as exc:
        raise WopiTokenError(str(exc)) from exc

    if payload.get("typ") != "wopi":
        # A session token must never be usable as a WOPI token, or the scoping
        # above would be worthless.
        raise WopiTokenError("not a WOPI access token")

    if payload.get("fid") != expected_file_id.encode():
        raise WopiTokenError("token was issued for a different document")

    try:
        user_id = uuid.UUID(payload["sub"])
    except (KeyError, ValueError) as exc:
        raise WopiTokenError("malformed subject") from exc

    return WopiClaims(
        user_id=user_id,
        file_id=expected_file_id,
        can_write=bool(payload.get("wr", False)),
        expires_at=datetime.fromtimestamp(payload["exp"], tz=UTC),
        origin=payload.get("org"),
    )
