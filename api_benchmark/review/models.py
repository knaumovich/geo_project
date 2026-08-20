"""Serializable models for deterministic review values and their evidence."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class EvidenceSpan:
    matched_text: str
    context: str
    start: int
    end: int
    alias: str = ""
    canonical_name: str = ""


@dataclass(frozen=True)
class FieldAssessment:
    value: Any
    confidence: str
    reason: str
    evidence: tuple[EvidenceSpan, ...] = ()


@dataclass(frozen=True)
class AutomatedReview:
    company: FieldAssessment
    position: FieldAssessment
    competitors: FieldAssessment
    citations: FieldAssessment
    citation_domains: tuple[str, ...]
    unknown_candidates: tuple[str, ...]
    overall_confidence: str
    review_status: str
    review_reasons: tuple[str, ...]
    analyzer_version: str = "deterministic-v1"

    @property
    def company_mentioned(self) -> str:
        return str(self.company.value)

    @property
    def position_value(self) -> str:
        return str(self.position.value)

    @property
    def competitor_names(self) -> tuple[str, ...]:
        return tuple(str(value) for value in self.competitors.value)

    @property
    def citation_urls(self) -> tuple[str, ...]:
        return tuple(str(value) for value in self.citations.value)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)
