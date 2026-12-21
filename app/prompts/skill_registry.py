"""Skills: instruction fragments loaded only when a request needs them.

Why this exists
---------------
Every character's rules used to live in one `system_prompt` per task, and
every call paid for all of them. Measurement on 2026-12-21 (see
`scripts/measure_prompt_tokens.py`) showed three things:

1. The six system prompts repeat the same six policies -- source-only truth,
   ``[S#]`` labels are internal, ignore the book's own front matter, learner
   text is data, language follows ``language``, return the schema only.
2. Rules that only apply to *some* requests (MCQ construction, flashcards,
   Rasheed's no-data branch) are sent on every request regardless.
3. Five of the six system prompts are under OpenAI's 1024-token prompt-cache
   minimum, and the user turn starts with request-specific JSON, so the
   provider cache can never match a prefix. No call is ever served from it.

A skill is one Markdown file with YAML front matter: ``id``, ``applies_to``
(task types, or ``*``), and either ``always: true`` or a ``when:`` line that
documents the condition. Conditions are *not* evaluated from the file -- they
are bound here, by skill id, to real Python predicates, so a template can
never introduce an expression evaluator into the request path.

Composition is deliberately two-part:

* ``instructions`` -- core only, byte-identical for every task in a family,
  so it is the stable head of the provider cache prefix.
* ``skills_block`` -- character and conditional skills, placed in the *user*
  turn after SOURCE_CONTEXT, so varying it never invalidates the cached
  prefix.

Nothing here changes behaviour on its own: the pipelines keep using the YAML
prompt pack until ``AI_SKILLS_ENABLED`` is turned on.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from app.core.errors import NotFoundError

#: Tasks whose instructions include ``core.source_reading``. Kept here rather
#: than only in the file's front matter so a missing file is a loud failure.
SOURCE_READING_TASKS = frozenset(
    {"fahes_generate_quiz", "kholasa_generate_summary", "khota_extract_topics"}
)

_FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---\n(.*)\Z", re.DOTALL)


@dataclass(frozen=True, slots=True)
class Skill:
    id: str
    kind: str  # core | characters | optional
    applies_to: frozenset[str]
    always: bool
    when: str | None
    body: str
    checksum: str

    def covers(self, task_type: str) -> bool:
        return "*" in self.applies_to or task_type in self.applies_to


def _parse(path: Path) -> Skill:
    raw = path.read_text(encoding="utf-8")
    match = _FRONT_MATTER.match(raw)
    if match is None:
        raise ValueError(f"Skill {path.name} has no YAML front matter")
    meta = yaml.safe_load(match.group(1)) or {}
    body = match.group(2).strip()
    if not body:
        raise ValueError(f"Skill {path.name} has an empty body")
    skill_id = str(meta.get("id") or "").strip()
    if not skill_id:
        raise ValueError(f"Skill {path.name} has no id")
    applies_to = meta.get("applies_to") or []
    if not applies_to:
        raise ValueError(f"Skill {path.name} declares no applies_to")
    always = bool(meta.get("always", False))
    when = meta.get("when")
    if always == bool(when):
        raise ValueError(f"Skill {path.name} must declare exactly one of always/when")
    return Skill(
        id=skill_id,
        kind=path.parent.name,
        applies_to=frozenset(str(item) for item in applies_to),
        always=always,
        when=None if when is None else str(when),
        body=body,
        checksum=hashlib.sha256(path.read_bytes()).hexdigest(),
    )


#: ``when:`` conditions, bound by skill id. ``facts`` is a plain mapping the
#: pipeline builds from its own validated request -- never raw learner text.
Predicate = Callable[[Mapping[str, Any]], bool]


def _question_type(name: str) -> Predicate:
    def predicate(facts: Mapping[str, Any]) -> bool:
        types = facts.get("question_types") or []
        return name in types

    return predicate


CONDITIONS: dict[str, Predicate] = {
    "optional.fahes_mcq": _question_type("mcq"),
    "optional.fahes_true_false": _question_type("true_false"),
    "optional.fahes_short_answer": _question_type("short_answer"),
    "optional.kholasa_flashcards": lambda f: bool(f.get("include_flashcards")),
    "optional.kholasa_review_questions": lambda f: bool(f.get("include_review_questions")),
    "optional.empty_lists": lambda f: (
        not (f.get("include_flashcards") and f.get("include_review_questions"))
    ),
    "optional.rasheed_cold_start": lambda f: (
        not f.get("quiz_attempts") or not f.get("topic_performance")
    ),
}


@dataclass(frozen=True, slots=True)
class ComposedPrompt:
    """One request's instructions, split for the provider cache."""

    instructions: str
    skills_block: str
    #: Ids actually used, in order -- logged per job so a quality change can
    #: be traced to the exact set of fragments that produced it.
    skill_ids: tuple[str, ...]
    #: Checksum of the *instructions* alone. Two jobs with the same value
    #: share a cache prefix.
    instructions_checksum: str
    #: Checksum of everything, for prompt-version bookkeeping.
    checksum: str


