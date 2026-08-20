"""Provider-neutral data models for repeatable API benchmark runs."""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any


PROVIDER_CODES = {
    "Groq": "GRQ",
    "Gemini": "GEM",
    "Zhipu AI": "ZAI",
}
PROVIDER_ORDER = tuple(PROVIDER_CODES)
LANGUAGE_ORDER = ("EN", "ZH")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class QuerySnapshot:
    query_id: str
    topic: str
    english_query: str
    chinese_query: str


@dataclass(frozen=True)
class BenchmarkTask:
    run_id: str
    result_id: str
    query_id: str
    topic: str
    provider: str
    provider_code: str
    language: str
    prompt: str
    replicate: int = 1

    @property
    def prompt_sha256(self) -> str:
        return sha256_text(self.prompt)

    @property
    def artifact_stem(self) -> str:
        return self.result_id


@dataclass(frozen=True)
class RunPlan:
    run_id: str
    profile: str
    created_at: datetime
    source_workbook: str
    source_workbook_sha256: str
    query_snapshot: tuple[QuerySnapshot, ...]
    tasks: tuple[BenchmarkTask, ...]

    @property
    def request_count(self) -> int:
        return len(self.tasks)


@dataclass(frozen=True)
class ProviderResponse:
    provider: str
    model: str
    answer: str
    raw_response: dict[str, Any]
    citations: tuple[str, ...] = ()
    search_results: tuple[dict[str, Any], ...] = ()
    usage: dict[str, Any] = field(default_factory=dict)
    provider_request_id: str = ""
    finish_reason: str = ""


@dataclass(frozen=True)
class ConnectivityResult:
    provider: str
    model: str
    status: str
    detail: str


@dataclass(frozen=True)
class AttemptRecord:
    attempt_id: str
    run_id: str
    result_id: str
    attempt_number: int
    started_at: datetime
    finished_at: datetime
    status: str
    provider: str
    model: str
    error_class: str = ""
    error_message: str = ""
    retryable: bool = False
    request_path: str = ""
    response_path: str = ""


@dataclass(frozen=True)
class ResultRecord:
    run_id: str
    result_id: str
    query_id: str
    topic: str
    provider: str
    provider_code: str
    model: str
    search_mode: str
    language: str
    replicate: int
    prompt: str
    prompt_sha256: str
    answer: str
    company_mentioned: str
    position: str
    competitors: str
    citations: str
    citation_domains: str
    review_status: str
    started_at: datetime
    completed_at: datetime
    latency_ms: int
    provider_request_id: str
    finish_reason: str
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    request_path: str
    response_path: str
    answer_path: str
    response_sha256: str
    review_method: str = ""
    review_confidence: str = ""
    review_evidence_path: str = ""


def jsonable_dataclass(value: Any) -> dict[str, Any]:
    """Convert a dataclass to JSON-compatible primitives."""
    result = asdict(value)
    for key, item in tuple(result.items()):
        if isinstance(item, datetime):
            result[key] = item.isoformat()
    return result
