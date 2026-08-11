"""Image formats: versioned and stored, never parsed.

Images exist in this system so a folder of real work can be kept whole. They get
the same content-addressed storage, hashing and history as documents; what they
do not get is a structural diff, because there is no honest one to give.
"""

from __future__ import annotations

import pytest

from app.storage import filetypes
from app.storage.filetypes import (
    FileContentMismatchError,
    FileType,
    UnsupportedFileTypeError,
)

# Smallest valid files of each format, so sniffing is tested against real bytes
# rather than against hand-written magic numbers that only match themselves.
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
)
JPEG = bytes.fromhex(
    "ffd8ffe000104a46494600010100000100010000ffdb004300ffffffffffffff"
    "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
    "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffd9"
)
GIF = b"GIF89a\x01\x00\x01\x00\x00\xff\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x00;"
WEBP = b"RIFF$\x00\x00\x00WEBPVP8 \x18\x00\x00\x000\x01\x00\x9d\x01*\x01\x00\x01\x00"
SVG = b'<?xml version="1.0"?>\n<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>'


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (PNG, FileType.png),
        (JPEG, FileType.jpeg),
        (GIF, FileType.gif),
        (WEBP, FileType.webp),
        (SVG, FileType.svg),
    ],
)
def test_images_are_identified_from_their_bytes(data: bytes, expected: FileType) -> None:
    assert filetypes.sniff_file_type(data) is expected


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("logo.png", FileType.png),
        ("photo.jpeg", FileType.jpeg),
        ("photo.JPG", FileType.jpeg),
        ("photo.jpg", FileType.jpeg),
        ("scan.JPE", FileType.jpeg),
        ("icon.svg", FileType.svg),
        ("shot.webp", FileType.webp),
    ],
)
def test_image_extensions_including_jpg_alias(filename: str, expected: FileType) -> None:
    """.jpg is by far the commonest spelling and is not the type's own name."""
    assert filetypes.file_type_from_name(filename) is expected


def test_images_are_opaque_and_documents_are_not() -> None:
    for image in filetypes.IMAGE_TYPES:
        assert filetypes.is_opaque(image), image
    for document in filetypes.DOCUMENT_TYPES:
        assert not filetypes.is_opaque(document), document


def test_no_structural_diff_is_claimed_for_images() -> None:
    """Better to report a version changed than to invent an explanation."""
    from app import diffing

    for image in filetypes.IMAGE_TYPES:
        assert not diffing.supports(image), image


def test_content_must_match_the_claimed_image_type() -> None:
    filetypes.validate_content(PNG, FileType.png)

    with pytest.raises(FileContentMismatchError, match="is a .jpeg file"):
        filetypes.validate_content(JPEG, FileType.png)


def test_a_document_renamed_as_an_image_is_rejected(tmp_path) -> None:
    """The bytes decide, not the extension."""
    from tests.factories import make_docx

    with pytest.raises(FileContentMismatchError):
        filetypes.validate_content(make_docx(["Not an image."]), FileType.png)


def test_unrecognised_bytes_are_still_refused() -> None:
    with pytest.raises(FileContentMismatchError, match="not a recognised"):
        filetypes.validate_content(b"just some text", FileType.png)


def test_svg_is_recognised_after_a_comment_or_doctype() -> None:
    with_doctype = b'<?xml version="1.0"?><!-- a note --><svg xmlns="x"></svg>'
    leading_space = b'\n\n  <svg xmlns="x"></svg>'

    assert filetypes.sniff_file_type(with_doctype) is FileType.svg
    assert filetypes.sniff_file_type(leading_space) is FileType.svg


def test_xml_that_is_not_svg_is_not_claimed() -> None:
    assert filetypes.sniff_file_type(b'<?xml version="1.0"?><catalog></catalog>') is None


def test_unsupported_extensions_name_what_is_supported() -> None:
    with pytest.raises(UnsupportedFileTypeError, match="image"):
        filetypes.file_type_from_name("archive.zip")


def test_every_type_has_a_mime_type() -> None:
    """The editor and the download endpoint both depend on this being complete."""
    for file_type in FileType:
        assert filetypes.mime_type_for(file_type)
