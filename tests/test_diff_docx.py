"""Unit tests for the .docx structural diff engine.

The point of structural diffing is that it reports what a *reader* would call a
change. These tests are written against that standard: resaving an untouched
document must report nothing, an inserted paragraph must not make every later
paragraph look rewritten, and a reworded sentence must come back as one edit.
"""

from __future__ import annotations

import io

import pytest
from docx import Document

from app import diffing
from app.diffing.base import ChangeType, word_diff
from app.storage.filetypes import FileType
from tests.factories import make_docx


def diff(before: list[str], after: list[str]):
    return diffing.diff_documents(make_docx(before), make_docx(after), FileType.docx)


def kinds(result) -> list[tuple[str, str | None, str | None]]:
    return [(c.change_type.value, c.before, c.after) for c in result.changes]


# ------------------------------------------------------------------ extraction


def test_extraction_reads_paragraphs_in_document_order() -> None:
    model = diffing.extract(make_docx(["First.", "Second.", "Third."]), FileType.docx)

    assert [b.text for b in model.blocks] == ["First.", "Second.", "Third."]
    assert [b.label for b in model.blocks] == ["Paragraph 1", "Paragraph 2", "Paragraph 3"]


def test_empty_paragraphs_are_ignored() -> None:
    """Spacing changes are not content changes."""
    model = diffing.extract(make_docx(["Real text.", "", "   ", "More text."]), FileType.docx)

    assert [b.text for b in model.blocks] == ["Real text.", "More text."]


def test_headings_are_distinguished_from_body_text() -> None:
    document = Document()
    document.add_heading("Chapter One", level=1)
    document.add_paragraph("Body text.")
    buffer = io.BytesIO()
    document.save(buffer)

    model = diffing.extract(buffer.getvalue(), FileType.docx)

    by_text = {b.text: b for b in model.blocks}
    assert by_text["Chapter One"].kind == "heading"
    assert by_text["Body text."].kind == "paragraph"


def test_table_cells_are_extracted_with_addressable_labels() -> None:
    """python-docx's `.paragraphs` skips tables entirely, so this is easy to miss."""
    document = Document()
    document.add_paragraph("Intro.")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Region"
    table.cell(0, 1).text = "Revenue"
    table.cell(1, 0).text = "North"
    table.cell(1, 1).text = "1200"
    buffer = io.BytesIO()
    document.save(buffer)

    model = diffing.extract(buffer.getvalue(), FileType.docx)

    cells = [b for b in model.blocks if b.kind == "table-cell"]
    assert [b.text for b in cells] == ["Region", "Revenue", "North", "1200"]
    assert cells[3].label == "Table 1, row 2, column 2"
    assert model.properties["tables"] == 1


def test_a_merged_cell_is_reported_once_not_once_per_column() -> None:
    """`row.cells` walks the grid, so a merged cell repeats for every column it spans.

    Reported from real use: a quotation table with cells merged across four
    columns produced four identical "modified" entries for one edit.
    """
    document = Document()
    table = document.add_table(rows=2, cols=5)
    table.cell(0, 0).text = "Item"
    table.cell(1, 1).merge(table.cell(1, 4)).text = "Inclusive of all taxes"
    buffer = io.BytesIO()
    document.save(buffer)

    model = diffing.extract(buffer.getvalue(), FileType.docx)

    cells = [b for b in model.blocks if b.kind == "table-cell"]
    assert [b.text for b in cells] == ["Item", "Inclusive of all taxes"]
    assert cells[1].label == "Table 1, row 2, column 2", "anchored at its first position"


def test_editing_a_merged_cell_reports_a_single_change() -> None:
    def build(note: str) -> bytes:
        document = Document()
        table = document.add_table(rows=2, cols=5)
        table.cell(0, 0).text = "Item"
        table.cell(1, 1).merge(table.cell(1, 4)).text = note
        buffer = io.BytesIO()
        document.save(buffer)
        return buffer.getvalue()

    result = diffing.diff_documents(
        build("Inclusive of tax"), build("Excluding tax"), FileType.docx
    )

    assert result.total_changes == 1, [c.label for c in result.changes]
    assert result.changes[0].label == "Table 1, row 2, column 2"


def test_a_vertically_merged_cell_is_also_reported_once() -> None:
    document = Document()
    table = document.add_table(rows=3, cols=2)
    table.cell(0, 0).merge(table.cell(2, 0)).text = "Spans every row"
    table.cell(0, 1).text = "One"
    buffer = io.BytesIO()
    document.save(buffer)

    model = diffing.extract(buffer.getvalue(), FileType.docx)

    spanning = [b for b in model.blocks if b.text == "Spans every row"]
    assert len(spanning) == 1


