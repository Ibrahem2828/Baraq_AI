from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from docx import Document
from pptx import Presentation
from pypdf import PdfReader

from app.core.config import Settings, get_settings
from app.core.errors import ValidationFailure


@dataclass(frozen=True, slots=True)
class ExtractedPage:
    page_number: int | None
    text: str
    section_title: str | None = None


@dataclass(frozen=True, slots=True)
class ExtractedDocument:
    pages: list[ExtractedPage]
    metadata: dict[str, str | int | float | bool | None]

    @property
    def full_text(self) -> str:
        return "\n\n".join(page.text for page in self.pages if page.text.strip())


@dataclass(frozen=True, slots=True)
class ExtractionLimits:
    """Ceilings enforced during extraction, i.e. before chunking/embedding
    spend. See the matching settings in app/core/config.py for rationale."""

    max_pages: int
    max_characters: int
    max_archive_entries: int
    max_archive_uncompressed_bytes: int
    max_archive_compression_ratio: int
    max_archive_xml_part_bytes: int

    @classmethod
    def from_settings(cls, settings: Settings) -> ExtractionLimits:
        return cls(
            max_pages=settings.max_source_pages,
            max_characters=settings.max_source_characters,
            max_archive_entries=settings.max_archive_entries,
            max_archive_uncompressed_bytes=settings.max_archive_uncompressed_bytes,
            max_archive_compression_ratio=settings.max_archive_compression_ratio,
            max_archive_xml_part_bytes=settings.max_archive_xml_part_bytes,
        )


class _CharacterBudget:
    """Running total of extracted characters; raises once the cap is crossed
    so a huge document stops being extracted instead of being fully read."""

    __slots__ = ("limit", "used")

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.used = 0

    def add(self, count: int) -> None:
        self.used += count
        if self.used > self.limit:
            raise ValidationFailure(
                "The source contains more text than the AI service can process",
                code="source_too_long",
                details={"max_characters": self.limit},
            )


