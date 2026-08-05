"""Structural extraction for Word documents.

python-docx's ``Document.paragraphs`` only returns top-level body paragraphs, so
anything inside a table is invisible to it — and tables are where most of the
substantive content in a report lives. The body's XML is therefore walked in
document order, which keeps paragraphs and tables interleaved exactly as a reader
sees them and gives every block a stable, human-readable address.
"""

from __future__ import annotations

import io

from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

from app.diffing.base import Block, DocumentModel, DocumentParseError
from app.storage.filetypes import FileType


class DocxHandler:
    file_type = FileType.docx

    def extract(self, data: bytes) -> DocumentModel:
        try:
            document = Document(io.BytesIO(data))
        except Exception as exc:  # python-docx raises a variety of types
            raise DocumentParseError(f"could not read the .docx file: {exc}") from exc

        blocks: list[Block] = []
        paragraph_number = 0
        table_number = 0

        for child in document.element.body.iterchildren():
            if child.tag == qn("w:p"):
                paragraph_number += 1
                block = _paragraph_block(
                    Paragraph(child, document),
                    key=f"p{paragraph_number}",
                    label=f"Paragraph {paragraph_number}",
                )
                if block is not None:
                    blocks.append(block)
            elif child.tag == qn("w:tbl"):
                table_number += 1
                blocks.extend(_table_blocks(Table(child, document), table_number))

        return DocumentModel(
            file_type=FileType.docx,
            blocks=blocks,
            properties={
                "paragraphs": paragraph_number,
                "tables": table_number,
                "sections": len(document.sections),
            },
        )


def _paragraph_block(paragraph: Paragraph, *, key: str, label: str) -> Block | None:
    text = paragraph.text.strip()
    style = _style_name(paragraph)

    # An empty paragraph carries no content and no formatting worth reporting;
    # keeping them would make every spacing tweak look like a content change.
    if not text:
        return None

    attributes = {}
    if style:
        attributes["style"] = style

    return Block(
        key=key,
        text=text,
        label=label,
        kind="heading" if style and style.lower().startswith("heading") else "paragraph",
        attributes=attributes,
    )


def _style_name(paragraph: Paragraph) -> str | None:
    try:
        return paragraph.style.name if paragraph.style is not None else None
    except (KeyError, AttributeError):  # style referenced but not defined in the package
        return None


def _table_blocks(table: Table, table_number: int) -> list[Block]:
    """One block per non-empty cell.

    Addressing by row/column rather than by a flat counter means inserting a row
    shifts the addresses of everything below it, which is correct: the diff then
    reports the insertion instead of claiming every later cell was rewritten.
    """
    blocks: list[Block] = []
    for row_index, row in enumerate(table.rows, start=1):
        for column_index, cell in enumerate(row.cells, start=1):
            text = "\n".join(p.text.strip() for p in cell.paragraphs if p.text.strip())
            if not text:
                continue
            blocks.append(
                Block(
                    key=f"t{table_number}r{row_index}c{column_index}",
                    text=text,
                    label=f"Table {table_number}, row {row_index}, column {column_index}",
                    kind="table-cell",
                )
            )
    return blocks
