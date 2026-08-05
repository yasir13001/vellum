"""Structural diffing of office documents.

Public entry point: :func:`diff_documents`, which takes the raw bytes of two
versions and returns a :class:`DiffResult`. Formats register a handler and a
matching strategy here; everything else in the system is format-agnostic.
"""

from __future__ import annotations

from app.diffing.base import (
    Block,
    Change,
    ChangeType,
    DiffResult,
    DocumentHandler,
    DocumentModel,
    DocumentParseError,
)
from app.diffing.docx import DocxHandler
from app.diffing.engine import MatchStrategy, diff_models
from app.storage.filetypes import FileType

_HANDLERS: dict[FileType, DocumentHandler] = {
    FileType.docx: DocxHandler(),
}

# Prose is matched by position, grids by cell name — see app.diffing.engine.
_STRATEGIES: dict[FileType, MatchStrategy] = {
    FileType.docx: MatchStrategy.sequence,
}


class UnsupportedDiffFormatError(Exception):
    """No structural diff engine exists for this format yet."""


def supports(file_type: FileType) -> bool:
    return file_type in _HANDLERS


def get_handler(file_type: FileType) -> DocumentHandler:
    try:
        return _HANDLERS[file_type]
    except KeyError as exc:
        raise UnsupportedDiffFormatError(
            f"structural diffing is not implemented for .{file_type.value} files yet"
        ) from exc


def extract(data: bytes, file_type: FileType) -> DocumentModel:
    return get_handler(file_type).extract(data)


def diff_documents(base: bytes, other: bytes, file_type: FileType) -> DiffResult:
    """Diff two versions of the same document from their raw bytes."""
    handler = get_handler(file_type)
    return diff_models(
        handler.extract(base),
        handler.extract(other),
        strategy=_STRATEGIES.get(file_type, MatchStrategy.sequence),
    )


__all__ = [
    "Block",
    "Change",
    "ChangeType",
    "DiffResult",
    "DocumentModel",
    "DocumentParseError",
    "MatchStrategy",
    "UnsupportedDiffFormatError",
    "diff_documents",
    "diff_models",
    "extract",
    "get_handler",
    "supports",
]
