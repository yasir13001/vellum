"""Tests for the three-way merge.

The properties under test, in order of importance:

1. **Nothing is silently lost.** Overlapping edits always surface as a conflict.
2. **Non-overlapping edits combine.** Otherwise branching is pointless.
3. **The output is a real document** that opens and contains the merged text.
"""

from __future__ import annotations

import pytest

from app import merging
from app.diffing import extract
from app.merging.engine import ConflictKind, Side
from app.storage.filetypes import FileType
from tests.factories import make_docx


def merge(base: list[str], ours: list[str], theirs: list[str]) -> merging.MergeResult:
    return merging.merge_documents(
        make_docx(base), make_docx(ours), make_docx(theirs), FileType.docx
    )


def texts(result: merging.MergeResult) -> list[str]:
    return [b.text for b in result.blocks if b.text.strip()]


# ------------------------------------------------------------ clean auto-merge


def test_edits_to_different_paragraphs_merge_cleanly() -> None:
    """The case that makes branch-and-merge worth building."""
    base = ["Intro.", "Body.", "Conclusion."]
    ours = ["Intro rewritten by Alice.", "Body.", "Conclusion."]
    theirs = ["Intro.", "Body.", "Conclusion rewritten by Bob."]

    result = merge(base, ours, theirs)

    assert not result.has_conflicts
    assert texts(result) == [
        "Intro rewritten by Alice.",
        "Body.",
        "Conclusion rewritten by Bob.",
    ]


def test_one_sided_edit_is_taken_not_reported_as_a_conflict() -> None:
    result = merge(["A.", "B."], ["A edited.", "B."], ["A.", "B."])

    assert not result.has_conflicts
    assert texts(result) == ["A edited.", "B."]
    assert result.taken_from_ours == 1


def test_identical_edits_on_both_branches_are_not_a_conflict() -> None:
    """Two people applying the same agreed correction must not deadlock the merge."""
    result = merge(["Teh report."], ["The report."], ["The report."])

    assert not result.has_conflicts
    assert texts(result) == ["The report."]
    assert result.auto_merged == 1


def test_additions_at_different_places_both_survive() -> None:
    base = ["Middle."]
    ours = ["Alice's opener.", "Middle."]
    theirs = ["Middle.", "Bob's closer."]

    result = merge(base, ours, theirs)

    assert not result.has_conflicts
    assert texts(result) == ["Alice's opener.", "Middle.", "Bob's closer."]


def test_identical_additions_are_not_duplicated() -> None:
    base = ["Existing."]
    added = ["Existing.", "Agreed new line."]

    result = merge(base, added, added)

    assert not result.has_conflicts
    assert texts(result) == ["Existing.", "Agreed new line."]


def test_deletion_on_one_side_is_honoured() -> None:
    base = ["Keep.", "Remove me.", "Keep too."]

    result = merge(base, ["Keep.", "Keep too."], base)

    assert not result.has_conflicts
    assert texts(result) == ["Keep.", "Keep too."]


def test_both_sides_deleting_the_same_block_agree() -> None:
    base = ["Keep.", "Doomed."]
    without = ["Keep."]

    result = merge(base, without, without)

    assert not result.has_conflicts
    assert texts(result) == ["Keep."]


def test_no_changes_on_either_side_is_a_no_op() -> None:
    same = ["Alpha.", "Beta."]

    result = merge(same, same, same)

    assert not result.has_conflicts
    assert texts(result) == same


# ------------------------------------------------------------------- conflicts


def test_both_branches_editing_the_same_paragraph_conflicts() -> None:
    """The core safety property: neither edit may be silently discarded."""
    result = merge(
        ["Revenue grew by 5%."],
        ["Revenue grew by 12%."],
        ["Revenue grew by 9%."],
    )

    assert result.has_conflicts
    conflict = result.conflicts[0]
    assert conflict.kind is ConflictKind.both_modified
    assert conflict.base == "Revenue grew by 5%."
    assert conflict.ours == "Revenue grew by 12%."
    assert conflict.theirs == "Revenue grew by 9%."


def test_edit_versus_delete_conflicts() -> None:
    """Neither answer is safe automatically: one resurrects content, one discards an edit."""
    result = merge(["Keep.", "Contested."], ["Keep.", "Contested and edited."], ["Keep."])

    assert result.has_conflicts
    conflict = result.conflicts[0]
    assert conflict.kind is ConflictKind.modified_deleted
    assert conflict.ours == "Contested and edited."
    assert conflict.theirs is None


def test_different_insertions_at_the_same_position_conflict() -> None:
    base = ["Start.", "End."]
    ours = ["Start.", "Alice's paragraph.", "End."]
    theirs = ["Start.", "Bob's paragraph.", "End."]

    result = merge(base, ours, theirs)

    assert result.has_conflicts
    conflict = result.conflicts[0]
    assert conflict.kind is ConflictKind.both_added
    assert conflict.ours == "Alice's paragraph."
    assert conflict.theirs == "Bob's paragraph."


