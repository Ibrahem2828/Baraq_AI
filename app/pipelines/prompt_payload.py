"""Lossless prompt serialization: reduce repetition, never truncate study facts."""

from __future__ import annotations

import json
from typing import Any

from app.schemas.khota import PlanDay


def compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def compact_plan(days: list[PlanDay]) -> str:
    """Keep every day and task, defining identical tasks only once.

    The catalog is zero-indexed; task_ids retain order and repeated occurrences.
    For tiny plans, ordinary compact JSON can be cheaper than a catalog.
    """
    raw = [day.model_dump(mode="json") for day in days]
    catalog: list[dict[str, Any]] = []
    indices: dict[str, int] = {}
    encoded_days = []
    for day in raw:
        task_ids = []
        for task in day["tasks"]:
            key = compact_json(task)
            if key not in indices:
                indices[key] = len(catalog)
                catalog.append(task)
            task_ids.append(indices[key])
        encoded_days.append(
            {"date": day["date"], "total_minutes": day["total_minutes"], "task_ids": task_ids}
        )
    ordinary = compact_json(raw)
    encoded = compact_json(
        {"task_catalog": catalog, "days": encoded_days, "task_id_base": 0}
    )
    return encoded if len(encoded) < len(ordinary) else ordinary
