"""Render an approved CV version to a PDF (Phase 10b, ADR-028).

* **Stored sections only.** The PDF is drawn from :class:`cv.CvSection` text
  with a built-in font: no HTML, no images, no external fetch.
* **Deterministic.** The same sections give the same bytes. There is no
  creation date, no random file id and no XMP packet.
* **No metadata beyond a title.** Author, creator, producer and dates are
  blank, so no username, path or tool version leaks.
* **Bounded.** At most :data:`MAX_PAGES` pages and :data:`MAX_BYTES` bytes.
"""

from __future__ import annotations

from collections.abc import Sequence

import pymupdf

from .cv import CvSection
from .errors import SendError

MAX_BYTES = 2 * 1024 * 1024
MAX_PAGES = 20
PAGE_WIDTH, PAGE_HEIGHT = 595, 842  # A4 in points
MARGIN = 56
BODY_SIZE = 10.5
HEADING_SIZE = 12.5
LEADING = 1.35
TITLE = "Curriculum vitae"


class _Layout:
    def __init__(self) -> None:
        self.doc = pymupdf.open()
        self.regular = pymupdf.Font("helv")
        self.bold = pymupdf.Font("hebo")
        self.page: pymupdf.Page | None = None
        self.writer: pymupdf.TextWriter | None = None
        self.y = 0.0
        self._new_page()

    def _new_page(self) -> None:
        self._flush()
        if self.doc.page_count >= MAX_PAGES:
            raise SendError(f"the CV is longer than {MAX_PAGES} pages.", code="cv_pdf_too_large")
        self.page = self.doc.new_page(width=PAGE_WIDTH, height=PAGE_HEIGHT)
        self.writer = pymupdf.TextWriter(self.page.rect)
        self.y = MARGIN

    def _flush(self) -> None:
        if self.page is not None and self.writer is not None:
            self.writer.write_text(self.page)

    def _wrap(self, text: str, font: pymupdf.Font, size: float, width: float) -> list[str]:
        lines: list[str] = []
        current = ""
        for word in text.split():
            candidate = f"{current} {word}" if current else word
            if font.text_length(candidate, fontsize=size) <= width or not current:
                current = candidate
            else:
                lines.append(current)
                current = word
        if current:
            lines.append(current)
        return lines

    def text(
        self, text: str, *, bold: bool = False, size: float = BODY_SIZE, indent: float = 0
    ) -> None:
        font = self.bold if bold else self.regular
        width = PAGE_WIDTH - 2 * MARGIN - indent
        for line in self._wrap(text, font, size, width):
            if self.y + size * LEADING > PAGE_HEIGHT - MARGIN:
                self._new_page()
            self.y += size * LEADING
            assert self.writer is not None
            self.writer.append((MARGIN + indent, self.y), line, font=font, fontsize=size)

    def gap(self, points: float) -> None:
        self.y += points

    def finish(self) -> bytes:
        self._flush()
        self.doc.set_metadata({"title": TITLE})
        self.doc.del_xml_metadata()
        # Embed only the glyphs used: a fallback CJK font is ~1.7 MB whole.
        self.doc.subset_fonts()
        data = self.doc.tobytes(garbage=4, deflate=True, no_new_id=True)
        self.doc.close()
        return data


def render(sections: Sequence[CvSection]) -> bytes:
    """The CV as PDF bytes, drawn only from the stored section text."""

    if not any(section.bullets or section.heading for section in sections):
        raise SendError("the CV has no content to attach.", code="cv_pdf_empty")
    layout = _Layout()
    for index, section in enumerate(sections):
        if section.heading:
            if index:
                layout.gap(BODY_SIZE * 0.8)
            layout.text(section.heading, bold=True, size=HEADING_SIZE)
            layout.gap(2)
        for bullet in section.bullets:
            if section.heading is None:
                layout.text(bullet)
            else:
                layout.text(f"• {bullet}", indent=10)
    data = layout.finish()
    if len(data) > MAX_BYTES:
        raise SendError("the CV PDF is larger than 2 MB.", code="cv_pdf_too_large")
    return data
