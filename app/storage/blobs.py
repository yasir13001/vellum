"""Content-addressed blob storage.

Modelled on Git's object store: a file's SHA-256 *is* its name, so identical
document versions are stored exactly once no matter how many repositories,
branches or commits reference them.

Two properties matter more than speed here, because this server holds the only
copy of users' work (§5):

* **Atomicity** — bytes are written to a temporary file, flushed to disk, and
  then moved into place with :func:`os.replace`, which is atomic on both NTFS
  and POSIX filesystems. A crash mid-write leaves a stray temp file, never a
  truncated blob that a commit already points at.
* **Immutability** — a blob is never modified once written. Re-storing existing
  content is a no-op, which also makes uploads idempotent.
"""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

# 1 MiB: large enough to keep syscall overhead irrelevant, small enough that a
# few concurrent uploads of large decks cannot exhaust memory.
CHUNK_SIZE = 1024 * 1024

EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


class BlobStoreError(Exception):
    """Raised when a blob cannot be stored or read."""


class BlobTooLargeError(BlobStoreError):
    def __init__(self, limit: int) -> None:
        super().__init__(f"file exceeds the maximum upload size of {limit} bytes")
        self.limit = limit


class BlobNotFoundError(BlobStoreError):
    def __init__(self, content_hash: str) -> None:
        super().__init__(f"blob {content_hash} is not in the store")
        self.content_hash = content_hash


@dataclass(frozen=True)
class StoredBlob:
    content_hash: str
    size: int
    path: Path
    # False when identical content was already stored — the caller can skip
    # creating a duplicate `blobs` row and report the save as a no-op.
    created: bool


class BlobStore:
    """A directory of content-addressed files."""

    def __init__(self, root: Path, *, max_bytes: int | None = None) -> None:
        self.root = Path(root)
        self.max_bytes = max_bytes

    # ------------------------------------------------------------------ paths

    def path_for(self, content_hash: str) -> Path:
        """Shard two levels deep.

        A flat directory of tens of thousands of files is slow to enumerate on
        NTFS and on ext4 without dir_index, so ``ab/cd/abcd…`` keeps any single
        directory small.
        """
        digest = self._validate_hash(content_hash)
        return self.root / digest[:2] / digest[2:4] / digest

    @staticmethod
    def _validate_hash(content_hash: str) -> str:
        digest = content_hash.strip().lower()
        # Guards the path join against traversal via a crafted hash.
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise BlobStoreError(f"not a valid SHA-256 hex digest: {content_hash!r}")
        return digest

    def exists(self, content_hash: str) -> bool:
        return self.path_for(content_hash).is_file()

    def size_of(self, content_hash: str) -> int:
        path = self.path_for(content_hash)
        if not path.is_file():
            raise BlobNotFoundError(content_hash)
        return path.stat().st_size

    # ----------------------------------------------------------------- writes

    def put_bytes(self, data: bytes) -> StoredBlob:
        if self.max_bytes is not None and len(data) > self.max_bytes:
            raise BlobTooLargeError(self.max_bytes)
        return self.put_stream(io.BytesIO(data))

    def put_stream(self, stream: BinaryIO) -> StoredBlob:
        """Store a stream without holding the whole file in memory.

        The hash is only known once every byte has been read, so content is
        staged in a temp file and moved into its final name afterwards.
        """
        hasher = hashlib.sha256()
        size = 0
        self.root.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(dir=self.root, prefix=".incoming-")
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                while chunk := stream.read(CHUNK_SIZE):
                    size += len(chunk)
                    if self.max_bytes is not None and size > self.max_bytes:
                        raise BlobTooLargeError(self.max_bytes)
                    hasher.update(chunk)
                    handle.write(chunk)
                handle.flush()
                os.fsync(handle.fileno())
            return self._promote(temp_path, hasher.hexdigest(), size)
        except BaseException:
            temp_path.unlink(missing_ok=True)
            raise

    def _promote(self, temp_path: Path, digest: str, size: int) -> StoredBlob:
        """Move staged content to its content-addressed name, atomically."""
        destination = self.path_for(digest)
        if destination.is_file():
            # Another writer stored identical content first. Since blobs are
            # immutable and named by content, theirs is byte-identical to ours.
            temp_path.unlink(missing_ok=True)
            return StoredBlob(digest, size, destination, created=False)

        destination.parent.mkdir(parents=True, exist_ok=True)
        os.replace(temp_path, destination)
        return StoredBlob(digest, size, destination, created=True)

    # ------------------------------------------------------------------ reads

    def get_bytes(self, content_hash: str) -> bytes:
        path = self.path_for(content_hash)
        try:
            return path.read_bytes()
        except FileNotFoundError as exc:
            raise BlobNotFoundError(content_hash) from exc

    def open(self, content_hash: str) -> BinaryIO:
        path = self.path_for(content_hash)
        try:
            return path.open("rb")
        except FileNotFoundError as exc:
            raise BlobNotFoundError(content_hash) from exc

    def verify(self, content_hash: str) -> bool:
        """Re-hash stored bytes to detect silent corruption (used by fsck/backup checks)."""
        try:
            with self.open(content_hash) as handle:
                hasher = hashlib.sha256()
                while chunk := handle.read(CHUNK_SIZE):
                    hasher.update(chunk)
        except BlobNotFoundError:
            return False
        return hasher.hexdigest() == self._validate_hash(content_hash)

    # --------------------------------------------------------------- cleanup

    def sweep_temp_files(self) -> int:
        """Delete staging files orphaned by a crash. Safe to run at startup."""
        removed = 0
        if not self.root.is_dir():
            return 0
        for candidate in self.root.glob(".incoming-*"):
            candidate.unlink(missing_ok=True)
            removed += 1
        return removed

    def delete(self, content_hash: str) -> bool:
        """Remove a blob.

        Only ever safe once no commit references the hash — blobs are shared by
        deduplication, so this is a garbage-collection primitive, not a
        user-facing delete.
        """
        path = self.path_for(content_hash)
        if not path.is_file():
            return False
        path.unlink()
        return True

    def total_size(self) -> int:
        if not self.root.is_dir():
            return 0
        return sum(p.stat().st_size for p in self.root.rglob("*") if p.is_file())

    def destroy(self) -> None:  # pragma: no cover - test/admin helper
        shutil.rmtree(self.root, ignore_errors=True)
