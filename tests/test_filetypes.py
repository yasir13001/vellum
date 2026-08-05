"""Content sniffing must not trust the filename."""

from __future__ import annotations

import pytest

from app.storage.filetypes import (
    FileContentMismatchError,
    FileType,
    UnsupportedFileTypeError,
    file_type_from_name,
    sniff_file_type,
    validate_content,
)
from tests.factories import make_docx, make_pdf, make_pptx, make_xlsx

BUILDERS = {
    FileType.docx: make_docx,
    FileType.xlsx: make_xlsx,
    FileType.pptx: make_pptx,
    FileType.pdf: make_pdf,
}


@pytest.mark.parametrize("file_type", list(FileType))
def test_real_documents_are_identified_from_their_bytes(file_type: FileType) -> None:
    assert sniff_file_type(BUILDERS[file_type]()) is file_type


@pytest.mark.parametrize("file_type", list(FileType))
def test_validate_content_accepts_matching_documents(file_type: FileType) -> None:
    validate_content(BUILDERS[file_type](), file_type)


def test_the_three_ooxml_formats_are_told_apart() -> None:
    """docx/xlsx/pptx are all ZIPs, so magic bytes alone are not enough."""
    assert sniff_file_type(make_docx()) is FileType.docx
    assert sniff_file_type(make_xlsx()) is FileType.xlsx
    assert sniff_file_type(make_pptx()) is FileType.pptx


def test_renaming_a_spreadsheet_to_docx_is_rejected() -> None:
    with pytest.raises(FileContentMismatchError, match="is a .xlsx document"):
        validate_content(make_xlsx(), FileType.docx)


@pytest.mark.parametrize(
    "data", [b"", b"not a document at all", b"PK\x03\x04 truncated zip", b"%PDF"]
)
def test_unrecognised_content_is_rejected(data: bytes) -> None:
    assert sniff_file_type(data) is None
    with pytest.raises(FileContentMismatchError):
        validate_content(data, FileType.docx)


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("Report.docx", FileType.docx),
        ("BUDGET.XLSX", FileType.xlsx),
        ("deck.pptx", FileType.pptx),
        ("scan.pdf", FileType.pdf),
        ("name.with.dots.docx", FileType.docx),
    ],
)
def test_file_type_from_name(filename: str, expected: FileType) -> None:
    assert file_type_from_name(filename) is expected


@pytest.mark.parametrize("filename", ["notes.txt", "archive.zip", "noextension", "script.exe"])
def test_unsupported_extensions_are_rejected(filename: str) -> None:
    with pytest.raises(UnsupportedFileTypeError):
        file_type_from_name(filename)
