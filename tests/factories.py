"""Builders for real office documents used across the test suite.

These produce genuine OOXML/PDF bytes rather than stub payloads, so content
sniffing, structural diffing and merge logic are all exercised against files a
real editor would produce.
"""

from __future__ import annotations

import io

from docx import Document
from openpyxl import Workbook
from pptx import Presentation
from pypdf import PdfWriter


def make_docx(paragraphs: list[str] | None = None) -> bytes:
    document = Document()
    for text in paragraphs if paragraphs is not None else ["Hello LAN."]:
        document.add_paragraph(text)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def make_xlsx(rows: list[list[object]] | None = None, *, sheet_title: str = "Sheet1") -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = sheet_title
    for row in rows if rows is not None else [["Item", "Qty"], ["Widget", 3]]:
        sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def make_pptx(slide_titles: list[str] | None = None) -> bytes:
    presentation = Presentation()
    layout = presentation.slide_layouts[5]  # "Title Only"
    for title in slide_titles if slide_titles is not None else ["Quarterly Review"]:
        slide = presentation.slides.add_slide(layout)
        slide.shapes.title.text = title
    buffer = io.BytesIO()
    presentation.save(buffer)
    return buffer.getvalue()


def make_pdf(pages: int = 1) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=595, height=842)  # A4 at 72 dpi
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


# A 1x1 PNG. Images are never parsed, so the smallest valid file is enough to
# exercise storage, hashing and listing without pulling in an imaging library.
_TINY_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
)


def make_png() -> bytes:
    return _TINY_PNG
