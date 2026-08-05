"""Blob storage and document format handling."""

from app.config import settings
from app.storage.blobs import BlobStore, StoredBlob
from app.storage.filetypes import FileType


def get_blob_store() -> BlobStore:
    """The application's blob store.

    Built per call rather than cached at import time so tests (and an admin
    changing the storage path) see the current settings. BlobStore holds no
    state beyond its root path, so this is cheap.
    """
    return BlobStore(settings.blob_dir, max_bytes=settings.max_upload_bytes)


__all__ = ["BlobStore", "FileType", "StoredBlob", "get_blob_store"]