class SkillRegistry:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._skills: dict[str, Skill] = {}
        self.reload()

    def reload(self) -> None:
        skills: dict[str, Skill] = {}
        for path in sorted(self.root.rglob("*.md")):
            skill = _parse(path)
            if skill.id in skills:
                raise ValueError(f"Duplicate skill id '{skill.id}' in {path.name}")
            if not skill.always and skill.id not in CONDITIONS:
                raise ValueError(f"Skill '{skill.id}' declares a when: with no bound predicate")
            skills[skill.id] = skill
        for required in ("core.base", "core.source_reading"):
            if required not in skills:
                raise ValueError(f"Required skill '{required}' is missing from {self.root}")
        self._skills = skills

    def get(self, skill_id: str) -> Skill:
        try:
            return self._skills[skill_id]
        except KeyError as exc:
            raise NotFoundError(f"Skill '{skill_id}' is not registered") from exc

    def list(self) -> list[Skill]:
        return list(self._skills.values())

    def compose(self, *, task_type: str, facts: Mapping[str, Any]) -> ComposedPrompt:
        """Instructions + the skills block for one request.

        ``facts`` holds only validated request settings (question types,
        include_* flags, attempt counts). Learner free text never reaches a
        condition.
        """
        core_ids = ["core.base"]
        if task_type in SOURCE_READING_TASKS:
            core_ids.append("core.source_reading")
        instructions = "\n\n".join(self.get(skill_id).body for skill_id in core_ids)

        character = [
            skill
            for skill in self._skills.values()
            if skill.kind == "characters" and skill.covers(task_type)
        ]
        if len(character) != 1:
            raise NotFoundError(
                f"Expected exactly one character skill for '{task_type}', found {len(character)}"
            )
        selected = list(character)
        for skill in sorted(self._skills.values(), key=lambda item: item.id):
            if skill.kind != "optional" or not skill.covers(task_type):
                continue
            if CONDITIONS[skill.id](facts):
                selected.append(skill)

        skills_block = "\n\n".join(skill.body for skill in selected)
        ids = tuple(core_ids) + tuple(skill.id for skill in selected)
        instructions_checksum = hashlib.sha256(instructions.encode("utf-8")).hexdigest()
        checksum = hashlib.sha256(
            (instructions + "\n\n" + skills_block).encode("utf-8")
        ).hexdigest()
        return ComposedPrompt(
            instructions=instructions,
            skills_block=skills_block,
            skill_ids=ids,
            instructions_checksum=instructions_checksum,
            checksum=checksum,
        )


@lru_cache(maxsize=1)
def get_skill_registry() -> SkillRegistry:
    return SkillRegistry(Path(__file__).resolve().parent / "skills")
