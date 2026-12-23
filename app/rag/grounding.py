"""Deterministic claim/evidence checks used before an output is persisted."""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.core.errors import ValidationFailure

# ``\w`` is Unicode-aware in Python and already includes Arabic letters and
# digits.  Adding the whole Arabic Unicode block also included punctuation
# such as ``،`` and ``؟``, making otherwise identical words compare as
# different tokens whenever Arabic punctuation followed one of them.
_TOKEN = re.compile(r"\w+", re.UNICODE)
_STOP_WORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "this",
        "that",
        "من",
        "في",
        "على",
        "الى",
        "عن",
        "أن",
        "هذا",
        "هذه",
        "هو",
        "هي",
    }
)


def _terms(text: str) -> set[str]:
    return {
        term.casefold()
        for term in _TOKEN.findall(text)
        if len(term) > 2 and term.casefold() not in _STOP_WORDS
    }


@dataclass(frozen=True, slots=True)
class ClaimEvidenceResult:
    reference_count: int
    supported_references: int
    lexical_support: float

    @property
    def score(self) -> float:
        if self.reference_count == 0:
            return 0.0
        return round((self.supported_references / self.reference_count) * self.lexical_support, 6)


class ClaimEvidenceValidator:
    """Cheap deterministic gate; semantic judging can be layered on for evals.

    It first proves that each cited evidence identifier exists, then requires
    meaningful lexical support from the cited text. It avoids a paid LLM judge
    on every normal production request.
    """

    @staticmethod
    def validate(
        *, claim: str, source_references: list[int], evidence_texts: list[str]
    ) -> ClaimEvidenceResult:
        if not source_references:
            raise ValidationFailure(
                "A source-grounded claim has no evidence", code="missing_evidence"
            )
        if any(reference < 1 or reference > len(evidence_texts) for reference in source_references):
            raise ValidationFailure(
                "A claim references an unavailable evidence record",
                code="invalid_source_reference",
            )
        claim_terms = _terms(claim)
        if not claim_terms:
            raise ValidationFailure("Claim has no verifiable content", code="unverifiable_claim")
        supported = 0
        covered: set[str] = set()
        for reference in source_references:
            evidence_terms = _terms(evidence_texts[reference - 1])
            overlap = claim_terms & evidence_terms
            if overlap:
                supported += 1
                covered.update(overlap)
        lexical_support = len(covered) / len(claim_terms)
        result = ClaimEvidenceResult(
            reference_count=len(source_references),
            supported_references=supported,
            lexical_support=lexical_support,
        )
        if result.supported_references == 0 or result.lexical_support < 0.08:
            raise ValidationFailure(
                "Claim is not supported by its cited evidence",
                code="unsupported_claim",
            )
        return result


def validate_topic_references(*, known_topics: set[str], cited_topics: list[str]) -> None:
    """Reject a reference to a topic absent from the caller's own
    authoritative topic set -- a closed-set grounding check for pipelines
    (Rasheed) whose claims aren't RAG excerpts ClaimEvidenceValidator can
    lexically match against. A caller with no topic data at all (nothing to
    ground against) passes `known_topics=set()`, which is a no-op here.
    """
    if not known_topics:
        return
    for topic in cited_topics:
        if topic.strip().casefold() not in known_topics:
            raise ValidationFailure(
                "A recommendation references a topic absent from the "
                "learner's authoritative topic data",
                code="unsupported_topic_reference",
            )


def transcript_preservation_score(*, raw_transcript: str, cleaned_transcript: str) -> float:
    """Return token retention, rejecting cleanup that materially rewrites audio."""
    raw = _terms(raw_transcript)
    cleaned = _terms(cleaned_transcript)
    if not raw or not cleaned:
        raise ValidationFailure(
            "Transcript cleanup is empty or unverifiable",
            code="transcript_preservation_failed",
        )
    score = len(raw & cleaned) / len(raw)
    if score < 0.55:
        raise ValidationFailure(
            "Transcript cleanup does not preserve enough of the source transcript",
            code="transcript_preservation_failed",
        )
    return round(score, 6)


#: Arabic-Indic digits mapped onto ASCII so "٦٠" and "60" are the same number.
_ARABIC_INDIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
#: A number as a learner would read it: 60, 1.8, 3/4, 1,500.
_NUMBER = re.compile(r"\d+(?:[.,/]\d+)*")


def numbers_in(text: str) -> set[str]:
    """Every number in a text, normalised so script and separators do not
    make the same quantity look like two.

    Trailing zeros after a decimal point are dropped ("1.50" == "1.5") and
    thousands commas are removed ("1,500" == "1500"); a fraction keeps its
    slash, because 3/4 is not 34.
    """
    found: set[str] = set()
    for raw in _NUMBER.findall(text.translate(_ARABIC_INDIC_DIGITS)):
        if "/" in raw:
            found.add(raw)
            continue
        value = raw.replace(",", "")
        if "." in value:
            value = value.rstrip("0").rstrip(".")
        found.add(value or "0")
    return found


def unsupported_numbers(*, claim: str, evidence_texts: list[str]) -> set[str]:
    """Numbers the claim states that no cited evidence contains.

    The lexical check above is a floor, not a fact check: it passes a claim
    that shares 8% of its words with the source, whatever numbers it invents.
    For study material a wrong number is the most damaging error there is --
    a learner memorises it -- and it is also the cheapest one to catch,
    because a number either appears in the source or it does not.

    Returns the offending numbers rather than raising, so a caller can
    choose: drop the one flashcard that carries an invented figure, or warn
    on a whole summary. Nothing here understands arithmetic: a figure the
    source states only as a sum of two others is reported as unsupported,
    which is why this is a warning signal and not a hard gate.
    """
    supported: set[str] = set()
    for evidence in evidence_texts:
        supported |= numbers_in(evidence)
    return numbers_in(claim) - supported
