"""Generating empty documents.

Someone starting a new document should not have to open Word, save an empty
file, and upload it. These produce the smallest valid file of each format, so
the first commit is a real document the editor can open rather than a placeholder.

PDF is deliberately absent. A PDF is a rendering of something else, and a blank
one cannot meaningfully be authored in the editor — PDFs are supported for
upload, viewing and annotation instead.
"""

from __future__ import annotations

import io

from docx import Document
from openpyxl import Workbook
from pptx import Presentation

from app.storage.filetypes import FileType

# The formats worth creating from nothing, in the order the UI offers them.
CREATABLE_TYPES: tuple[FileType, ...] = (FileType.docx, FileType.xlsx, FileType.pptx)

TYPE_LABELS: dict[FileType, str] = {
    FileType.docx: "Word document (.docx)",
    FileType.xlsx: "Excel workbook (.xlsx)",
    FileType.pptx: "PowerPoint presentation (.pptx)",
    FileType.pdf: "PDF (upload only)",
}


class BlankNotSupportedError(Exception):
    """No blank document can be generated for this format."""


def create_blank(file_type: FileType, *, title: str | None = None) -> bytes:
    """An empty but valid document of the given format."""
    if file_type not in CREATABLE_TYPES:
        raise BlankNotSupportedError(
            f"blank .{file_type.value} documents cannot be created; upload one instead"
        )

    builders = {
        FileType.docx: _blank_docx,
        FileType.xlsx: _blank_xlsx,
        FileType.pptx: _blank_pptx,
    }
    return builders[file_type](title)


def _blank_docx(title: str | None) -> bytes:
    document = Document()
    if title:
        document.core_properties.title = title
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _blank_xlsx(title: str | None) -> bytes:
    workbook = Workbook()
    if title:
        workbook.properties.title = title
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _blank_pptx(title: str | None) -> bytes:
    presentation = Presentation()
    # A deck with no slides opens as an empty shell that some viewers refuse;
    # layout 6 is the blank layout, giving one slide to start on.
    presentation.slides.add_slide(presentation.slide_layouts[6])
    if title:
        presentation.core_properties.title = title
    buffer = io.BytesIO()
    presentation.save(buffer)
    return buffer.getvalue()
