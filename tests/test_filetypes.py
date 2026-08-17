"""Content sniffing must not trust the filename."""

from __future__ import annotations

import pytest

from app.storage.filetypes import (
    DOCUMENT_TYPES,
    FileContentMismatchError,
    FileType,
    UnsupportedFileTypeError,
    file_type_from_name,
    sniff_file_type,
    validate_content,
)
from tests.factories import make_docx, make_pdf, make_pptx, make_xlsx

# Parsed formats only. Images are sniffed too, but they are covered in
# test_image_types.py alongside the rest of their opaque behaviour.
BUILDERS = {
    FileType.docx: make_docx,
    FileType.xlsx: make_xlsx,
    FileType.pptx: make_pptx,
    FileType.pdf: make_pdf,
}


def test_every_document_type_has_a_builder() -> None:
    """Adding a parsed format must not silently skip these tests."""
    assert set(BUILDERS) == set(DOCUMENT_TYPES)


@pytest.mark.parametrize("file_type", sorted(DOCUMENT_TYPES))
def test_real_documents_are_identified_from_their_bytes(file_type: FileType) -> None:
    assert sniff_file_type(BUILDERS[file_type]()) is file_type


@pytest.mark.parametrize("file_type", sorted(DOCUMENT_TYPES))
def test_validate_content_accepts_matching_documents(file_type: FileType) -> None:
    validate_content(BUILDERS[file_type](), file_type)


def test_the_three_ooxml_formats_are_told_apart() -> None:
    """docx/xlsx/pptx are all ZIPs, so magic bytes alone are not enough."""
    assert sniff_file_type(make_docx()) is FileType.docx
    assert sniff_file_type(make_xlsx()) is FileType.xlsx
    assert sniff_file_type(make_pptx()) is FileType.pptx


def test_renaming_a_spreadsheet_to_docx_is_rejected() -> None:
    with pytest.raises(FileContentMismatchError, match=r"is a \.xlsx file"):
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


def test_sniffing_never_confuses_a_document_for_an_image() -> None:
    """Both sets are sniffed by the same function; a collision would be silent."""
    for file_type, build in BUILDERS.items():
        assert sniff_file_type(build()) is file_type


@pytest.mark.parametrize("file_type", sorted(DOCUMENT_TYPES))
def test_the_builders_are_deterministic(file_type: FileType, monkeypatch) -> None:
    """Two calls must produce identical bytes, or tests become weather.

    Every OOXML writer stamps the current time into the package, and ZIP
    timestamps have two-second granularity. Builds therefore usually agreed and
    occasionally did not, which made "upload the same file twice" pass locally
    and fail in CI about one run in three. The builders normalise it away; this
    keeps them honest.
    """
    import time

    first = BUILDERS[file_type]()
    time.sleep(1.1)  # crosses a ZIP timestamp bucket
    second = BUILDERS[file_type]()

    assert first == second, f"{file_type.value} builder is not deterministic"