class DocumentExtractor:
    def __init__(self, limits: ExtractionLimits | None = None) -> None:
        self.limits = limits or ExtractionLimits.from_settings(get_settings())

    TEXT_TYPES: ClassVar[set[str]] = {
        "text/plain",
        "text/markdown",
        "text/csv",
        "application/json",
    }

    def extract(self, *, filename: str, mime_type: str, content: bytes) -> ExtractedDocument:
        suffix = Path(filename).suffix.lower()
        if mime_type in self.TEXT_TYPES or suffix in {".txt", ".md", ".csv", ".json"}:
            return self._extract_text(content)
        if mime_type == "application/pdf" or suffix == ".pdf":
            return self._extract_pdf(content)
        if (
            mime_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            or suffix == ".docx"
        ):
            return self._extract_docx(content)
        if (
            mime_type == "application/vnd.openxmlformats-officedocument.presentationml.presentation"
            or suffix == ".pptx"
        ):
            return self._extract_pptx(content)
        raise ValidationFailure(
            "Unsupported source format",
            code="unsupported_source_format",
            details={"filename": filename, "mime_type": mime_type},
        )

    @staticmethod
    def _decode(content: bytes) -> str:
        for encoding in ("utf-8-sig", "utf-8", "cp1256", "latin-1"):
            try:
                return content.decode(encoding)
            except UnicodeDecodeError:
                continue
        raise ValidationFailure("Unable to decode text source", code="text_decode_failed")

    def _extract_text(self, content: bytes) -> ExtractedDocument:
        text = self._decode(content).replace("\x00", "").strip()
        _CharacterBudget(self.limits.max_characters).add(len(text))
        if not text:
            raise ValidationFailure("The source contains no readable text", code="empty_source")
        return ExtractedDocument([ExtractedPage(None, text)], {"extractor": "plain_text"})

    def _extract_pdf(self, content: bytes) -> ExtractedDocument:
        try:
            reader = PdfReader(io.BytesIO(content))
        except Exception as exc:
            raise ValidationFailure("Unable to read PDF", code="pdf_read_failed") from exc
        total_pages = len(reader.pages)
        if total_pages > self.limits.max_pages:
            raise ValidationFailure(
                "The PDF has more pages than the AI service can process",
                code="source_too_many_pages",
                details={"page_count": total_pages, "max_pages": self.limits.max_pages},
            )
        budget = _CharacterBudget(self.limits.max_characters)
        pages: list[ExtractedPage] = []
        for index, page in enumerate(reader.pages, start=1):
            text = (page.extract_text() or "").replace("\x00", "").strip()
            if text:
                budget.add(len(text))
                pages.append(ExtractedPage(index, text))
        if not pages:
            raise ValidationFailure(
                "PDF contains no extractable text; OCR is required",
                code="pdf_ocr_required",
            )
        return ExtractedDocument(
            pages,
            {"extractor": "pypdf", "page_count": len(reader.pages)},
        )

    def _check_archive(self, content: bytes) -> None:
        """Reject zip/OOXML bombs before python-docx/pptx parse anything.

        Uses the declared sizes from the central directory; ``zipfile`` never
        reads more than a member's declared size, so they bound what the
        parsers can inflate. Thresholds mirror the Django upload validator.
        """
        try:
            archive = zipfile.ZipFile(io.BytesIO(content))
        except (zipfile.BadZipFile, OSError):
            return  # the format reader reports unreadable archives itself
        limits = self.limits
        with archive:
            infos = archive.infolist()
            unsafe: str | None = None
            if len(infos) > limits.max_archive_entries:
                unsafe = "too many entries"
            else:
                total = sum(item.file_size for item in infos)
                compressed = max(sum(item.compress_size for item in infos), 1)
                if total > limits.max_archive_uncompressed_bytes:
                    unsafe = "uncompressed size too large"
                elif total / compressed > limits.max_archive_compression_ratio:
                    unsafe = "compression ratio too high"
                elif any(
                    item.file_size > limits.max_archive_xml_part_bytes
                    and item.filename.lower().endswith((".xml", ".rels"))
                    for item in infos
                ):
                    unsafe = "XML part too large"
        if unsafe is not None:
            raise ValidationFailure(
                "The document archive is malformed or unsafe",
                code="source_archive_unsafe",
                details={"reason": unsafe},
            )

    def _extract_docx(self, content: bytes) -> ExtractedDocument:
        self._check_archive(content)
        try:
            document = Document(io.BytesIO(content))
        except Exception as exc:
            raise ValidationFailure("Unable to read DOCX", code="docx_read_failed") from exc
        budget = _CharacterBudget(self.limits.max_characters)
        blocks: list[str] = []
        current_heading: str | None = None
        pages: list[ExtractedPage] = []
        for paragraph in document.paragraphs:
            text = paragraph.text.strip()
            if not text:
                continue
            budget.add(len(text))
            if paragraph.style and paragraph.style.name.lower().startswith("heading"):
                if blocks:
                    pages.append(ExtractedPage(None, "\n".join(blocks), current_heading))
                    blocks = []
                current_heading = text
            else:
                blocks.append(text)
        if blocks:
            pages.append(ExtractedPage(None, "\n".join(blocks), current_heading))
        # `python-docx` exposes tables separately from paragraphs.  Append a
        # compact, searchable representation instead of silently discarding
        # source facts that happen to be tabular.
        table_blocks: list[str] = []
        for table in document.tables:
            rendered = self._docx_table_text(table)
            if rendered:
                budget.add(len(rendered))
                table_blocks.append(rendered)
        if table_blocks:
            pages.append(ExtractedPage(None, "\n\n".join(table_blocks), "Tables"))
        if not pages:
            raise ValidationFailure("DOCX contains no readable text", code="empty_source")
        return ExtractedDocument(pages, {"extractor": "python-docx"})

    @staticmethod
    def _docx_table_text(table: object) -> str:
        rows = getattr(table, "rows", [])
        rendered: list[str] = []
        for row in rows:
            values = [cell.text.strip().replace("\n", " ") for cell in row.cells]
            if any(values):
                rendered.append(" | ".join(values))
        return "\n".join(rendered)

    def _extract_pptx(self, content: bytes) -> ExtractedDocument:
        self._check_archive(content)
        try:
            presentation = Presentation(io.BytesIO(content))
        except Exception as exc:
            raise ValidationFailure("Unable to read PPTX", code="pptx_read_failed") from exc
        slide_total = len(presentation.slides)
        if slide_total > self.limits.max_pages:
            raise ValidationFailure(
                "The presentation has more slides than the AI service can process",
                code="source_too_many_pages",
                details={"page_count": slide_total, "max_pages": self.limits.max_pages},
            )
        budget = _CharacterBudget(self.limits.max_characters)
        pages: list[ExtractedPage] = []
        for slide_no, slide in enumerate(presentation.slides, start=1):
            texts: list[str] = []
            title: str | None = None
            for shape in slide.shapes:
                if getattr(shape, "has_table", False):
                    rows = [
                        " | ".join(cell.text.strip().replace("\n", " ") for cell in row.cells)
                        for row in shape.table.rows
                    ]
                    texts.extend(row for row in rows if row.strip(" |"))
                if not hasattr(shape, "text"):
                    continue
                value = str(shape.text).strip()
                if not value:
                    continue
                if title is None and getattr(shape, "is_placeholder", False):
                    title = value
                texts.append(value)
            if texts:
                slide_text = "\n".join(texts)
                budget.add(len(slide_text))
                pages.append(ExtractedPage(slide_no, slide_text, title))
        if not pages:
            raise ValidationFailure("PPTX contains no readable text", code="empty_source")
        return ExtractedDocument(
            pages,
            {"extractor": "python-pptx", "slide_count": len(presentation.slides)},
        )
