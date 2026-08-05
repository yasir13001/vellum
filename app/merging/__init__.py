"""Three-way merging of office documents.

Public entry points take raw bytes and return either a clean merged document or
a set of conflicts for a human to settle. Formats register an applier here; the
merge algorithm itself is format-agnostic.
"""

from __future__ import annotations

from app import diffing
from app.merging.docx_apply import apply_to_docx
from app.merging.engine import (
    BlockAction,
    Conflict,
    ConflictKind,
    MergedBlock,
    MergeResult,
    Side,
    apply_resolutions,
    merge_models,
    resolved_blocks,
)
from app.storage.filetypes import FileType

# Producing a merged file needs format-specific surgery; detecting conflicts
# does not. A format can therefore support merge *analysis* before it supports
# writing the result back.
_APPLIERS = {
    FileType.docx: apply_to_docx,
}


class UnsupportedMergeFormatError(Exception):
    """No merge engine exists for this format yet."""


def supports(file_type: FileType) -> bool:
    return diffing.supports(file_type) and file_type in _APPLIERS


def merge_documents(
    base: bytes, ours: bytes, theirs: bytes, file_type: FileType
) -> MergeResult:
    """Three-way merge from raw bytes. Does not produce a file — see :func:`build_merged`."""
    if not supports(file_type):
        raise UnsupportedMergeFormatError(
            f"merging is not implemented for .{file_type.value} files yet"
        )
    handler = diffing.get_handler(file_type)
    return merge_models(handler.extract(base), handler.extract(ours), handler.extract(theirs))


def build_merged(
    result: MergeResult, *, canvas: bytes, file_type: FileType
) -> bytes:
    """Write a fully resolved merge back into a real document.

    ``canvas`` is the document used as the formatting base — normally the branch
    being merged into, so its styling survives the merge.
    """
    if not supports(file_type):
        raise UnsupportedMergeFormatError(
            f"merging is not implemented for .{file_type.value} files yet"
        )
    return _APPLIERS[file_type](canvas, resolved_blocks(result))


__all__ = [
    "BlockAction",
    "Conflict",
    "ConflictKind",
    "MergeResult",
    "MergedBlock",
    "Side",
    "UnsupportedMergeFormatError",
    "apply_resolutions",
    "build_merged",
    "merge_documents",
    "merge_models",
    "resolved_blocks",
    "supports",
]
