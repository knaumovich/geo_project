"""GEO task model, deterministic ordering, and progress calculations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable


PLATFORM_CODE_TO_NAME = {
    "CGPT": "ChatGPT",
    "DS": "DeepSeek",
    "PPX": "Perplexity",
}
PLATFORM_ORDER = tuple(PLATFORM_CODE_TO_NAME.values())
LANGUAGE_ORDER = ("EN", "ZH")
LANGUAGE_NAMES = {"EN": "English", "ZH": "Chinese"}


@dataclass(frozen=True)
class GeoTask:
    test_id: str
    query_id: str
    topic: str
    platform: str
    language: str
    prompt: str
    excel_row: int

    @property
    def key(self) -> str:
        return f"{self.test_id}-{self.language}"

    @property
    def language_name(self) -> str:
        return LANGUAGE_NAMES[self.language]

    @property
    def artifact_stem(self) -> str:
        return self.key


@dataclass(frozen=True)
class TaskStatus:
    task: GeoTask
    completed: bool
    existing_notes: str = ""


def next_incomplete_task(
    statuses: Iterable[TaskStatus], excluded_keys: set[str] | None = None
) -> GeoTask | None:
    excluded = excluded_keys or set()
    for status in statuses:
        if not status.completed and status.task.key not in excluded:
            return status.task
    return None


def calculate_progress(statuses: Iterable[TaskStatus]) -> dict[str, object]:
    items = list(statuses)
    completed = [item for item in items if item.completed]
    by_platform = {
        platform: {
            "completed": sum(
                item.completed and item.task.platform == platform for item in items
            ),
            "total": sum(item.task.platform == platform for item in items),
        }
        for platform in PLATFORM_ORDER
    }
    by_language = {
        language: {
            "completed": sum(
                item.completed and item.task.language == language for item in items
            ),
            "total": sum(item.task.language == language for item in items),
        }
        for language in LANGUAGE_ORDER
    }

    row_completion: dict[str, set[str]] = {}
    for item in completed:
        row_completion.setdefault(item.task.test_id, set()).add(item.task.language)
    full_rows = sum(languages == set(LANGUAGE_ORDER) for languages in row_completion.values())
    total_rows = len({item.task.test_id for item in items})

    return {
        "completed_responses": len(completed),
        "total_responses": len(items),
        "fully_completed_rows": full_rows,
        "total_rows": total_rows,
        "by_platform": by_platform,
        "by_language": by_language,
    }
