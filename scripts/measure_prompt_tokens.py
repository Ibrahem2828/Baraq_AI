"""Measure what a Baraq request actually costs in input tokens.

Calls no provider and writes nothing outside the path given on the command
line. Run it from the repository root with the project interpreter:

    python scripts/measure_prompt_tokens.py --source path/to/arabic.pdf

What it reports, per task:

* the real token count of the system prompt, the static labels, every
  rendered variable and the whole request, using ``o200k_base`` -- the
  encoding of the gpt-5 family this service routes to;
* the same for the skills composition (``app/prompts/skills``), so the
  before/after is measured rather than argued;
* how far ``app.services.cost.estimate_tokens`` (characters / 4) is from the
  truth on Arabic, which is what the provider budget reserves against;
* how much of each request is a *stable* prefix, i.e. what the provider
  prompt cache could serve on a second call.

``tiktoken`` is not a runtime dependency of the service. Install it in a
throwaway environment to run this:  ``pip install tiktoken``.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.prompts.registry import PromptRegistry, PromptSpec
from app.prompts.skill_registry import SkillRegistry
from app.rag.chunker import ArabicAwareChunker
from app.rag.extractors import DocumentExtractor
from app.rag.guard import sanitize_untrusted_source
from app.services.cost import estimate_tokens

# app/core/config.py defaults, repeated here so the script reports the
# shipped configuration rather than whatever .env happens to be loaded.
RAG_MAX_CONTEXT_CHARS = 22_000
RAG_CHUNK_SIZE_CHARS = 2_200
RAG_CHUNK_OVERLAP_CHARS = 300
RAG_TOP_K = 10

#: OpenAI serves a cached prefix only from this many tokens up, in 128-token
#: steps (platform docs, prompt caching). Below it, nothing is ever cached.
OPENAI_CACHE_MIN_TOKENS = 1024

TASK_PARAMETERS: dict[str, dict[str, Any]] = {
    "kholasa_summarize": {
        "summary_length": "medium",
        "language": "ar",
        "include_flashcards": True,
        "include_review_questions": True,
        "focus_topics": [],
    },
    "fahes_generate_quiz": {
        "question_count": 10,
        "difficulty": "medium",
        "question_types": ["mcq", "true_false", "short_answer"],
        "language": "ar",
        "include_explanations": True,
        "focus_topics": [],
    },
    "khota_extract_topics": {"language": "ar"},
    "khota_generate_plan": {
        "language": "ar",
        "available_days": 14,
        "daily_available_minutes": 60,
        "preferred_session_minutes": 30,
    },
    "rasheed_recommend": {"language": "ar", "learner_goal": "رفع علامتي في الفيزياء"},
    "sada_cleanup_transcript": {"language": "ar", "cleanup_level": "light"},
}

#: gpt-5-mini, the model Django's default `balanced` tier resolves to
#: (config/pricing.yaml, verified 2026-09-03). USD per token.
INPUT_PER_TOKEN = 0.25 / 1_000_000
CACHED_INPUT_PER_TOKEN = 0.025 / 1_000_000

#: The facts a pipeline would hand SkillRegistry.compose() for the requests above.
SKILL_FACTS: dict[str, dict[str, Any]] = {
    "fahes_generate_quiz": {"question_types": ["mcq", "true_false", "short_answer"]},
    "kholasa_generate_summary": {
        "include_flashcards": True,
        "include_review_questions": True,
    },
    "khota_extract_topics": {},
    "khota_generate_plan": {},
    "rasheed_recommendations": {"quiz_attempts": 12, "topic_performance": [{"topic": "x"}]},
    "sada_transcribe_audio": {},
}

PROMPT_TO_SKILL_TASK = {
    "fahes_generate_quiz": "fahes_generate_quiz",
    "kholasa_summarize": "kholasa_generate_summary",
    "khota_extract_topics": "khota_extract_topics",
    "khota_generate_plan": "khota_generate_plan",
    "rasheed_recommend": "rasheed_recommendations",
    "sada_cleanup_transcript": "sada_transcribe_audio",
}

LEARNER_INSTRUCTIONS = "النطاق المطلوب: الوحدة الثانية\nركّز على القوانين والتعاريف وبسّط الشرح."


@dataclass(frozen=True, slots=True)
class TaskMeasurement:
    task: str
    system_tokens: int
    user_tokens: int
    total_tokens: int
    cacheable_prefix_tokens: int
    skills_instructions_tokens: int
    skills_block_tokens: int
    skills_total_tokens: int
    skills_cacheable_prefix_tokens: int
    skill_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Counter:
    encoding: str

    def __call__(self, text: str) -> int:
        import tiktoken

        return len(tiktoken.get_encoding(self.encoding).encode(text))


def build_source_context(pdf: Path) -> tuple[str, int]:
    """Reproduce RAGRetriever._context() on a real document."""
    doc = DocumentExtractor().extract(
        filename=pdf.name, mime_type="application/pdf", content=pdf.read_bytes()
    )
    chunks = ArabicAwareChunker(
        chunk_size=RAG_CHUNK_SIZE_CHARS, overlap=RAG_CHUNK_OVERLAP_CHARS
    ).chunk(doc)
    # retriever._budgeted_limit()
    limit = max(1, min(RAG_TOP_K, RAG_MAX_CONTEXT_CHARS // (RAG_CHUNK_SIZE_CHARS + 200)))
    parts: list[str] = []
    consumed = 0
    for ref_no, chunk in enumerate(chunks[:limit], start=1):
        header = f"[S{ref_no}] source_id=00000000-0000-0000-0000-000000000000"
        if chunk.page_number:
            header += f" page={chunk.page_number}"
        if chunk.section_title:
            header += f" section={chunk.section_title}"
        block = f"{header}\n{sanitize_untrusted_source(chunk.text).safe_text}"
        if consumed + len(block) > RAG_MAX_CONTEXT_CHARS:
            break
        parts.append(block)
        consumed += len(block)
    return "\n\n".join(parts), len(parts)


def render(spec: PromptSpec, source_context: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for name in sorted(set(re.findall(r"\$\{?(\w+)\}?", spec.user_template))):
        if name == "source_context":
            values[name] = source_context
        elif name in {"task_parameters", "request"}:
            values[name] = json.dumps(TASK_PARAMETERS.get(spec.name, {}), ensure_ascii=False)
        elif name == "learner_instructions":
            values[name] = LEARNER_INSTRUCTIONS
        elif name == "raw_transcript":
            values[name] = source_context
        else:
            values[name] = f"<{name}>"
    return values


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path, help="an Arabic PDF to retrieve from")
    parser.add_argument("--encoding", default="o200k_base")
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args()

    try:
        import tiktoken  # noqa: F401
    except ModuleNotFoundError:
        print("tiktoken is required: pip install tiktoken", file=sys.stderr)
        return 2

    count = Counter(args.encoding)
    root = Path(__file__).resolve().parents[1]
    prompts = PromptRegistry(root / "app" / "prompts" / "templates")
    skills = SkillRegistry(root / "app" / "prompts" / "skills")
    source_context, chunk_count = build_source_context(args.source)

    print(f"source: {args.source.name}")
    print(f"SOURCE_CONTEXT: {len(source_context)} chars in {chunk_count} chunks")
    ctx_tokens = count(source_context)
    print(
        f"Arabic density: {len(source_context) / max(ctx_tokens, 1):.2f} chars/token; "
        f"estimate_tokens()={estimate_tokens(source_context)} vs real {ctx_tokens} "
        f"({(ctx_tokens - estimate_tokens(source_context)) / max(ctx_tokens, 1) * 100:+.1f}% error)"
    )
    print()

    report: list[TaskMeasurement] = []
    header = (
        f"{'task':<26}{'sys':>7}{'vars':>8}{'total':>8}"
        f"{'skills sys':>12}{'skills blk':>12}{'new total':>11}{'cacheable':>11}"
    )
    print(header)
    print("-" * len(header))
    for spec in sorted(prompts.list(), key=lambda item: item.name):
        values = render(spec, source_context)
        user = spec.render_user(**values)
        sys_tokens = count(spec.system_prompt)
        user_tokens = count(user)
        total = sys_tokens + user_tokens

        task = PROMPT_TO_SKILL_TASK[spec.name]
        composed = skills.compose(task_type=task, facts=SKILL_FACTS[task])
        new_sys = count(composed.instructions)
        new_block = count(composed.skills_block)
        # Same variables, reordered: source first, then skills, then the
        # request-specific fields. Labels are the same handful of tokens.
        new_total = new_sys + new_block + sum(count(v) for v in values.values()) + 60
        cacheable = new_sys + (count(source_context) if "source_context" in values else 0)
        print(
            f"{spec.name:<26}{sys_tokens:>7}{user_tokens:>8}{total:>8}"
            f"{new_sys:>12}{new_block:>12}{new_total:>11}"
            f"{cacheable if cacheable >= OPENAI_CACHE_MIN_TOKENS else 0:>11}"
        )
        report.append(
            TaskMeasurement(
                task=spec.name,
                system_tokens=sys_tokens,
                user_tokens=user_tokens,
                total_tokens=total,
                cacheable_prefix_tokens=(
                    sys_tokens if sys_tokens >= OPENAI_CACHE_MIN_TOKENS else 0
                ),
                skills_instructions_tokens=new_sys,
                skills_block_tokens=new_block,
                skills_total_tokens=new_total,
                skills_cacheable_prefix_tokens=(
                    cacheable if cacheable >= OPENAI_CACHE_MIN_TOKENS else 0
                ),
                skill_ids=composed.skill_ids,
            )
        )

    print()
    print(
        "cacheable = tokens the provider could serve from its prompt cache on a "
        f"second call (0 when the prefix is under the {OPENAI_CACHE_MIN_TOKENS}-token minimum)."
    )

    # --- What conditional loading is worth on a plain request --------------
    #
    # The table above is the maximum: every optional list requested, every
    # question type asked for. A plain request asks for none of them, and
    # today pays for their rules anyway.
    lean_facts: dict[str, dict[str, Any]] = {
        "fahes_generate_quiz": {"question_types": ["mcq"]},
        "kholasa_generate_summary": {
            "include_flashcards": False,
            "include_review_questions": False,
        },
        "khota_extract_topics": {},
        "khota_generate_plan": {},
        "rasheed_recommendations": {"quiz_attempts": 12, "topic_performance": [{"topic": "x"}]},
        "sada_transcribe_audio": {},
    }
    print()
    print("Instruction tokens only (no source), plain request vs every option on:")
    print(f"{'task':<26}{'today':>8}{'skills max':>12}{'skills plain':>14}")
    for spec in sorted(prompts.list(), key=lambda item: item.name):
        task = PROMPT_TO_SKILL_TASK[spec.name]
        full = skills.compose(task_type=task, facts=SKILL_FACTS[task])
        lean = skills.compose(task_type=task, facts=lean_facts[task])
        print(
            f"{spec.name:<26}{count(spec.system_prompt):>8}"
            f"{count(full.instructions) + count(full.skills_block):>12}"
            f"{count(lean.instructions) + count(lean.skills_block):>14}"
        )

    # --- The journey the numbers are actually about -------------------------
    #
    # One upload, then the three characters a learner runs on it in the same
    # sitting: Kholasa, Fahes, and Khota (which itself makes two calls). All
    # five calls are inside the cache TTL of each other.
    print()
    print("One source, one sitting: Kholasa -> Fahes -> Khota (topics + plan)")
    journey = [
        "kholasa_summarize",
        "fahes_generate_quiz",
        "khota_extract_topics",
        "khota_generate_plan",
    ]
    by_name = {row.task: row for row in report}

    today_tokens = sum(by_name[name].total_tokens for name in journey)
    today_cached = 0  # every prefix diverges at the first user byte
    today_cost = today_tokens * INPUT_PER_TOKEN

    # With skills: instructions + SOURCE_CONTEXT is one byte-identical prefix
    # for the three source-reading calls, so calls 2 and 3 are served from
    # cache. The Khota narrative call drops SOURCE_CONTEXT entirely (audit
    # 2026-12-14, khota_generate_plan v4.0.0) and so caches nothing.
    prefix = by_name["kholasa_summarize"].skills_cacheable_prefix_tokens
    after_total = sum(by_name[name].skills_total_tokens for name in journey[:3])
    khota_plan_without_source = by_name["khota_generate_plan"].skills_total_tokens - ctx_tokens
    after_total += khota_plan_without_source
    after_cached = prefix * 2  # calls 2 and 3 hit the prefix call 1 wrote
    after_cost = (after_total - after_cached) * INPUT_PER_TOKEN + (
        after_cached * CACHED_INPUT_PER_TOKEN
    )
    print(f"  today : {today_tokens:>7} input tokens, {today_cached:>7} cached, ${today_cost:.5f}")
    print(f"  after : {after_total:>7} input tokens, {after_cached:>7} cached, ${after_cost:.5f}")
    print(
        f"  input spend {(today_cost - after_cost) / today_cost * 100:.0f}% lower "
        "(gpt-5-mini input prices; output is unchanged and is not counted here)"
    )
    journey_report = {
        "calls": journey,
        "today": {"input_tokens": today_tokens, "cached": today_cached, "usd": today_cost},
        "after": {"input_tokens": after_total, "cached": after_cached, "usd": after_cost},
    }
    if args.json_out:
        args.json_out.write_text(
            json.dumps(
                {
                    "source": args.source.name,
                    "source_context_chars": len(source_context),
                    "source_context_tokens": ctx_tokens,
                    "chunks": chunk_count,
                    "tasks": [asdict(row) for row in report],
                    "journey": journey_report,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        print(f"wrote {args.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
