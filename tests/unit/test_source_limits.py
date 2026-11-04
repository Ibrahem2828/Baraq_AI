"""Extraction/ingestion caps (page count, characters, chunks, archive bombs).

Every fixture is built in memory. The limits are tiny here so the tests stay
fast; the defaults are asserted separately so a change to them is deliberate.
"""

from __future__ import annotations

import io
import zipfile
from typing import Any

import pytest
from docx import Document
from pptx import Presentation

from app.core.config import Settings
from app.core.errors import ValidationFailure
from app.models.enums import SourceStatus
from app.rag.chunker import ArabicAwareChunker
from app.rag.extractors import DocumentExtractor, ExtractionLimits
from app.schemas.backend import SourceManifest
from app.services.source_ingestion import SourceIngestionService
from app.services.webhook_delivery import public_failure_message
from app.utils.hash import sha256_bytes

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


def _limits(**overrides: int) -> ExtractionLimits:
    values = {
        "max_pages": 800,
        "max_characters": 3_000_000,
        "max_archive_entries": 5_000,
        "max_archive_uncompressed_bytes": 200 * 1024 * 1024,
        "max_archive_compression_ratio": 150,
        "max_archive_xml_part_bytes": 50 * 1024 * 1024,
    }
    values.update(overrides)
    return ExtractionLimits(**values)


def _extractor(**overrides: int) -> DocumentExtractor:
    return DocumentExtractor(_limits(**overrides))


def make_pdf(page_texts: list[str]) -> bytes:
    """A minimal valid PDF with one Helvetica text line per page."""
    objects: list[bytes] = []
    page_ids = [4 + 2 * i for i in range(len(page_texts))]
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(page_texts)} >>".encode())
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for index, text in enumerate(page_texts):
        content_id = page_ids[index] + 1
        objects.append(
            (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>"
            ).encode()
        )
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
        objects.append(
            b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream"
        )
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets: list[int] = []
    for number, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n".encode())
    out.write(b"0000000000 65535 f \n")
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return out.getvalue()


def make_docx(paragraphs: list[str]) -> bytes:
    document = Document()
    for paragraph in paragraphs:
        document.add_paragraph(paragraph)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def make_pptx(slide_texts: list[str]) -> bytes:
    presentation = Presentation()
    for text in slide_texts:
        slide = presentation.slides.add_slide(presentation.slide_layouts[5])
        slide.shapes.title.text = text
    buffer = io.BytesIO()
    presentation.save(buffer)
    return buffer.getvalue()


