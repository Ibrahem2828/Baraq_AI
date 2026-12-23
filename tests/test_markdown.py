# ruff: noqa: RUF001
"""Structuring an extracted document before it is chunked.

Each test states the real behaviour it guards, measured on an 18-page Arabic
PDF on 2026-12-21 (`app/rag/markdown.py` records the figures).
"""

from __future__ import annotations

import pytest

from app.rag.extractors import ExtractedDocument, ExtractedPage
from app.rag.markdown import (
    find_running_lines,
    is_heading,
    split_cells,
    to_markdown,
)

RUNNING = "برّاق — الوثيقة الشاملة لميزات المنصة | صفحة "


def _pages(count: int, body: str) -> list[ExtractedPage]:
    """Pages that share a running header but not their content -- a page
    whose body is identical to every other page's is not a document."""
    return [
        ExtractedPage(
            page_number=n,
            text="\n".join(
                [f"{RUNNING}{n}"]
                + [f"{body} سطر {word} في الصفحة {n}." for word in ("أول", "ثان", "ثالث")]
            ),
        )
        for n in range(1, count + 1)
    ]


def _doc(pages: list[ExtractedPage]) -> ExtractedDocument:
    return ExtractedDocument(pages=pages, metadata={"extractor": "test"})


def test_the_running_header_is_found_on_every_page() -> None:
    running = find_running_lines(_pages(8, "نص الدرس."))
    assert running
    assert next(iter(running.values())) == 8


def test_a_line_repeated_on_too_few_pages_is_content() -> None:
    assert find_running_lines(_pages(3, "نص")) == {}


def test_the_running_header_is_dropped_and_reported_not_silently_lost() -> None:
    markdown = to_markdown(_doc(_pages(10, "الدماغ مركز التفكير.")))
    assert "الوثيقة الشاملة" not in markdown.text
    assert sum(markdown.dropped_running_lines.values()) == 10
    assert markdown.dropped_chars > 0


def test_running_lines_are_kept_when_the_caller_asks() -> None:
    markdown = to_markdown(_doc(_pages(10, "الدماغ.")), drop_running_lines=False)
    assert "الوثيقة الشاملة" in markdown.text
    assert markdown.dropped_running_lines == {}


def test_each_page_leaves_an_anchor_so_a_citation_keeps_its_page() -> None:
    markdown = to_markdown(_doc(_pages(4, "نص")))
    assert "<!-- page:1 -->" in markdown.text
    assert "<!-- page:4 -->" in markdown.text


@pytest.mark.parametrize(
    "line",
    [
        "الوحدة الثانية: الجهاز العصبي",
        "الفصل الثالث",
        "1 . الملخّص التنفيذي",
        "7.1 ست ميزات تفاعل الطالب",
    ],
)
def test_real_headings_are_recognised(line: str) -> None:
    assert is_heading(line) is not None


@pytest.mark.parametrize(
    "line",
    [
        # Both of these were promoted to headings by the first version of the
        # numbered-heading rule, on the real document.
        "24 وtargetSdk 36",
        "4-7-14-30-60 )يوماا",
        "",
        "يتكوّن الجهاز العصبي المركزي من الدماغ والنخاع الشوكي، ويحيط بهما ثلاث"
        " أغشية تُسمّى السحايا وتحميه من الصدمات.",
    ],
)
def test_lines_that_only_look_like_headings_are_not(line: str) -> None:
    assert is_heading(line) is None


def test_a_heading_becomes_a_markdown_heading() -> None:
    markdown = to_markdown(
        _doc([ExtractedPage(1, "الوحدة الثانية: الجهاز العصبي\nيتكوّن الجهاز من الدماغ.")])
    )
    assert "## الوحدة الثانية: الجهاز العصبي" in markdown.text
    assert markdown.headings[0][0] == 2


def test_a_docx_section_title_outranks_any_guess() -> None:
    markdown = to_markdown(
        _doc([ExtractedPage(None, "نص الفقرة.", section_title="انتقال السيالة العصبية")])
    )
    assert "## انتقال السيالة العصبية" in markdown.text


def test_the_same_section_title_is_not_repeated_page_after_page() -> None:
    pages = [ExtractedPage(None, f"فقرة {n}.", section_title="الدرس الأول") for n in range(3)]
    assert to_markdown(_doc(pages)).text.count("## الدرس الأول") == 1


def test_a_bullet_is_never_a_table_row() -> None:
    assert split_cells("•  نشر احترافي:   صور حاويات تُبنى خارج الخادم") == [
        "•  نشر احترافي:   صور حاويات تُبنى خارج الخادم"
    ]


def test_pdf_tables_are_not_guessed_by_default() -> None:
    page = ExtractedPage(1, "المكوّن   الحالة   ملاحظة\nالخادم   جاهز   نسخة 25")
    assert "| --- |" not in to_markdown(_doc([page])).text


def test_consistent_rows_become_a_table_when_detection_is_asked_for() -> None:
    page = ExtractedPage(1, "المكوّن   الحالة   ملاحظة\nالخادم   جاهز   نسخة 25")
    markdown = to_markdown(_doc([page]), detect_tables=True)
    assert markdown.table_count == 1
    assert "| المكوّن | الحالة | ملاحظة |" in markdown.text


def test_two_rows_that_disagree_on_their_columns_are_left_as_prose() -> None:
    page = ExtractedPage(1, "أولاً   مقدمة\nهذا سطر   فيه   ثلاث خانات\nوهذا   اثنتان")
    markdown = to_markdown(_doc([page]), detect_tables=True)
    assert markdown.table_count == 1  # the two 2-cell rows agree
    assert "فيه" in markdown.text  # the odd row is not dropped


def test_arabic_text_passes_through_unchanged() -> None:
    body = "الصلاحيات والاختبارات وخلاصة المحتوى آلياً"
    markdown = to_markdown(_doc([ExtractedPage(1, body)]))
    assert body in markdown.text
