"""Read-only integrity checks for automated API benchmark evidence."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .models import sha256_text
from .workbook import ApiWorkbook


@dataclass(frozen=True)
class ApiQualityIssue:
    severity: str
    code: str
    run_id: str
    result_id: str
    provider: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return asdict(self)


def _resolve(project_root: Path, value: Any) -> Path | None:
    text = str(value or "").strip()
    if not text:
        return None
    path = Path(text)
    return path if path.is_absolute() else project_root / path


def _issue(
    issues: list[ApiQualityIssue],
    severity: str,
    code: str,
    run_id: str,
    result_id: str,
    provider: str,
    message: str,
) -> None:
    issues.append(ApiQualityIssue(severity, code, run_id, result_id, provider, message))


def run_api_quality_checks(
    workbook: ApiWorkbook,
    project_root: Path,
    run_id: str,
) -> list[ApiQualityIssue]:
    issues: list[ApiQualityIssue] = []
    results = workbook.result_rows(run_id)
    attempts = workbook.attempt_rows(run_id)
    snapshot = workbook.query_snapshot(run_id)
    provider_configs = workbook.manifest_provider_configs(run_id)
    task_matrix = set(workbook.task_matrix(run_id))
    seen: set[str] = set()
    succeeded_attempts = {
        str(row.get("Result ID") or "")
        for row in attempts
        if str(row.get("Status") or "") == "succeeded"
    }

    for row in results:
        result_id = str(row.get("Result ID") or "")
        provider = str(row.get("Provider") or "")
        if result_id in seen:
            _issue(issues, "error", "duplicate_result", run_id, result_id, provider, "Duplicate result ID.")
        seen.add(result_id)
        prompt = str(row.get("Prompt") or "")
        if sha256_text(prompt) != str(row.get("Prompt SHA256") or ""):
            _issue(issues, "error", "prompt_hash_mismatch", run_id, result_id, provider, "Prompt SHA256 does not match the stored prompt.")
        query_id = str(row.get("Query ID") or "")
        language = str(row.get("Language") or "")
        expected_query = snapshot.get(query_id, {}).get(language)
        if expected_query is None or expected_query != prompt:
            _issue(issues, "error", "prompt_snapshot_mismatch", run_id, result_id, provider, "Result prompt differs from the immutable query snapshot.")
        expected_provider = provider_configs.get(provider)
        if not expected_provider:
            _issue(issues, "error", "provider_manifest_mismatch", run_id, result_id, provider, "Provider is absent from the run manifest.")
        else:
            if str(row.get("Model") or "") != str(expected_provider.get("model") or ""):
                _issue(issues, "error", "model_manifest_mismatch", run_id, result_id, provider, "Result model differs from the run manifest.")
            if str(row.get("Search Mode") or "") != str(expected_provider.get("search_mode") or ""):
                _issue(issues, "error", "search_manifest_mismatch", run_id, result_id, provider, "Search mode differs from the run manifest.")
        if task_matrix:
            dimension = f"{query_id}|{provider}|{language}|{int(row.get('Replicate') or 1)}"
            if dimension not in task_matrix:
                _issue(issues, "error", "task_matrix_mismatch", run_id, result_id, provider, "Result is not part of the saved task matrix.")
        for header, code in (
            ("Request Path", "missing_request_artifact"),
            ("Response Path", "missing_response_artifact"),
            ("Answer Path", "missing_answer_artifact"),
        ):
            path = _resolve(project_root, row.get(header))
            if path is None or not path.is_file():
                _issue(issues, "error", code, run_id, result_id, provider, f"{header} is missing or invalid.")
        response_path = _resolve(project_root, row.get("Response Path"))
        if response_path and response_path.is_file():
            digest = hashlib.sha256(response_path.read_bytes()).hexdigest()
            if digest != str(row.get("Response SHA256") or ""):
                _issue(issues, "error", "response_hash_mismatch", run_id, result_id, provider, "Raw response hash does not match Excel.")
            try:
                json.loads(response_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                _issue(issues, "error", "malformed_response_artifact", run_id, result_id, provider, "Raw response artifact is not valid UTF-8 JSON.")
        answer_path = _resolve(project_root, row.get("Answer Path"))
        if answer_path and answer_path.is_file():
            try:
                answer = answer_path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                answer = None
            if answer is None or answer != str(row.get("Answer") or ""):
                _issue(issues, "error", "answer_mismatch", run_id, result_id, provider, "Answer artifact differs from the Excel answer.")
        if result_id not in succeeded_attempts:
            _issue(issues, "warning", "missing_success_attempt", run_id, result_id, provider, "Result has no corresponding succeeded attempt row.")
        mentioned = str(row.get("Company Mentioned?") or "")
        position = str(row.get("Position") or "")
        if mentioned == "No" and position != "N/A":
            _issue(issues, "error", "mention_position_conflict", run_id, result_id, provider, "Company Mentioned? is No but Position is not N/A.")
        if mentioned not in {"Yes", "No"}:
            _issue(issues, "error", "invalid_mention", run_id, result_id, provider, "Company Mentioned? must be Yes or No.")
        review_status = str(row.get("Review Status") or "")
        if review_status not in {
            "pending", "needs_review", "auto_reviewed", "reviewed",
        }:
            _issue(
                issues,
                "warning",
                "invalid_review_status",
                run_id,
                result_id,
                provider,
                "Review Status is not a supported review state.",
            )
        review_method = str(row.get("Review Method") or "").strip()
        review_confidence = str(row.get("Review Confidence") or "").strip()
        evidence_path = _resolve(project_root, row.get("Review Evidence Path"))
        if review_method:
            if review_confidence not in {"high", "medium", "low"}:
                _issue(issues, "error", "invalid_review_confidence", run_id, result_id, provider, "Automated review confidence must be high, medium, or low.")
            if evidence_path is None or not evidence_path.is_file():
                _issue(issues, "error", "missing_review_evidence", run_id, result_id, provider, "Deterministic review evidence is missing or invalid.")
            else:
                try:
                    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
                except (OSError, UnicodeError, json.JSONDecodeError):
                    evidence = None
                    _issue(issues, "error", "malformed_review_evidence", run_id, result_id, provider, "Review evidence is not valid UTF-8 JSON.")
                if isinstance(evidence, dict) and str(evidence.get("result_id") or "") != result_id:
                    _issue(issues, "error", "review_evidence_result_mismatch", run_id, result_id, provider, "Review evidence belongs to another result.")
        if review_status == "auto_reviewed" and review_confidence != "high":
            _issue(issues, "error", "auto_review_confidence_conflict", run_id, result_id, provider, "Auto-reviewed results must have high overall confidence.")
        for citation in str(row.get("Citations") or "").split(";"):
            citation = citation.strip()
            if not citation:
                continue
            try:
                parsed = urlsplit(citation)
                valid = parsed.scheme in {"http", "https"} and bool(parsed.hostname)
            except ValueError:
                valid = False
            if not valid:
                _issue(issues, "warning", "invalid_citation_url", run_id, result_id, provider, f"Invalid citation URL: {citation}")

    for row in attempts:
        result_id = str(row.get("Result ID") or "")
        provider = str(row.get("Provider") or "")
        request_path = _resolve(project_root, row.get("Request Path"))
        if request_path is None or not request_path.is_file():
            _issue(issues, "error", "missing_attempt_request", run_id, result_id, provider, "Attempt request artifact is missing.")
        response_path = _resolve(project_root, row.get("Response Path"))
        status = str(row.get("Status") or "")
        if status == "succeeded" and (response_path is None or not response_path.is_file()):
            _issue(issues, "error", "missing_attempt_response", run_id, result_id, provider, "Succeeded attempt response artifact is missing.")
        elif status != "succeeded" and not str(row.get("Response Path") or "").strip():
            _issue(issues, "info", "legacy_error_without_artifact", run_id, result_id, provider, "Failed attempt predates preserved HTTP error artifacts.")

    return issues
