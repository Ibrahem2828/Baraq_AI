"""The skills layer: what gets loaded, what never does, and what stays stable.

These tests guard the two properties the design depends on:

* conditional skills are absent unless the request asks for them, and
* the ``instructions`` half is byte-identical across every task in a family,
  which is the whole reason the provider prompt cache can hit.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core.errors import NotFoundError
from app.prompts.skill_registry import (
    CONDITIONS,
    SOURCE_READING_TASKS,
    SkillRegistry,
    get_skill_registry,
)

SKILLS_ROOT = Path(__file__).resolve().parents[1] / "app" / "prompts" / "skills"

ALL_TASKS = (
    "fahes_generate_quiz",
    "kholasa_generate_summary",
    "khota_extract_topics",
    "khota_generate_plan",
    "rasheed_recommendations",
    "sada_transcribe_audio",
)


@pytest.fixture(scope="module")
def registry() -> SkillRegistry:
    return SkillRegistry(SKILLS_ROOT)


def test_every_task_composes_to_exactly_one_character_skill(registry: SkillRegistry) -> None:
    for task in ALL_TASKS:
        composed = registry.compose(task_type=task, facts={})
        characters = [i for i in composed.skill_ids if i.startswith("character.")]
        assert len(characters) == 1, f"{task} -> {composed.skill_ids}"


def test_source_reading_tasks_share_one_byte_identical_instruction_prefix(
    registry: SkillRegistry,
) -> None:
    checksums = {
        task: registry.compose(task_type=task, facts={}).instructions_checksum
        for task in SOURCE_READING_TASKS
    }
    assert len(set(checksums.values())) == 1, checksums


def test_a_tasks_instructions_do_not_change_with_the_request(registry: SkillRegistry) -> None:
    """Request-specific rules belong in the skills block, never in the cached
    prefix -- otherwise the cache can never hit twice."""
    lean = registry.compose(
        task_type="kholasa_generate_summary",
        facts={"include_flashcards": False, "include_review_questions": False},
    )
    rich = registry.compose(
        task_type="kholasa_generate_summary",
        facts={"include_flashcards": True, "include_review_questions": True},
    )
    assert lean.instructions == rich.instructions
    assert lean.skills_block != rich.skills_block


def test_non_source_tasks_do_not_carry_the_source_contract(registry: SkillRegistry) -> None:
    for task in ("rasheed_recommendations", "sada_transcribe_audio"):
        composed = registry.compose(task_type=task, facts={})
        assert "core.source_reading" not in composed.skill_ids
        assert "SOURCE_CONTEXT" not in composed.instructions


@pytest.mark.parametrize(
    ("skill_id", "yes", "no"),
    [
        (
            "optional.fahes_mcq",
            {"question_types": ["mcq", "true_false"]},
            {"question_types": ["short_answer"]},
        ),
        (
            "optional.kholasa_flashcards",
            {"include_flashcards": True},
            {"include_flashcards": False},
        ),
        (
            "optional.rasheed_cold_start",
            {"quiz_attempts": 0, "topic_performance": []},
            {"quiz_attempts": 9, "topic_performance": [{"topic": "x"}]},
        ),
    ],
)
def test_conditional_skills_load_only_when_the_request_needs_them(
    registry: SkillRegistry, skill_id: str, yes: dict[str, object], no: dict[str, object]
) -> None:
    task = next(iter(registry.get(skill_id).applies_to))
    assert skill_id in registry.compose(task_type=task, facts=yes).skill_ids
    assert skill_id not in registry.compose(task_type=task, facts=no).skill_ids


def test_a_plain_kholasa_request_never_mentions_flashcards(registry: SkillRegistry) -> None:
    composed = registry.compose(
        task_type="kholasa_generate_summary",
        facts={"include_flashcards": False, "include_review_questions": False},
    )
    assert "flashcards:" not in composed.skills_block


def test_every_conditional_skill_has_a_bound_predicate(registry: SkillRegistry) -> None:
    for skill in registry.list():
        if skill.always:
            continue
        assert skill.id in CONDITIONS, skill.id


def test_unknown_task_is_refused(registry: SkillRegistry) -> None:
    with pytest.raises(NotFoundError):
        registry.compose(task_type="not_a_task", facts={})


def test_the_shipped_pack_loads(tmp_path: Path) -> None:
    assert get_skill_registry().get("core.base").body


def test_a_skill_without_front_matter_is_refused(tmp_path: Path) -> None:
    (tmp_path / "broken.md").write_text("no front matter here", encoding="utf-8")
    with pytest.raises(ValueError, match="front matter"):
        SkillRegistry(tmp_path)


def test_a_skill_claiming_both_always_and_when_is_refused(tmp_path: Path) -> None:
    (tmp_path / "bad.md").write_text(
        '---\nid: core.base\napplies_to: ["*"]\nalways: true\nwhen: "x"\n---\nbody\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="exactly one"):
        SkillRegistry(tmp_path)
