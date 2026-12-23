# ruff: noqa: RUF001
"""Numbers a summary states that its source never did.

The lexical gate in ClaimEvidenceValidator passes a claim sharing 8% of its
words with the source, whatever figures it carries. For study material a
wrong number is the error a learner actually memorises.
"""

from __future__ import annotations

import pytest

from app.rag.grounding import numbers_in, unsupported_numbers

EVIDENCE = [
    "يملأ السائل الدماغي الشوكي الفراغ بين السحايا، وحجمه نحو ١٥٠ مليلتراً.",
    "يتجدد السائل 4 مرات يومياً، ويشكّل الدماغ 2% من وزن الجسم.",
]


def test_arabic_indic_and_ascii_digits_are_the_same_number() -> None:
    assert numbers_in("٦٠ بالمئة") == numbers_in("60 بالمئة") == {"60"}


def test_separators_do_not_split_one_quantity_into_two() -> None:
    assert numbers_in("1,500") == {"1500"}
    assert numbers_in("1.50") == numbers_in("1.5") == {"1.5"}


def test_a_fraction_keeps_its_slash() -> None:
    assert numbers_in("ثلاثة أرباع 3/4") == {"3/4"}


def test_a_figure_taken_from_the_source_is_supported() -> None:
    claim = "حجم السائل الدماغي الشوكي نحو 150 مليلتراً ويتجدد ٤ مرات يومياً."
    assert unsupported_numbers(claim=claim, evidence_texts=EVIDENCE) == set()


def test_an_invented_figure_is_reported() -> None:
    claim = "حجم السائل الدماغي الشوكي نحو 500 مليلتر."
    assert unsupported_numbers(claim=claim, evidence_texts=EVIDENCE) == {"500"}


def test_a_claim_with_no_numbers_reports_nothing() -> None:
    assert unsupported_numbers(claim="يحمي السائل الدماغ.", evidence_texts=EVIDENCE) == set()


def test_no_evidence_means_every_number_is_unsupported() -> None:
    assert unsupported_numbers(claim="نحو 150 مليلتراً.", evidence_texts=[]) == {"150"}


@pytest.mark.parametrize("text", ["", "لا أرقام هنا", "S1 و S2"])
def test_labels_and_empty_text(text: str) -> None:
    # [S#] markers do carry digits: they are stripped from learner-facing
    # text elsewhere, so this only documents that they are seen as numbers.
    assert isinstance(numbers_in(text), set)
