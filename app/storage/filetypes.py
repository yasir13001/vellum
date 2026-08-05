"""Supported document formats and content sniffing.

Trusting a client-supplied filename extension is not enough: the diff engines
parse these files, so a `.docx` that is not actually OOXML would blow up deep
inside python-docx rather than at the upload boundary. Every upload is therefore
checked against the bytes it actually contains.
"""

from __future__ import annotations

import enum
import zipfile
from io import BytesIO


class FileType(enum.StrEnum):
    docx = "docx"
    xlsx = "xlsx"
    pptx = "pptx"
    pdf = "pdf"


# Priority order from §3.6: build and test one format at a time.
BUILD_ORDER: tuple[FileType, ...] = (FileType.docx, FileType.xlsx, FileType.pptx, FileType.pdf)

MIME_TYPES: dict[FileType, str] = {
    FileType.docx: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    FileType.xlsx: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    FileType.pptx: "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    FileType.pdf: "application/pdf",
}

# The part every OOXML package must contain for that format, used to tell the
# three ZIP-based formats apart (they are otherwise indistinguishable by magic).
_OOXML_MARKER: dict[FileType, str] = {
    FileType.docx: "word/document.xml",
    FileType.xlsx: "xl/workbook.xml",
    FileType.pptx: "ppt/presentation.xml",
}

PDF_MAGIC = b"%PDF-"
ZIP_MAGIC = b"PK\x03\x04"


class UnsupportedFileTypeError(Exception):
    pass


class FileContentMismatchError(Exception):
    """The bytes are not the format the filename claims."""


def file_type_from_name(filename: str) -> FileType:
    suffix = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    try:
        return FileType(suffix)
    except ValueError as exc:
        supported = ", ".join(f".{t.value}" for t in BUILD_ORDER)
        raise UnsupportedFileTypeError(
            f"unsupported file type {filename!r}; supported types are {supported}"
        ) from exc


def sniff_file_type(data: bytes) -> FileType | None:
    """Identify a document from its content, or None if unrecognised."""
    if data.startswith(PDF_MAGIC):
        return FileType.pdf
    if not data.startswith(ZIP_MAGIC):
        return None

    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            names = set(archive.namelist())
    except zipfile.BadZipFile:
        return None

    for file_type, marker in _OOXML_MARKER.items():
        if marker in names:
            return file_type
    return None


def validate_content(data: bytes, expected: FileType) -> None:
    """Raise if `data` is not really `expected`."""
    actual = sniff_file_type(data)
    if actual is None:
        raise FileContentMismatchError(
            f"file content is not a recognised office document (expected .{expected.value})"
        )
    if actual is not expected:
        raise FileContentMismatchError(
            f"file content is a .{actual.value} document but .{expected.value} was expected"
        )


def mime_type_for(file_type: FileType) -> str:
    return MIME_TYPES[file_type]