def test_a_clean_merge_and_a_conflict_can_coexist() -> None:
    """One contested paragraph must not block the rest of the merge."""
    base = ["Intro.", "Contested.", "Outro."]
    ours = ["Intro edited by Alice.", "Alice's version.", "Outro."]
    theirs = ["Intro.", "Bob's version.", "Outro edited by Bob."]

    result = merge(base, ours, theirs)

    assert len(result.unresolved) == 1
    assert result.taken_from_ours >= 1
    assert result.taken_from_theirs >= 1


# ------------------------------------------------------------------ resolution


def test_resolving_by_choosing_a_side() -> None:
    result = merge(["Original."], ["Alice's text."], ["Bob's text."])
    conflict_id = result.conflicts[0].id

    merging.apply_resolutions(result, {conflict_id: {"choice": "theirs"}})

    assert not result.has_conflicts
    assert result.conflicts[0].resolved_with is Side.theirs
    assert texts(result) == ["Bob's text."]


def test_resolving_with_manually_combined_text() -> None:
    """The point of a resolution UI: neither side has to be discarded wholesale."""
    result = merge(["Original."], ["Alice's text."], ["Bob's text."])
    conflict_id = result.conflicts[0].id

    merging.apply_resolutions(
        result, {conflict_id: {"choice": "manual", "text": "Alice's and Bob's text combined."}}
    )

    assert not result.has_conflicts
    assert texts(result) == ["Alice's and Bob's text combined."]


def test_resolving_a_modify_delete_conflict_by_accepting_the_deletion() -> None:
    result = merge(["Keep.", "Contested."], ["Keep.", "Contested and edited."], ["Keep."])
    conflict_id = result.conflicts[0].id

    merging.apply_resolutions(result, {conflict_id: {"choice": "theirs"}})

    assert not result.has_conflicts
    assert texts(result) == ["Keep."], "choosing the deleting side must drop the block"


def test_manual_resolution_requires_text() -> None:
    result = merge(["Original."], ["Alice."], ["Bob."])

    with pytest.raises(ValueError, match="needs 'text'"):
        merging.apply_resolutions(result, {result.conflicts[0].id: {"choice": "manual"}})


def test_unknown_conflict_id_is_rejected() -> None:
    result = merge(["Original."], ["Alice."], ["Bob."])

    with pytest.raises(KeyError):
        merging.apply_resolutions(result, {"nope": {"choice": "ours"}})


def test_building_output_while_conflicts_remain_is_refused() -> None:
    """A half-merged document must never reach the blob store."""
    result = merge(["Original."], ["Alice."], ["Bob."])

    with pytest.raises(ValueError, match="unresolved"):
        merging.build_merged(result, canvas=make_docx(["Alice."]), file_type=FileType.docx)


# --------------------------------------------------------------- real output


def test_clean_merge_produces_an_openable_document_with_merged_content() -> None:
    base = ["Intro.", "Body.", "Conclusion."]
    ours = ["Intro by Alice.", "Body.", "Conclusion."]
    theirs = ["Intro.", "Body.", "Conclusion by Bob."]
    result = merge(base, ours, theirs)

    merged_bytes = merging.build_merged(
        result, canvas=make_docx(ours), file_type=FileType.docx
    )

    reopened = extract(merged_bytes, FileType.docx)
    assert [b.text for b in reopened.blocks] == [
        "Intro by Alice.",
        "Body.",
        "Conclusion by Bob.",
    ]


def test_merged_output_grows_when_both_sides_added_content() -> None:
    base = ["Middle."]
    ours = ["Alice's opener.", "Middle."]
    theirs = ["Middle.", "Bob's closer."]
    result = merge(base, ours, theirs)

    merged_bytes = merging.build_merged(result, canvas=make_docx(ours), file_type=FileType.docx)

    reopened = extract(merged_bytes, FileType.docx)
    assert [b.text for b in reopened.blocks] == [
        "Alice's opener.",
        "Middle.",
        "Bob's closer.",
    ]


def test_merged_output_shrinks_when_a_paragraph_was_deleted() -> None:
    base = ["Keep.", "Remove me.", "Keep too."]
    ours = ["Keep.", "Remove me.", "Keep too."]
    theirs = ["Keep.", "Keep too."]
    result = merge(base, ours, theirs)

    merged_bytes = merging.build_merged(result, canvas=make_docx(ours), file_type=FileType.docx)

    reopened = extract(merged_bytes, FileType.docx)
    assert [b.text for b in reopened.blocks] == ["Keep.", "Keep too."]


def test_resolved_conflict_reaches_the_output_document() -> None:
    result = merge(["Original."], ["Alice's text."], ["Bob's text."])
    merging.apply_resolutions(
        result, {result.conflicts[0].id: {"choice": "manual", "text": "Agreed text."}}
    )

    merged_bytes = merging.build_merged(
        result, canvas=make_docx(["Alice's text."]), file_type=FileType.docx
    )

    reopened = extract(merged_bytes, FileType.docx)
    assert [b.text for b in reopened.blocks] == ["Agreed text."]


def test_unsupported_formats_are_refused_clearly() -> None:
    assert merging.supports(FileType.docx) is True
    assert merging.supports(FileType.pdf) is False

    with pytest.raises(merging.UnsupportedMergeFormatError):
        merging.merge_documents(b"", b"", b"", FileType.pdf)