def test_unparseable_content_raises_a_clear_error() -> None:
    with pytest.raises(diffing.DocumentParseError):
        diffing.extract(b"this is not a docx", FileType.docx)


# ------------------------------------------------------------------- no changes


def test_identical_documents_report_no_changes() -> None:
    result = diff(["Alpha.", "Beta."], ["Alpha.", "Beta."])

    assert result.is_empty
    assert result.changes == []
    assert result.unchanged == 2
    assert result.summary_line() == "no content changes"


def test_resaving_the_same_content_produces_no_diff() -> None:
    """OOXML is a ZIP, so two saves differ byte-wise while meaning the same thing."""
    first = make_docx(["Unchanged content."])
    second = make_docx(["Unchanged content."])

    result = diffing.diff_documents(first, second, FileType.docx)

    assert result.is_empty


# ---------------------------------------------------------------- basic changes


def test_appended_paragraph_is_reported_as_a_single_addition() -> None:
    result = diff(["One.", "Two."], ["One.", "Two.", "Three."])

    assert result.added == 1
    assert result.removed == 0
    assert result.modified == 0
    assert result.unchanged == 2
    assert kinds(result) == [("added", None, "Three.")]


def test_deleted_paragraph_is_reported_as_a_single_removal() -> None:
    result = diff(["One.", "Two.", "Three."], ["One.", "Three."])

    assert kinds(result) == [("removed", "Two.", None)]
    assert result.unchanged == 2


def test_inserting_in_the_middle_does_not_rewrite_everything_after_it() -> None:
    """The whole reason for sequence matching rather than positional comparison."""
    before = ["One.", "Two.", "Three.", "Four."]
    after = ["One.", "INSERTED.", "Two.", "Three.", "Four."]

    result = diff(before, after)

    assert result.added == 1
    assert result.modified == 0
    assert result.removed == 0
    assert result.unchanged == 4


def test_edited_paragraph_is_reported_as_modified_not_as_add_plus_delete() -> None:
    result = diff(
        ["Revenue grew by 5% in Q3.", "Costs were flat."],
        ["Revenue grew by 12% in Q3.", "Costs were flat."],
    )

    assert result.modified == 1
    assert result.added == result.removed == 0
    change = result.changes[0]
    assert change.change_type is ChangeType.modified
    assert change.before == "Revenue grew by 5% in Q3."
    assert change.after == "Revenue grew by 12% in Q3."


def test_modified_paragraph_carries_a_word_level_diff() -> None:
    result = diff(["The quick brown fox jumps."], ["The quick red fox leaps."])

    runs = result.changes[0].word_diff
    assert runs is not None
    assert ("delete", "brown") in runs
    assert ("insert", "red") in runs
    assert any(op == "equal" and "quick" in text for op, text in runs)


def test_wholesale_replacement_is_not_paired_as_an_edit() -> None:
    """Unrelated text must not produce a nonsensical word diff against the old text."""
    result = diff(["Quarterly revenue analysis."], ["Bibliography and references."])

    assert result.modified == 0
    assert result.added == 1
    assert result.removed == 1


def test_reordering_paragraphs_is_reported_as_a_move_not_a_rewrite() -> None:
    result = diff(["Alpha.", "Beta.", "Gamma."], ["Gamma.", "Alpha.", "Beta."])

    # Reported as one block relocating, not as three paragraphs being edited.
    assert result.modified == 0
    assert result.added == 1
    assert result.removed == 1
    assert result.unchanged == 2


# ------------------------------------------------------------ style and tables


def test_an_absent_style_is_the_default_style_not_a_change() -> None:
    """A paragraph with no explicit style *is* Normal.

    Reported from real use: an editor round-trip wrote explicit styles into a
    Word document that had none, and every untouched paragraph came back as
    "modified — style: none -> Normal", burying the one real edit.
    """
    from app.diffing.docx import DEFAULT_PARAGRAPH_STYLE, _paragraph_block

    document = Document()
    document.add_paragraph("TAKAI EXPERTS SERVICES")

    block = _paragraph_block(document.paragraphs[0], key="p1", label="Paragraph 1")

    assert block.attributes["style"] == DEFAULT_PARAGRAPH_STYLE, (
        "the default style must be recorded explicitly, so it cannot differ from itself"
    )


