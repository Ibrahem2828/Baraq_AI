"""Image-only PDFs are read with Tesseract instead of failing as unreadable.

A deck exported as slide pictures, a scanned handout, or a print-to-PDF with
pictures has no text layer: pypdf finds nothing even though every page reads
normally. Production 2026-12-25: a 16-slide PowerPoint export failed every
summary request with ``pdf_ocr_required`` while each slide showed plain text.
"""

from __future__ import annotations

import io
import subprocess

import pytest
from PIL import Image, ImageDraw

from app.core.errors import ValidationFailure
from app.rag import extractors
from app.rag.extractors import DocumentExtractor


def _image_only_pdf(pages: int = 1) -> bytes:
    images = []
    for _ in range(pages):
        image = Image.new("RGB", (480, 240), "white")
        ImageDraw.Draw(image).text((24, 90), "Database Concepts", fill="black")
        images.append(image)
    buffer = io.BytesIO()
    images[0].save(
        buffer,
        format="PDF",
        save_all=pages > 1,
        append_images=images[1:],
    )
    return buffer.getvalue()


def _completed(
    returncode: int, stdout: bytes = b"", stderr: bytes = b""
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(
        args=["tesseract"], returncode=returncode, stdout=stdout, stderr=stderr
    )


def test_the_fixture_really_has_no_text_layer() -> None:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(_image_only_pdf()))
    assert reader.pages[0].extract_text().strip() == ""
    assert list(reader.pages[0].images)


def test_image_only_pdf_is_read_with_tesseract(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extractors.shutil, "which", lambda name: "/usr/bin/tesseract")
    monkeypatch.setattr(
        extractors.subprocess,
        "run",
        lambda *args, **kwargs: _completed(0, b"Database Concepts\nReview"),
    )

    document = DocumentExtractor().extract(
        filename="slides.pdf", mime_type="application/pdf", content=_image_only_pdf()
    )

    assert document.metadata["extractor"] == "tesseract"
    assert document.metadata["page_count"] == 1
    assert "Database Concepts" in document.full_text
    assert document.pages[0].page_number == 1


def test_without_tesseract_the_original_ocr_required_error_is_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(extractors.shutil, "which", lambda name: None)

    with pytest.raises(ValidationFailure) as caught:
        DocumentExtractor().extract(
            filename="slides.pdf", mime_type="application/pdf", content=_image_only_pdf()
        )

    assert caught.value.code == "pdf_ocr_required"


def test_tesseract_failure_still_reports_ocr_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extractors.shutil, "which", lambda name: "/usr/bin/tesseract")
    monkeypatch.setattr(
        extractors.subprocess,
        "run",
        lambda *args, **kwargs: _completed(1, b"", b"Error opening data file ara.traineddata"),
    )

    with pytest.raises(ValidationFailure) as caught:
        DocumentExtractor().extract(
            filename="slides.pdf", mime_type="application/pdf", content=_image_only_pdf()
        )

    assert caught.value.code == "pdf_ocr_required"


def test_missing_arabic_pack_falls_back_to_english(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(command)
        languages = command[command.index("-l") + 1]
        if languages == "ara+eng":
            return _completed(1, b"", b"Failed loading language 'ara'")
        return _completed(0, b"Recognised English text")

    monkeypatch.setattr(extractors.shutil, "which", lambda name: "/usr/bin/tesseract")
    monkeypatch.setattr(extractors.subprocess, "run", fake_run)

    document = DocumentExtractor().extract(
        filename="slides.pdf", mime_type="application/pdf", content=_image_only_pdf()
    )

    assert [call[call.index("-l") + 1] for call in calls] == ["ara+eng", "eng"]
    assert "Recognised English text" in document.full_text


def test_an_oversized_scan_is_refused_instead_of_pinning_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(extractors.shutil, "which", lambda name: "/usr/bin/tesseract")
    monkeypatch.setattr(extractors, "OCR_MAX_PAGES", 2)

    with pytest.raises(ValidationFailure) as caught:
        DocumentExtractor().extract(
            filename="scan.pdf",
            mime_type="application/pdf",
            content=_image_only_pdf(pages=3),
        )

    assert caught.value.code == "source_too_many_pages"