def zip_with(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def code_of(extractor: DocumentExtractor, *, filename: str, mime: str, content: bytes) -> str:
    with pytest.raises(ValidationFailure) as caught:
        extractor.extract(filename=filename, mime_type=mime, content=content)
    return caught.value.code


# ---------------------------------------------------------------- defaults


def test_default_limits_accept_a_large_textbook_and_match_the_backend_archive_limits() -> None:
    settings = Settings()
    assert settings.max_source_pages == 800
    assert settings.max_source_characters == 3_000_000
    assert settings.max_source_chunks == 4_000
    # Identical to apps/sources/validators.py in the Django backend.
    assert settings.max_archive_entries == 5_000
    assert settings.max_archive_uncompressed_bytes == 200 * 1024 * 1024
    assert settings.max_archive_compression_ratio == 150
    # A chunk-count cap that a full-size 3M character source can never reach on
    # its own: it is a backstop, not the normal limiter.
    chunks_for_max_text = settings.max_source_characters / (
        settings.rag_chunk_size_chars - settings.rag_chunk_overlap_chars
    )
    assert chunks_for_max_text < settings.max_source_chunks


# --------------------------------------------------------------------- PDF


def test_pdf_within_the_page_limit_extracts_exactly_as_before() -> None:
    extractor = _extractor(max_pages=3)
    document = extractor.extract(
        filename="a.pdf", mime_type="application/pdf", content=make_pdf(["one", "two", "three"])
    )
    assert [page.page_number for page in document.pages] == [1, 2, 3]
    assert document.pages[1].text == "two"
    assert document.metadata["page_count"] == 3


def test_pdf_over_the_page_limit_is_rejected_before_any_text_is_extracted() -> None:
    extractor = _extractor(max_pages=3)
    content = make_pdf([f"page {i}" for i in range(4)])
    assert code_of(extractor, filename="a.pdf", mime="application/pdf", content=content) == (
        "source_too_many_pages"
    )


def test_pdf_over_the_character_limit_is_rejected() -> None:
    extractor = _extractor(max_characters=50)
    content = make_pdf(["x" * 30, "y" * 30])
    assert code_of(extractor, filename="a.pdf", mime="application/pdf", content=content) == (
        "source_too_long"
    )


def test_pdf_just_under_the_character_limit_is_accepted() -> None:
    extractor = _extractor(max_characters=60)
    document = extractor.extract(
        filename="a.pdf",
        mime_type="application/pdf",
        content=make_pdf(["x" * 30, "y" * 30]),
    )
    assert len(document.pages) == 2


# -------------------------------------------------------------------- text


def test_text_over_the_character_limit_is_rejected_and_at_the_limit_accepted() -> None:
    extractor = _extractor(max_characters=100)
    assert extractor.extract(
        filename="a.txt", mime_type="text/plain", content=("a" * 100).encode()
    ).pages
    assert code_of(
        extractor, filename="a.txt", mime="text/plain", content=("a" * 101).encode()
    ) == ("source_too_long")


def test_arabic_text_is_counted_in_characters_not_bytes() -> None:
    # 100 Arabic letters are 200 UTF-8 bytes; the cap is on characters.
    extractor = _extractor(max_characters=100)
    document = extractor.extract(
        filename="a.txt", mime_type="text/plain", content=("ب" * 100).encode()
    )
    assert len(document.full_text) == 100


# ------------------------------------------------------------- OOXML / zip


def test_normal_docx_and_pptx_pass_the_archive_checks_with_default_limits() -> None:
    extractor = DocumentExtractor(_limits())
    docx = extractor.extract(
        filename="a.docx", mime_type=DOCX, content=make_docx(["مرحبا بالعالم", "second paragraph"])
    )
    assert "second paragraph" in docx.full_text
    pptx = extractor.extract(filename="a.pptx", mime_type=PPTX, content=make_pptx(["Slide one"]))
    assert "Slide one" in pptx.full_text


def test_a_compression_bomb_is_rejected_before_it_is_parsed() -> None:
    bomb = zip_with(
        {
            "[Content_Types].xml": b"<Types/>",
            "word/document.xml": b"<w:document>" + b"A" * (20 * 1024 * 1024) + b"</w:document>",
        }
    )
    assert len(bomb) < 100 * 1024  # ~20MB of 'A' deflates to a few KB
    assert code_of(DocumentExtractor(_limits()), filename="b.docx", mime=DOCX, content=bomb) == (
        "source_archive_unsafe"
    )


def test_a_pptx_compression_bomb_is_rejected_too() -> None:
    bomb = zip_with({"ppt/slides/slide1.xml": b"0" * (5 * 1024 * 1024)})
    assert code_of(DocumentExtractor(_limits()), filename="b.pptx", mime=PPTX, content=bomb) == (
        "source_archive_unsafe"
    )


def test_too_many_archive_entries_are_rejected() -> None:
    content = make_docx(["hello"])
    entries = len(zipfile.ZipFile(io.BytesIO(content)).infolist())
    assert code_of(
        _extractor(max_archive_entries=entries - 1), filename="a.docx", mime=DOCX, content=content
    ) == ("source_archive_unsafe")
    assert _extractor(max_archive_entries=entries).extract(
        filename="a.docx", mime_type=DOCX, content=content
    ).pages


def test_uncompressed_total_and_single_xml_part_caps() -> None:
    content = make_docx(["hello"])
    assert code_of(
        _extractor(max_archive_uncompressed_bytes=1024),
        filename="a.docx",
        mime=DOCX,
        content=content,
    ) == ("source_archive_unsafe")
    # The default template's document.xml is a few KB; a 1KB per-part cap trips.
    assert code_of(
        _extractor(max_archive_xml_part_bytes=1024),
        filename="a.docx",
        mime=DOCX,
        content=content,
    ) == ("source_archive_unsafe")


def test_the_compression_ratio_check_is_the_same_formula_as_the_backend() -> None:
    content = zip_with({"word/document.xml": b"B" * 100_000})
    zf = zipfile.ZipFile(io.BytesIO(content))
    ratio = sum(i.file_size for i in zf.infolist()) / sum(i.compress_size for i in zf.infolist())
    assert code_of(
        _extractor(max_archive_compression_ratio=int(ratio) - 1),
        filename="a.docx",
        mime=DOCX,
        content=content,
    ) == ("source_archive_unsafe")


def test_a_corrupt_archive_still_reports_the_format_specific_read_error() -> None:
    assert code_of(
        DocumentExtractor(_limits()), filename="a.docx", mime=DOCX, content=b"not a zip"
    ) == ("docx_read_failed")
    assert code_of(
        DocumentExtractor(_limits()), filename="a.pptx", mime=PPTX, content=b"not a zip"
    ) == ("pptx_read_failed")


def test_docx_over_the_character_limit_is_rejected() -> None:
    assert code_of(
        _extractor(max_characters=20),
        filename="a.docx",
        mime=DOCX,
        content=make_docx(["x" * 15, "y" * 15]),
    ) == ("source_too_long")


def test_pptx_over_the_slide_limit_is_rejected() -> None:
    content = make_pptx(["a", "b", "c"])
    assert code_of(_extractor(max_pages=2), filename="a.pptx", mime=PPTX, content=content) == (
        "source_too_many_pages"
    )
    assert _extractor(max_pages=3).extract(filename="a.pptx", mime_type=PPTX, content=content).pages


def test_every_new_error_code_has_a_public_message() -> None:
    for code in (
        "source_too_many_pages",
        "source_too_long",
        "source_too_many_chunks",
        "source_archive_unsafe",
    ):
        assert public_failure_message(code) != public_failure_message("some_unknown_code")


# --------------------------------------------------- ingestion: chunk cap


class _Document:
    def __init__(self) -> None:
        self.status = SourceStatus.EXTRACTING
        self.extraction_error: str | None = None
        self.page_count: int | None = None
        self.id = "doc-1"


class _Session:
    def __init__(self) -> None:
        self.commits = 0

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1


class _Embeddings:
    def __init__(self) -> None:
        self.calls = 0

    async def embed_documents(self, texts: list[str], **_: Any) -> list[list[float]]:
        self.calls += 1
        return [[0.0] for _ in texts]


class _Repository:
    def __init__(self, document: _Document) -> None:
        self.document = document
        self.replaced = False

    async def get_document_version(self, **_: Any) -> _Document:
        return self.document

    async def replace_chunks(self, **_: Any) -> None:
        self.replaced = True


def _ingestion(content: bytes, *, max_chunks: int) -> tuple[SourceIngestionService, _Embeddings]:
    manifest = SourceManifest(
        source_id="s1",
        owner_user_id="u",
        project_id="p",
        title="notes.txt",
        mime_type="text/plain",
        size_bytes=len(content),
        content_sha256=sha256_bytes(content),
    )

    class _Backend:
        async def get_source_manifest(self, **_: Any) -> SourceManifest:
            return manifest

        async def download_source(self, **_: Any) -> bytes:
            return content

    embeddings = _Embeddings()
    service = SourceIngestionService.__new__(SourceIngestionService)
    service.settings = Settings(max_source_chunks=max_chunks)
    service.session = _Session()  # type: ignore[assignment]
    service.backend = _Backend()  # type: ignore[assignment]
    service.embeddings = embeddings  # type: ignore[assignment]
    service.repository = _Repository(_Document())  # type: ignore[assignment]
    service.extractor = DocumentExtractor(_limits())
    service.chunker = ArabicAwareChunker(chunk_size=200, overlap=20)
    return service, embeddings


@pytest.mark.asyncio
async def test_too_many_chunks_is_refused_before_any_embedding_call() -> None:
    text = ("Newton's laws describe motion. " * 40 + "\n\n") * 10
    service, embeddings = _ingestion(text.encode(), max_chunks=1)
    extracted = service.extractor.extract(
        filename="n.txt", mime_type="text/plain", content=text.encode()
    )
    assert len(service.chunker.chunk(extracted)) > 1

    with pytest.raises(ValidationFailure) as caught:
        await service.ensure_ingested(source_id="s1", user_id="u", project_id="p")

    assert caught.value.code == "source_too_many_chunks"
    assert embeddings.calls == 0, "embedding spend happened before the chunk cap"
    document = service.repository.document  # type: ignore[attr-defined]
    assert document.status == SourceStatus.FAILED
    assert document.extraction_error is not None
    assert document.extraction_error.startswith("ValidationFailure")


@pytest.mark.asyncio
async def test_a_source_within_the_chunk_cap_is_embedded_normally() -> None:
    service, embeddings = _ingestion(b"Newton laws describe motion.", max_chunks=3)
    await service.ensure_ingested(source_id="s1", user_id="u", project_id="p")
    assert embeddings.calls == 1
    assert service.repository.replaced is True  # type: ignore[attr-defined]
    assert service.repository.document.status == SourceStatus.READY  # type: ignore[attr-defined]
