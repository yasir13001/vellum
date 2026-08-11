"""Path normalisation for folder uploads.

Paths come from a user's filesystem via a browser folder picker, so they arrive
in whatever shape that machine produces. They are only ever labels — blobs are
stored by hash — but they end up in listings, download URLs and editor
identifiers, so they are cleaned once at the boundary.
"""

from __future__ import annotations

import pytest

from app.storage.paths import InvalidPathError, normalise_path, strip_common_root


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("report.docx", "report.docx"),
        ("drafts/report.docx", "drafts/report.docx"),
        # Windows browsers send backslashes; store one spelling.
        (r"drafts\report.docx", "drafts/report.docx"),
        (r"a\b/c\d.docx", "a/b/c/d.docx"),
        # Ordinary folder-picker output, not worth refusing.
        ("drafts//report.docx", "drafts/report.docx"),
        ("./drafts/./report.docx", "drafts/report.docx"),
        ("  spaced.docx  ", "spaced.docx"),
        ("Q3 Report/final draft.docx", "Q3 Report/final draft.docx"),
    ],
)
def test_paths_are_normalised(raw: str, expected: str) -> None:
    assert normalise_path(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["../escape.docx", "drafts/../../escape.docx", "a/../../b.docx"],
)
def test_traversal_is_rejected(raw: str) -> None:
    """It could never escape the blob store; it would poison the listing instead."""
    with pytest.raises(InvalidPathError, match="escapes"):
        normalise_path(raw)


@pytest.mark.parametrize("raw", ["/etc/passwd", "/report.docx"])
def test_absolute_paths_are_rejected(raw: str) -> None:
    with pytest.raises(InvalidPathError, match="absolute"):
        normalise_path(raw)


def test_windows_drive_letters_are_rejected() -> None:
    with pytest.raises(InvalidPathError, match="drive"):
        normalise_path(r"C:\Users\report.docx")


@pytest.mark.parametrize("raw", ["", "   ", ".", "./", "//"])
def test_empty_paths_are_rejected(raw: str) -> None:
    with pytest.raises(InvalidPathError):
        normalise_path(raw)


@pytest.mark.parametrize("raw", ['a"b.docx', "a<b.docx", "a|b.docx", "a?b.docx", "a*b.docx"])
def test_characters_a_filename_cannot_hold_are_rejected(raw: str) -> None:
    """This project targets Windows explicitly; these cannot be checked out there."""
    with pytest.raises(InvalidPathError, match="cannot hold"):
        normalise_path(raw)


def test_control_characters_are_rejected() -> None:
    with pytest.raises(InvalidPathError, match="control characters"):
        normalise_path("report\x01.docx")


@pytest.mark.parametrize("raw", ["CON.docx", "nul/report.docx", "com1.docx", "LPT9.pdf"])
def test_windows_reserved_names_are_rejected(raw: str) -> None:
    with pytest.raises(InvalidPathError, match="reserved"):
        normalise_path(raw)


@pytest.mark.parametrize("raw", ["trailing./file.docx", "spaced /file.docx"])
def test_segments_ending_in_a_dot_or_space_are_rejected(raw: str) -> None:
    """Windows drops these silently, so two distinct paths would collide."""
    with pytest.raises(InvalidPathError, match="dot or space"):
        normalise_path(raw)


def test_over_long_paths_are_rejected() -> None:
    with pytest.raises(InvalidPathError, match="longer than"):
        normalise_path("a/" * 600 + "file.docx")

    with pytest.raises(InvalidPathError, match="longer than"):
        normalise_path("x" * 300 + ".docx")


# ------------------------------------------------------- the wrapping folder


def test_the_selected_folder_is_stripped_from_every_path() -> None:
    """Picking Q3-Report/ must not nest the repository one level deeper."""
    paths = ["Q3-Report/draft.docx", "Q3-Report/data/costs.xlsx", "Q3-Report/logo.png"]

    assert strip_common_root(paths) == ["draft.docx", "data/costs.xlsx", "logo.png"]


def test_a_genuine_shared_top_level_folder_survives() -> None:
    """Two roots means the selection really did contain folders."""
    paths = ["drafts/one.docx", "final/two.docx"]

    assert strip_common_root(paths) == paths


def test_a_file_at_the_root_prevents_stripping() -> None:
    """Otherwise README.md would be orphaned while its siblings moved up."""
    paths = ["Q3-Report/draft.docx", "README.md"]

    assert strip_common_root(paths) == paths


def test_a_single_file_is_left_alone() -> None:
    assert strip_common_root(["folder/one.docx"]) == ["folder/one.docx"]
    assert strip_common_root([]) == []
