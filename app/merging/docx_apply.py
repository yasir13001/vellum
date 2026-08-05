"""Writing a merged block sequence back into a real .docx file.

Detecting a clean merge is only half the job — the result has to be a document
people can open. Rather than synthesising a file from scratch (which would throw
away styles, numbering, headers and everything else the block model does not
capture), the merge is applied *to one side's actual document*: paragraphs are
rewritten, inserted or removed in place, so all formatting the merge did not
touch survives untouched.

Known limits, deliberately scoped rather than faked:

* Table structure is preserved as-is; cell *text* merges, but a row added on one
  branch is not grafted into the other's table. Row-level merging needs a model
  of table geometry that the block abstraction does not carry.
* A paragraph's formatting follows the side whose document is used as the
  canvas. Two branches restyling the same paragraph differently is reported as a
  conflict on its text only.
"""

from __future__ import annotations

import contextlib
import copy
import io

from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

from app.diffing.base import DocumentParseError
from app.merging.engine import MergedBlock


def apply_to_docx(canvas: bytes, blocks: list[MergedBlock]) -> bytes:
    """Rewrite ``canvas`` so its content matches ``blocks``.

    ``canvas`` should be the document of whichever side contributed most of the
    formatting — in practice the branch being merged into.
    """
    try:
        document = Document(io.BytesIO(canvas))
    except Exception as exc:
        raise DocumentParseError(f"could not read the .docx file: {exc}") from exc

    body = document.element.body
    paragraph_elements = [child for child in body.iterchildren() if child.tag == qn("w:p")]
    # Only paragraphs holding text take part; empty ones are spacing and were
    # never extracted as blocks, so they must be left exactly where they are.
    content_paragraphs = [
        element for element in paragraph_elements if Paragraph(element, document).text.strip()
    ]

    paragraph_blocks = [b for b in blocks if b.kind in ("paragraph", "heading")]
    cell_blocks = [b for b in blocks if b.kind == "table-cell"]

    _apply_paragraphs(document, body, content_paragraphs, paragraph_blocks)
    _apply_table_cells(document, cell_blocks)

    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _apply_paragraphs(document, body, existing: list, blocks: list[MergedBlock]) -> None:  # noqa: ANN001
    """Line up merged paragraphs against the canvas's paragraphs.

    Extra merged blocks are inserted by cloning a neighbouring paragraph, which
    carries its run properties across so inserted text does not arrive unstyled.
    """
    if not existing and blocks:
        for block in blocks:
            body.append(_new_paragraph_element(document, block, template=None))
        return

    for index, block in enumerate(blocks):
        if index < len(existing):
            _set_paragraph_text(Paragraph(existing[index], document), block.text)
        else:
            template = existing[-1] if existing else None
            element = _new_paragraph_element(document, block, template=template)
            # Insert after the last paragraph rather than at the end of the body,
            # so trailing sectPr / table elements keep their position.
            anchor = existing[-1] if existing else None
            if anchor is not None:
                anchor.addnext(element)
                existing.append(element)
            else:
                body.append(element)

    # Anything the merge dropped is removed from the canvas.
    for leftover in existing[len(blocks) :]:
        leftover.getparent().remove(leftover)


def _set_paragraph_text(paragraph: Paragraph, text: str) -> None:
    """Replace a paragraph's text, keeping the formatting of its first run."""
    if paragraph.text == text:
        return

    runs = paragraph.runs
    if not runs:
        paragraph.add_run(text)
        return

    runs[0].text = text
    for extra in runs[1:]:
        extra._element.getparent().remove(extra._element)


def _new_paragraph_element(document, block: MergedBlock, *, template):  # noqa: ANN001
    if template is not None:
        element = copy.deepcopy(template)
        paragraph = Paragraph(element, document)
        _set_paragraph_text(paragraph, block.text)
    else:
        paragraph = document.add_paragraph(block.text)
        element = paragraph._element

    style = block.attributes.get("style")
    if style:
        # A style the package does not define is skipped: the text still lands,
        # which matters more than the heading level.
        with contextlib.suppress(KeyError):
            paragraph.style = style
    return element


def _apply_table_cells(document, blocks: list[MergedBlock]) -> None:  # noqa: ANN001
    """Apply merged text to table cells, addressed the way the extractor named them."""
    if not blocks:
        return

    by_label = {block.label: block for block in blocks}
    for table_number, table in enumerate(_tables_in_order(document), start=1):
        for row_index, row in enumerate(table.rows, start=1):
            for column_index, cell in enumerate(row.cells, start=1):
                label = f"Table {table_number}, row {row_index}, column {column_index}"
                block = by_label.get(label)
                if block is None:
                    continue
                paragraphs = [p for p in cell.paragraphs if p.text.strip()]
                if paragraphs:
                    _set_paragraph_text(paragraphs[0], block.text)
                    for extra in paragraphs[1:]:
                        extra._element.getparent().remove(extra._element)
                elif cell.paragraphs:
                    _set_paragraph_text(cell.paragraphs[0], block.text)


def _tables_in_order(document) -> list[Table]:  # noqa: ANN001
    return [
        Table(child, document)
        for child in document.element.body.iterchildren()
        if child.tag == qn("w:tbl")
    ]
