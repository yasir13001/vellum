"""Supported file formats and content sniffing.

Two kinds of file live here, and the distinction runs through the whole system:

* **Documents** (docx, xlsx, pptx, pdf) are parsed, so a `.docx` that is not
  really OOXML would blow up deep inside python-docx rather than at the upload
  boundary. Every upload is checked against the bytes it actually contains.

* **Opaque** files (images, for now) are stored, hashed and versioned exactly
  like documents, but never parsed. History can say a logo changed between two
  commits without pretending to explain how.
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
    # Opaque from here down: versioned, never parsed.
    jpeg = "jpeg"
    png = "png"
    gif = "gif"
    svg = "svg"
    webp = "webp"


# Formats a diff engine understands. Everything else is opaque.
DOCUMENT_TYPES: frozenset[FileType] = frozenset(
    {FileType.docx, FileType.xlsx, FileType.pptx, FileType.pdf}
)

IMAGE_TYPES: frozenset[FileType] = frozenset(
    {FileType.jpeg, FileType.png, FileType.gif, FileType.svg, FileType.webp}
)

# Priority order from §3.6: build and test one format at a time.
BUILD_ORDER: tuple[FileType, ...] = (FileType.docx, FileType.xlsx, FileType.pptx, FileType.pdf)

MIME_TYPES: dict[FileType, str] = {
    FileType.docx: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    FileType.xlsx: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    FileType.pptx: "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    FileType.pdf: "application/pdf",
    FileType.jpeg: "image/jpeg",
    FileType.png: "image/png",
    FileType.gif: "image/gif",
    FileType.svg: "image/svg+xml",
    FileType.webp: "image/webp",
}

# Extensions that are not simply the type's own name.
EXTENSION_ALIASES: dict[str, FileType] = {"jpg": FileType.jpeg, "jpe": FileType.jpeg}

# The part every OOXML package must contain for that format, used to tell the
# three ZIP-based formats apart (they are otherwise indistinguishable by magic).
_OOXML_MARKER: dict[FileType, str] = {
    FileType.docx: "word/document.xml",
    FileType.xlsx: "xl/workbook.xml",
    FileType.pptx: "ppt/presentation.xml",
}

PDF_MAGIC = b"%PDF-"
ZIP_MAGIC = b"PK\x03\x04"

_IMAGE_MAGIC: tuple[tuple[bytes, FileType], ...] = (
    (b"\xff\xd8\xff", FileType.jpeg),
    (b"\x89PNG\r\n\x1a\n", FileType.png),
    (b"GIF87a", FileType.gif),
    (b"GIF89a", FileType.gif),
)


class UnsupportedFileTypeError(Exception):
    pass


class FileContentMismatchError(Exception):
    """The bytes are not the format the filename claims."""


def is_opaque(file_type: FileType) -> bool:
    """True when the format is versioned but never parsed."""
    return file_type not in DOCUMENT_TYPES


# Files an operating system or Office leaves lying about. None of them was ever
# chosen by the user, so a folder upload drops them without comment rather than
# listing them as "skipped" and burying the files that genuinely were skipped.
_IGNORED_NAMES = {".ds_store", "thumbs.db", "desktop.ini", ".localized", "icon\r"}
_IGNORED_DIRECTORIES = {".git", ".svn", "__macosx", ".idea", ".vscode", "node_modules"}


def is_ignorable(path: str) -> bool:
    """True for housekeeping files that are never worth versioning.

    ``~$Report.docx`` is the important one: Word writes an owner-lock file
    beside any document that is open, and it carries a .docx extension while
    being a few bytes of binary. Treating it as a real document made a single
    open document enough to fail an entire folder upload.
    """
    segments = [segment for segment in path.replace("\\", "/").split("/") if segment]
    if not segments:
        return True
    if any(segment.lower() in _IGNORED_DIRECTORIES for segment in segments[:-1]):
        return True

    name = segments[-1]
    return name.startswith("~$") or name.lower() in _IGNORED_NAMES


def file_type_from_name(filename: str) -> FileType:
    suffix = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if suffix in EXTENSION_ALIASES:
        return EXTENSION_ALIASES[suffix]
    try:
        return FileType(suffix)
    except ValueError as exc:
        supported = ", ".join(f".{t.value}" for t in BUILD_ORDER)
        raise UnsupportedFileTypeError(
            f"unsupported file type {filename!r}; supported types are {supported}, "
            "and common image formats"
        ) from exc


def sniff_file_type(data: bytes) -> FileType | None:
    """Identify a file from its content, or None if unrecognised."""
    if data.startswith(PDF_MAGIC):
        return FileType.pdf

    for magic, file_type in _IMAGE_MAGIC:
        if data.startswith(magic):
            return file_type

    # RIFF....WEBP — the size field sits between the two markers.
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return FileType.webp

    if _looks_like_svg(data):
        return FileType.svg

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


def _looks_like_svg(data: bytes) -> bool:
    """SVG is XML, so it has no magic number — look for the root element.

    Only the head of the file is examined; an XML declaration, a doctype or
    comments may precede ``<svg``.
    """
    head = data[:1024].lstrip()
    if not head.startswith(b"<"):
        return False
    return b"<svg" in data[:4096].lower()


def validate_content(data: bytes, expected: FileType) -> None:
    """Raise if `data` is not really `expected`."""
    actual = sniff_file_type(data)
    if actual is None:
        raise FileContentMismatchError(
            f"file content is not a recognised {expected.value} file"
        )
    if actual is not expected:
        raise FileContentMismatchError(
            f"file content is a .{actual.value} file but .{expected.value} was expected"
        )


def mime_type_for(file_type: FileType) -> str:
    return MIME_TYPES[file_type]