def test_a_paragraph_whose_style_cannot_be_resolved_falls_back_to_the_default(
    monkeypatch,
) -> None:
    """Word files reference styles missing from styles.xml; that is not an edit."""
    from app.diffing import docx as docx_module

    document = Document()
    document.add_paragraph("Body text.")
    monkeypatch.setattr(docx_module, "_style_name", lambda _paragraph: None)

    block = docx_module._paragraph_block(
        document.paragraphs[0], key="p1", label="Paragraph 1"
    )

    assert block.attributes["style"] == docx_module.DEFAULT_PARAGRAPH_STYLE
    assert block.kind == "paragraph"


def test_unstyled_and_explicitly_normal_paragraphs_do_not_differ() -> None:
    unstyled = Document()
    unstyled.add_paragraph("Signature")
    first = io.BytesIO()
    unstyled.save(first)

    explicit = Document()
    paragraph = explicit.add_paragraph("Signature")
    paragraph.style = explicit.styles["Normal"]
    second = io.BytesIO()
    explicit.save(second)

    result = diffing.diff_documents(first.getvalue(), second.getvalue(), FileType.docx)

    assert result.is_empty, [c.attribute_changes for c in result.changes]


def test_restyling_a_paragraph_is_a_change_even_with_identical_text() -> None:
    plain = Document()
    plain.add_paragraph("Chapter One")
    plain_buffer = io.BytesIO()
    plain.save(plain_buffer)

    styled = Document()
    styled.add_heading("Chapter One", level=1)
    styled_buffer = io.BytesIO()
    styled.save(styled_buffer)

    result = diffing.diff_documents(
        plain_buffer.getvalue(), styled_buffer.getvalue(), FileType.docx
    )

    assert result.modified == 1
    assert "style" in result.changes[0].attribute_changes


def test_editing_a_table_cell_reports_that_cell() -> None:
    def build(revenue: str) -> bytes:
        document = Document()
        table = document.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "North"
        table.cell(0, 1).text = revenue
        buffer = io.BytesIO()
        document.save(buffer)
        return buffer.getvalue()

    result = diffing.diff_documents(build("1200"), build("1450"), FileType.docx)

    assert result.modified == 1
    change = result.changes[0]
    assert change.kind == "table-cell"
    assert change.label == "Table 1, row 1, column 2"
    assert (change.before, change.after) == ("1200", "1450")


def test_adding_a_table_row_is_reported_as_added_cells() -> None:
    def build(rows: int) -> bytes:
        document = Document()
        table = document.add_table(rows=rows, cols=1)
        for index in range(rows):
            table.cell(index, 0).text = f"Row {index + 1}"
        buffer = io.BytesIO()
        document.save(buffer)
        return buffer.getvalue()

    result = diffing.diff_documents(build(2), build(3), FileType.docx)

    assert result.added == 1
    assert result.changes[0].after == "Row 3"


# ---------------------------------------------------------------- summary shape


def test_summary_counts_and_line() -> None:
    result = diff(["Keep.", "Edit me now.", "Delete me."], ["Keep.", "Edit me later.", "Added."])

    assert result.summary_line() == "+1 -1 ~1"
    assert result.total_changes == 3


def test_diff_serializes_to_storable_json() -> None:
    """The result is persisted in a JSON column, so it must round-trip."""
    import json

    result = diff(["Before text."], ["After text."])
    payload = result.to_dict()

    restored = json.loads(json.dumps(payload))

    assert restored["format"] == "docx"
    assert restored["summary"]["modified"] == 1
    assert restored["changes"][0]["change_type"] == "modified"
    assert isinstance(restored["changes"][0]["word_diff"], list)


def test_large_diffs_are_truncated_but_report_the_true_total() -> None:
    """A rewritten document must not put an unbounded blob in the database."""
    before = [f"Original paragraph {i}." for i in range(700)]
    after = [f"Totally different line {i}!" for i in range(700)]

    result = diffing.diff_documents(make_docx(before), make_docx(after), FileType.docx)

    assert result.truncated is True
    assert len(result.changes) == 500
    assert result.total_changes == 1400


# ------------------------------------------------------------------- word diff


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        ("same text", "same text", [("equal", "same text")]),
        ("", "brand new", [("insert", "brand new")]),
        ("all gone", "", [("delete", "all gone")]),
        ("a b c", "a x c", [("equal", "a"), ("delete", "b"), ("insert", "x"), ("equal", "c")]),
    ],
)
def test_word_diff_runs(before: str, after: str, expected: list) -> None:
    assert word_diff(before, after) == expected


def test_unsupported_format_is_reported_clearly() -> None:
    assert diffing.supports(FileType.docx) is True
    assert diffing.supports(FileType.pdf) is False

    with pytest.raises(diffing.UnsupportedDiffFormatError):
        diffing.get_handler(FileType.pdf)
