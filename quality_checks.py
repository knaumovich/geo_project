"""Read-only quality checks for collected GEO response data and artifacts."""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from pathlib import Path

from normalization import split_competitors
from task_manager import GeoTask


DOMAIN_PATTERN = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$",
    re.IGNORECASE,
)
VALID_POSITIONS = {"N/A", "Mention only", *[str(number) for number in range(1, 11)]}


@dataclass(frozen=True)
class ResponseRecord:
    task: GeoTask
    result_topic: str
    collection_date: object
    company_mentioned: str
    position: str
    competitors: str
    citations: str
    full_answer: str
    screenshot: str
    notes: str

    @property
    def completed(self) -> bool:
        return bool(self.full_answer.strip())


@dataclass(frozen=True)
class QualityIssue:
    severity: str
    code: str
    task_key: str
    test_id: str
    query_id: str
    platform: str
    language: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {
            "severity": self.severity,
            "code": self.code,
            "task": self.task_key,
            "query": self.query_id,
            "platform": self.platform,
            "language": self.language,
            "message": self.message,
        }


def _issue(record: ResponseRecord, severity: str, code: str, message: str) -> QualityIssue:
    task = record.task
    return QualityIssue(
        severity,
        code,
        task.key,
        task.test_id,
        task.query_id,
        task.platform,
        task.language,
        message,
    )


def _citation_parts(value: str) -> list[str]:
    return [part.strip().lower() for part in value.split(";") if part.strip()]


def _read_open_problems(problem_log: Path) -> list[dict[str, str]]:
    if not problem_log.exists():
        return []
    try:
        with problem_log.open("r", encoding="utf-8-sig", newline="") as handle:
            return [
                row
                for row in csv.DictReader(handle)
                if str(row.get("status", "open")).strip().casefold() == "open"
            ]
    except (OSError, UnicodeError, csv.Error):
        return []


def run_quality_checks(
    records: list[ResponseRecord], raw_responses_dir: Path, problem_log: Path
) -> list[QualityIssue]:
    """Inspect workbook-derived records and raw files without modifying either."""
    issues: list[QualityIssue] = []
    records_by_key = {record.task.key: record for record in records}

    for record in records:
        raw_path = raw_responses_dir / f"{record.task.artifact_stem}.txt"
        if record.completed:
            if not raw_path.exists():
                issues.append(
                    _issue(
                        record,
                        "warning",
                        "raw_response_missing",
                        "Excel has a Full Answer but the preserved raw-response file is missing.",
                    )
                )
            else:
                try:
                    raw_response = raw_path.read_text(encoding="utf-8")
                    if raw_response != record.full_answer:
                        issues.append(
                            _issue(
                                record,
                                "error",
                                "raw_response_mismatch",
                                "Excel Full Answer differs from the preserved raw response.",
                            )
                        )
                except (OSError, UnicodeError):
                    issues.append(
                        _issue(
                            record,
                            "error",
                            "raw_response_unreadable",
                            "The preserved raw-response file cannot be read as UTF-8.",
                        )
                    )
            if not record.collection_date:
                issues.append(
                    _issue(record, "warning", "date_missing", "Completed response has no date.")
                )
            if record.company_mentioned not in {"Yes", "No"}:
                issues.append(
                    _issue(
                        record,
                        "error",
                        "company_mention_invalid",
                        "Company Mentioned must be Yes or No for a completed response.",
                    )
                )
            if record.position not in VALID_POSITIONS:
                issues.append(
                    _issue(
                        record,
                        "error",
                        "position_invalid",
                        f"Position {record.position!r} is not an allowed value.",
                    )
                )
            if record.company_mentioned == "No" and record.position != "N/A":
                issues.append(
                    _issue(
                        record,
                        "warning",
                        "mention_position_conflict",
                        "Company is marked No but position is not N/A.",
                    )
                )
            if record.company_mentioned == "Yes" and record.position == "N/A":
                issues.append(
                    _issue(
                        record,
                        "warning",
                        "mention_position_conflict",
                        "Company is marked Yes but position is N/A.",
                    )
                )

            competitors = split_competitors(record.competitors)
            raw_competitor_count = len(
                [
                    part
                    for part in record.competitors.replace(";", "\n").splitlines()
                    if part.strip()
                ]
            )
            if len(competitors) < raw_competitor_count:
                issues.append(
                    _issue(
                        record,
                        "warning",
                        "competitor_duplicate",
                        "Competitor field contains duplicate names after basic normalization.",
                    )
                )

            invalid_domains = [
                part for part in _citation_parts(record.citations) if not DOMAIN_PATTERN.fullmatch(part)
            ]
            if invalid_domains:
                issues.append(
                    _issue(
                        record,
                        "warning",
                        "citation_domain_invalid",
                        "Citation field contains non-domain value(s): " + ", ".join(invalid_domains),
                    )
                )
        elif raw_path.exists():
            issues.append(
                _issue(
                    record,
                    "info",
                    "staged_raw_response",
                    "A preserved raw response exists for this incomplete Excel slot.",
                )
            )

        if record.result_topic.strip() != record.task.topic.strip():
            issues.append(
                _issue(
                    record,
                    "warning",
                    "topic_mismatch",
                    "Result-row topic differs from the Query Bank topic.",
                )
            )

    if raw_responses_dir.exists():
        known_keys = set(records_by_key)
        for path in raw_responses_dir.glob("*.txt"):
            if path.stem not in known_keys:
                issues.append(
                    QualityIssue(
                        "warning",
                        "unexpected_raw_file",
                        path.stem,
                        "",
                        "",
                        "",
                        "",
                        f"Raw-response filename does not map to a workbook task: {path.name}",
                    )
                )

    for problem in _read_open_problems(problem_log):
        key = f"{problem.get('test_id', '').strip()}-{problem.get('language', '').strip()}"
        record = records_by_key.get(key)
        if record and record.completed:
            issues.append(
                _issue(
                    record,
                    "info",
                    "completed_with_open_problem",
                    "This completed task still has an open entry in problems.csv.",
                )
            )

    severity_order = {"error": 0, "warning": 1, "info": 2}
    return sorted(
        issues,
        key=lambda item: (severity_order.get(item.severity, 9), item.task_key, item.code),
    )
