"""WOPI host implementation for Collabora CODE.

Collabora renders and edits the document; this package is the other half of the
contract — it tells Collabora what the file is, hands over the bytes, honours the
locking protocol, and turns every save into a commit.
"""

from app.wopi.routes import router as wopi_router
from app.wopi.tokens import WopiFileId, create_access_token

__all__ = ["WopiFileId", "create_access_token", "wopi_router"]
