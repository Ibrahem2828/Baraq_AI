# ruff: noqa: RUF003
"""Turn an extracted document into structured Markdown before it is chunked.

Why
---
Measured on 2026-12-21 against a real 18-page Arabic PDF (and its own DOCX
original as ground truth):

* 0 of 27 chunks carried a ``section_title``, so the ``section=`` field the
  prompts tell the model to rely on is empty for every PDF source;
* the running header was repeated on 18 of 18 pages -- 873 characters, 2.7%
  of the extracted text -- and was chunked, embedded, retrieved and paid for
  like content;
* 242 lines were collapsed table rows: the cells survive, the row and column
  structure does not;
* DOCX tables are appended in one block at the end of the document by
  ``DocumentExtractor``, so a table loses the section it belonged to.

Why the text still comes from pypdf
-----------------------------------
The same measurement compared extractors on Arabic vocabulary preserved from
the DOCX original (distinct words of 3+ Arabic letters, harakat stripped):

    pypdf (today)   97.4%     0.51 s
    pymupdf         89.2%     0.04 s
    pymupdf4llm     89.4%    13.07 s
    pdfplumber       0.3%     1.38 s

pymupdf and pymupdf4llm lose exactly the lam-alef words -- الاصطناعي، خلاصة،
صلاحيات، آليا -- because the ligature comes back transposed, and the
transposition cannot be undone safely (a genuine "ال" is indistinguishable
from a broken "لا"). pdfplumber returns Arabic in visual order ("ةحفص" for
"صفحة"). So structure is layered on top of pypdf's text here rather than
bought by swapping the reader.

This module is pure: text in, Markdown out. It calls nothing and stores
nothing.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from app.rag.extractors import ExtractedDocument, ExtractedPage
from app.rag.outline import units_named_in

#: A line repeated on at least this share of a document's pages is furniture
#: (running header, footer, page number), not content.
RUNNING_LINE_PAGE_SHARE = 0.6
#: Below this many pages, "repeated on most pages" means nothing.
MIN_PAGES_FOR_RUNNING_LINES = 4
#: Longer lines are prose that happens to recur, not a running header.
MAX_RUNNING_LINE_CHARS = 120
#: Only this many lines at the top and bottom of a page can be furniture.
RUNNING_LINE_EDGE_LINES = 2

#: Two or more spaces between non-space runs: how a PDF reader renders the
#: gap between table cells on one visual row.
_CELL_GAP = re.compile(r"\s{3,}")
_DIGITS = "0-9\u0660-\u0669"
_ARABIC_LETTER = "\u0621-\u064a"
#: A bullet opens a list item, never a table row, whatever its spacing.
_BULLET = re.compile(r"^\s*[•\-*\u2022\u25cf]\s")
#: "1." / "1-" / "١-" / "2.3" at the head of a line, followed by a title that
#: starts with a letter. The letter requirement is what keeps a line such as
#: "24 وtargetSdk 36" or "4-7-14-30-60 يوماً" from reading as a heading.
_NUMBERED_HEADING = re.compile(
    rf"^(?P<num>[{_DIGITS}]{{1,2}}(?:[.\-][{_DIGITS}]{{1,2}}){{0,2}})\s?[.\-)]?\s+"
    rf"(?P<title>[{_ARABIC_LETTER}A-Za-z]\S*(?:\s+\S+){{0,11}})$"
)
#: Arabic section words that open a heading.
_SECTION_WORDS = ("الوحدة", "الفصل", "الدرس", "الباب", "المبحث", "القسم", "الموضوع")
_SECTION_HEADING = re.compile(r"^\s*(?:" + "|".join(_SECTION_WORDS) + r")\b.{0,80}$")


@dataclass(slots=True)
class MarkdownDocument:
    """The Markdown rendering of one source version, plus what it cost."""

    text: str
    #: Headings found, in reading order, as (level, title).
    headings: list[tuple[int, str]] = field(default_factory=list)
    #: Lines dropped as running headers/footers, and how many times each.
    dropped_running_lines: dict[str, int] = field(default_factory=dict)
    #: GFM tables emitted.
    table_count: int = 0
    #: Characters in, characters out.
    source_chars: int = 0

    @property
    def dropped_chars(self) -> int:
        return sum(len(line) * count for line, count in self.dropped_running_lines.items())


def _edge_lines(page: ExtractedPage) -> set[str]:
    """The candidates for furniture: the first and last couple of lines.

    Position is half the signal. Without it, a short line a textbook
    legitimately repeats in the body -- "تمرين", "مثال" -- looks exactly like
    a running header and would be deleted from the material.
    """
    lines = [line.strip() for line in page.text.splitlines() if line.strip()]
    edges = lines[:RUNNING_LINE_EDGE_LINES] + lines[-RUNNING_LINE_EDGE_LINES:]
    # A running header is a label, not a sentence: it is short and it does
    # not end in sentence punctuation. Without this, a page's last sentence
    # -- which often carries a figure or page number that digit-wildcarding
    # then erases -- looks the same on every page and gets deleted.
    return {
        line
        for line in edges
        if len(line) <= MAX_RUNNING_LINE_CHARS
        and not line.endswith((".", "،", "؟", "!", "؛"))
        and len(line.split()) <= 15
    }


def find_running_lines(pages: list[ExtractedPage]) -> dict[str, int]:
    """Lines that appear at the edge of most pages: the running header,
    footer and page number. Digits are wildcarded so "صفحة 3" and "صفحة 4"
    count as one line."""
    if len(pages) < MIN_PAGES_FOR_RUNNING_LINES:
        return {}
    seen: Counter[str] = Counter()
    for page in pages:
        for line in {_wildcard_digits(line) for line in _edge_lines(page)}:
            seen[line] += 1
    threshold = max(2, int(len(pages) * RUNNING_LINE_PAGE_SHARE))
    return {line: count for line, count in seen.items() if count >= threshold}


def _wildcard_digits(line: str) -> str:
    return re.sub(rf"[{_DIGITS}]+", "#", line)


def is_heading(line: str) -> tuple[int, str] | None:
    """``(level, title)`` when this line reads as a heading, else None."""
    stripped = line.strip()
    if not stripped or len(stripped) > 100:
        return None
    if stripped.endswith((".", "،", ":")) and len(stripped.split()) > 12:
        return None
    if units_named_in(stripped):
        return 2, stripped
    if _SECTION_HEADING.match(stripped):
        return 3, stripped
    # A heading never ends on a bare number. "24 وtargetSdk 36" and
    # "4-7-14-30-60 يوماً" both passed the rule below until this was added.
    if re.search(rf"[{_DIGITS}]\s*$", stripped):
        return None
    numbered = _NUMBERED_HEADING.match(stripped)
    if numbered and len(numbered.group("title").split()) <= 12:
        depth = numbered.group("num").count(".") + numbered.group("num").count("-")
        return min(2 + depth, 5), stripped
    return None


def split_cells(line: str) -> list[str]:
    """The cells of one collapsed table row, or a single-item list.

    A bullet line is never a row: a wide gap after "•" is list indentation,
    and treating it as a table was the first thing this got wrong on real
    Arabic material.
    """
    if _BULLET.match(line):
        return [line.strip()]
    return [cell.strip() for cell in _CELL_GAP.split(line.strip()) if cell.strip()]


def _render_table(rows: list[list[str]]) -> str:
    """A GFM pipe table. The first row is treated as the header."""
    width = max(len(row) for row in rows)
    padded = [row + [""] * (width - len(row)) for row in rows]
    head = "| " + " | ".join(padded[0]) + " |"
    rule = "|" + "|".join([" --- "] * width) + "|"
    body = ["| " + " | ".join(row) + " |" for row in padded[1:]]
    return "\n".join([head, rule, *body])


def _flush_table(buffer: list[list[str]], out: list[str]) -> int:
    """Emit a buffered table if it really is one. Returns tables emitted.

    "Really one" means at least two consecutive rows that agree on their
    column count. Prose that happens to carry one wide gap does not, and is
    written back out as the lines it was -- a wrong table is worse than no
    table, because it tells the model a relationship that is not there.
    """
    if len(buffer) >= 2:
        widths = Counter(len(row) for row in buffer)
        width, repeats = widths.most_common(1)[0]
        if width >= 2 and repeats >= 2:
            rows = [row for row in buffer if len(row) == width]
            out.append(_render_table(rows))
            for row in buffer:
                if len(row) != width:
                    out.append(" ".join(row))
            buffer.clear()
            return 1
    for row in buffer:
        out.append(" ".join(row))
    buffer.clear()
    return 0


def to_markdown(
    document: ExtractedDocument,
    *,
    drop_running_lines: bool = True,
    detect_tables: bool = False,
) -> MarkdownDocument:
    """Structured Markdown for one extracted document.

    * Running headers and footers are dropped (they are reported, never
      silently lost).
    * Headings become ``##``/``###`` so the chunker and the ``[S#]`` header
      can name the section a passage came from.
    * Every page boundary leaves an HTML comment anchor, so a citation keeps
      its page number without showing the student a marker.

    ``detect_tables`` is off by default, and should stay off for PDFs. A PDF
    reader hands over one flat line per visual row, and an Arabic table whose
    cells wrap onto a second line cannot be told apart from prose with a wide
    gap: on the 18-page document this was measured against, guessing produced
    49 "tables", most of them bullet lists. A table that is not there tells
    the model a relationship that does not exist, which is worse than a table
    read as prose. DOCX and PPTX tables come from python-docx/python-pptx
    with their real cell structure and do not need guessing.
    """
    running = find_running_lines(document.pages) if drop_running_lines else {}
    dropped: Counter[str] = Counter()
    out: list[str] = []
    headings: list[tuple[int, str]] = []
    tables = 0
    source_chars = 0
    explicit_section: str | None = None

    for page in document.pages:
        source_chars += len(page.text)
        if page.page_number:
            out.append(f"<!-- page:{page.page_number} -->")
        # A DOCX/PPTX heading the extractor already knew about outranks any
        # guess made from the text.
        if page.section_title and page.section_title != explicit_section:
            explicit_section = page.section_title
            out.append(f"## {page.section_title.strip()}")
            headings.append((2, page.section_title.strip()))
        table: list[list[str]] = []
        edges = _edge_lines(page)
        for raw in page.text.splitlines():
            line = raw.rstrip()
            if not line.strip():
                tables += _flush_table(table, out)
                out.append("")
                continue
            if line.strip() in edges and _wildcard_digits(line.strip()) in running:
                dropped[line.strip()] += 1
                continue
            cells = split_cells(line) if detect_tables else [line.strip()]
            if len(cells) >= 2:
                table.append(cells)
                continue
            tables += _flush_table(table, out)
            heading = is_heading(line)
            if heading is not None:
                level, title = heading
                out.append(f"{'#' * level} {title}")
                headings.append((level, title))
            else:
                out.append(line.strip())
        tables += _flush_table(table, out)
        out.append("")

    text = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip() + "\n"
    return MarkdownDocument(
        text=text,
        headings=headings,
        dropped_running_lines=dict(dropped),
        table_count=tables,
        source_chars=source_chars,
    )
