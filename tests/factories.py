"""Builders for real office documents used across the test suite.

These produce genuine OOXML/PDF bytes rather than stub payloads, so content
sniffing, structural diffing and merge logic are all exercised against files a
real editor would produce.
"""

from __future__ import annotations

import io
import re
import zipfile

from docx import Document
from openpyxl import Workbook
from pptx import Presentation
from pypdf import PdfWriter

# Any fixed point in the past. The value is irrelevant; that it never changes is
# the entire point.
_FIXED_TIMESTAMP = (2020, 1, 1, 0, 0, 0)


# openpyxl writes the current time into the package itself, not just into the
# ZIP metadata, so freezing entry timestamps is not enough on its own.
_TIMESTAMP_ELEMENT = re.compile(
    rb"(<dcterms:(?:created|modified)[^>]*>)[^<]*(</dcterms:(?:created|modified)>)"
)


def _deterministic(data: bytes) -> bytes:
    """Rebuild an OOXML package so the same document produces the same bytes.

    Every OOXML writer stamps each ZIP entry with the current time, and openpyxl
    additionally records created/modified inside docProps/core.xml. Building the
    "same" document twice therefore produced different bytes.

    ZIP timestamps have two-second granularity, so two calls usually agreed and
    occasionally did not. That made any test comparing two freshly built
    documents pass locally and fail in CI roughly one run in three — which is
    exactly how it behaved before this was tracked down.

    Callers that mean "the same file" now get the same bytes.
    """
    source = zipfile.ZipFile(io.BytesIO(data))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as target:
        # Sorted, because the writer's own ordering is not guaranteed either.
        for name in sorted(source.namelist()):
            content = source.read(name)
            if name.endswith("core.xml"):
                content = _TIMESTAMP_ELEMENT.sub(rb"\g<1>2020-01-01T00:00:00Z\g<2>", content)
            info = zipfile.ZipInfo(name, date_time=_FIXED_TIMESTAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = source.getinfo(name).external_attr
            target.writestr(info, content)
    return buffer.getvalue()


def make_docx(paragraphs: list[str] | None = None) -> bytes:
    document = Document()
    for text in paragraphs if paragraphs is not None else ["Hello LAN."]:
        document.add_paragraph(text)
    buffer = io.BytesIO()
    document.save(buffer)
    return _deterministic(buffer.getvalue())


def make_xlsx(rows: list[list[object]] | None = None, *, sheet_title: str = "Sheet1") -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = sheet_title
    for row in rows if rows is not None else [["Item", "Qty"], ["Widget", 3]]:
        sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return _deterministic(buffer.getvalue())


def make_pptx(slide_titles: list[str] | None = None) -> bytes:
    presentation = Presentation()
    layout = presentation.slide_layouts[5]  # "Title Only"
    for title in slide_titles if slide_titles is not None else ["Quarterly Review"]:
        slide = presentation.slides.add_slide(layout)
        slide.shapes.title.text = title
    buffer = io.BytesIO()
    presentation.save(buffer)
    return _deterministic(buffer.getvalue())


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
