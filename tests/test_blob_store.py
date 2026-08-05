"""Unit tests for the content-addressed blob store."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path

import pytest

from app.storage.blobs import (
    BlobNotFoundError,
    BlobStore,
    BlobStoreError,
    BlobTooLargeError,
)


@pytest.fixture
def store(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "blobs")


def test_content_hash_is_the_sha256_of_the_bytes(store: BlobStore) -> None:
    data = b"quarterly report contents"

    stored = store.put_bytes(data)

    assert stored.content_hash == hashlib.sha256(data).hexdigest()
    assert stored.size == len(data)
    assert stored.created is True
    assert store.get_bytes(stored.content_hash) == data


def test_identical_content_is_stored_once(store: BlobStore) -> None:
    """Deduplication is the whole point of content addressing."""
    first = store.put_bytes(b"same bytes")
    second = store.put_bytes(b"same bytes")

    assert first.content_hash == second.content_hash
    assert first.path == second.path
    assert first.created is True
    assert second.created is False, "re-storing existing content must not rewrite it"
    assert store.total_size() == len(b"same bytes")


def test_different_content_gets_different_blobs(store: BlobStore) -> None:
    first = store.put_bytes(b"version one")
    second = store.put_bytes(b"version two")

    assert first.content_hash != second.content_hash
    assert store.get_bytes(first.content_hash) == b"version one"
    assert store.get_bytes(second.content_hash) == b"version two"


def test_paths_are_sharded_two_levels_deep(store: BlobStore) -> None:
    stored = store.put_bytes(b"shard me")
    digest = stored.content_hash

    relative = stored.path.relative_to(store.root)

    assert relative.parts == (digest[:2], digest[2:4], digest)


def test_put_stream_matches_put_bytes(store: BlobStore) -> None:
    data = b"x" * (1024 * 1024 + 7)  # spans more than one read chunk

    streamed = store.put_stream(io.BytesIO(data))

    assert streamed.content_hash == hashlib.sha256(data).hexdigest()
    assert streamed.size == len(data)
    assert store.get_bytes(streamed.content_hash) == data


def test_empty_content_is_storable(store: BlobStore) -> None:
    stored = store.put_bytes(b"")

    assert stored.size == 0
    assert store.get_bytes(stored.content_hash) == b""


def test_size_limit_is_enforced_for_bytes_and_streams(tmp_path: Path) -> None:
    store = BlobStore(tmp_path / "blobs", max_bytes=64)

    with pytest.raises(BlobTooLargeError):
        store.put_bytes(b"y" * 65)
    with pytest.raises(BlobTooLargeError):
        store.put_stream(io.BytesIO(b"y" * 65))

    assert store.total_size() == 0, "an oversized upload must leave nothing behind"


def test_failed_stream_leaves_no_partial_blob(store: BlobStore) -> None:
    """A crash mid-write must not produce a blob a commit could reference."""

    class ExplodingStream(io.RawIOBase):
        def __init__(self) -> None:
            self.reads = 0

        def read(self, _size: int = -1) -> bytes:
            self.reads += 1
            if self.reads == 1:
                return b"partial content"
            raise OSError("disk went away")

    with pytest.raises(OSError, match="disk went away"):
        store.put_stream(ExplodingStream())

    assert store.total_size() == 0
    assert list(store.root.glob(".incoming-*")) == []


def test_reading_a_missing_blob_raises(store: BlobStore) -> None:
    missing = hashlib.sha256(b"never stored").hexdigest()

    assert not store.exists(missing)
    with pytest.raises(BlobNotFoundError):
        store.get_bytes(missing)
    with pytest.raises(BlobNotFoundError):
        store.size_of(missing)


@pytest.mark.parametrize(
    "bad_hash",
    [
        "../../etc/passwd",
        "..",
        "z" * 64,  # right length, not hex
        "abc",  # too short
        "a" * 65,  # too long
        "aa/../../secret",
    ],
)
def test_malformed_hashes_are_rejected_before_touching_the_filesystem(
    store: BlobStore, bad_hash: str
) -> None:
    """The hash becomes a path, so it must never be able to escape the store."""
    with pytest.raises(BlobStoreError):
        store.path_for(bad_hash)


def test_hash_lookup_is_case_insensitive(store: BlobStore) -> None:
    stored = store.put_bytes(b"case test")

    assert store.exists(stored.content_hash.upper())
    assert store.get_bytes(stored.content_hash.upper()) == b"case test"


def test_verify_detects_corruption(store: BlobStore) -> None:
    stored = store.put_bytes(b"trustworthy bytes")
    assert store.verify(stored.content_hash) is True

    stored.path.write_bytes(b"tampered bytes!!")

    assert store.verify(stored.content_hash) is False


def test_verify_reports_false_for_missing_blobs(store: BlobStore) -> None:
    assert store.verify(hashlib.sha256(b"absent").hexdigest()) is False


def test_sweep_removes_orphaned_staging_files(store: BlobStore) -> None:
    store.root.mkdir(parents=True, exist_ok=True)
    (store.root / ".incoming-crashed").write_bytes(b"half an upload")
    kept = store.put_bytes(b"a real blob")

    removed = store.sweep_temp_files()

    assert removed == 1
    assert store.exists(kept.content_hash)


def test_delete_removes_a_blob(store: BlobStore) -> None:
    stored = store.put_bytes(b"garbage collect me")

    assert store.delete(stored.content_hash) is True
    assert store.exists(stored.content_hash) is False
    assert store.delete(stored.content_hash) is False
