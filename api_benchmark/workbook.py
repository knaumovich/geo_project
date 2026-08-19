"""Dedicated, append-oriented Excel ledger for automated API benchmark data."""

from __future__ import annotations

import csv
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils.exceptions import InvalidFileException

from .config import ProviderConfig
from .models import AttemptRecord, ResultRecord, RunPlan, jsonable_dataclass


SNAPSHOT_SHEET = "00_Query_Snapshot"
MANIFEST_SHEET = "01_Run_Manifest"
RESULTS_SHEET = "02_API_Results"
ATTEMPTS_SHEET = "03_API_Attempts"

SNAPSHOT_HEADERS = [
    "Run ID", "Query ID", "Topic", "English Query", "Chinese Query",
]
MANIFEST_HEADERS = [
    "Run ID", "Profile", "Created At UTC", "Source Workbook",
    "Source Workbook SHA256", "Providers JSON", "Languages", "Selected Query IDs",
    "Replicates", "Planned Requests", "Completed Results", "Failed Attempts",
    "Uncertain Attempts", "Status", "Updated At UTC",
]
RESULT_HEADERS = [
    "Run ID", "Result ID", "Query ID", "Topic", "Provider", "Provider Code",
    "Model", "Search Mode", "Language", "Replicate", "Prompt",
    "Prompt SHA256", "Answer", "Company Mentioned?", "Position", "Competitors",
    "Citations", "Citation Domains", "Review Status", "Started At UTC",
    "Completed At UTC", "Latency MS", "Provider Request ID", "Finish Reason",
    "Input Tokens", "Output Tokens", "Total Tokens", "Request Path",
    "Response Path", "Answer Path", "Response SHA256",
]
ATTEMPT_HEADERS = [
    "Attempt ID", "Run ID", "Result ID", "Attempt Number", "Started At UTC",
    "Finished At UTC", "Status", "Provider", "Model", "Error Class",
    "Error Message", "Retryable", "Request Path", "Response Path",
]


class ApiWorkbookError(RuntimeError):
    pass


class DuplicateResultError(ApiWorkbookError):
    pass


def _header_map(sheet) -> dict[str, int]:
    return {
        str(cell.value).strip(): cell.column
        for cell in sheet[1]
        if cell.value is not None and str(cell.value).strip()
    }


def _excel_value(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value
    return value


class ApiWorkbook:
    def __init__(self, path: Path):
        self.path = Path(path)

    def _new_workbook(self) -> Workbook:
        workbook = Workbook()
        default = workbook.active
        workbook.remove(default)
        for title, headers in (
            (SNAPSHOT_SHEET, SNAPSHOT_HEADERS),
            (MANIFEST_SHEET, MANIFEST_HEADERS),
            (RESULTS_SHEET, RESULT_HEADERS),
            (ATTEMPTS_SHEET, ATTEMPT_HEADERS),
        ):
            sheet = workbook.create_sheet(title)
            sheet.append(headers)
            for cell in sheet[1]:
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="1F4E78")
            sheet.freeze_panes = "A2"
            sheet.auto_filter.ref = f"A1:{sheet.cell(1, len(headers)).coordinate}"
        return workbook

    def _validate(self, workbook) -> None:
        expected = {
            SNAPSHOT_SHEET: SNAPSHOT_HEADERS,
            MANIFEST_SHEET: MANIFEST_HEADERS,
            RESULTS_SHEET: RESULT_HEADERS,
            ATTEMPTS_SHEET: ATTEMPT_HEADERS,
        }
        missing = [name for name in expected if name not in workbook.sheetnames]
        if missing:
            raise ApiWorkbookError(
                "API workbook is missing required sheets: " + ", ".join(missing)
            )
        for name, headers in expected.items():
            actual = _header_map(workbook[name])
            missing_headers = [header for header in headers if header not in actual]
            if missing_headers:
                raise ApiWorkbookError(
                    f"{name} is missing columns: {', '.join(missing_headers)}"
                )

    def _load(self):
        if not self.path.exists():
            raise ApiWorkbookError(f"API benchmark workbook not found: {self.path}")
        try:
            workbook = load_workbook(self.path, data_only=False)
            self._validate(workbook)
            return workbook
        except PermissionError as exc:
            raise ApiWorkbookError(
                "The API workbook is locked. Close it in Excel and retry."
            ) from exc
        except (OSError, InvalidFileException, ValueError) as exc:
            raise ApiWorkbookError(f"Could not open API workbook: {exc}") from exc

    def _safe_save(self, workbook) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temp_name = tempfile.mkstemp(
            prefix=f".{self.path.stem}.", suffix=".tmp.xlsx", dir=self.path.parent
        )
        os.close(descriptor)
        temp_path = Path(temp_name)
        try:
            workbook.save(temp_path)
            probe = load_workbook(temp_path, data_only=False)
            try:
                self._validate(probe)
            finally:
                probe.close()
            os.replace(temp_path, self.path)
        except PermissionError as exc:
            raise ApiWorkbookError(
                "Could not replace the API workbook. Close it in Excel and retry."
            ) from exc
        except Exception as exc:
            raise ApiWorkbookError(
                f"Temporary API workbook verification/save failed; the prior file was preserved: {exc}"
            ) from exc
        finally:
            temp_path.unlink(missing_ok=True)

    def prepare_run(self, plan: RunPlan, providers: tuple[ProviderConfig, ...]) -> None:
        workbook = self._load() if self.path.exists() else self._new_workbook()
        try:
            selected_provider_names = {task.provider for task in plan.tasks}
            providers = tuple(
                provider for provider in providers
                if provider.name in selected_provider_names
            )
            manifests = workbook[MANIFEST_SHEET]
            mh = _header_map(manifests)
            existing_row = None
            for row in range(2, manifests.max_row + 1):
                if manifests.cell(row, mh["Run ID"]).value == plan.run_id:
                    existing_row = row
                    break
            if existing_row is not None:
                stored_hash = str(
                    manifests.cell(existing_row, mh["Source Workbook SHA256"]).value or ""
                )
                stored_count = int(
                    manifests.cell(existing_row, mh["Planned Requests"]).value or 0
                )
                stored_providers = str(
                    manifests.cell(existing_row, mh["Providers JSON"]).value or ""
                )
                stored_queries = str(
                    manifests.cell(existing_row, mh["Selected Query IDs"]).value or ""
                )
                stored_languages = str(
                    manifests.cell(existing_row, mh["Languages"]).value or ""
                )
                stored_replicates = int(
                    manifests.cell(existing_row, mh["Replicates"]).value or 0
                )
                expected_providers = json.dumps(
                    [
                        {
                            "name": provider.name,
                            "model": provider.model,
                            "search_mode": provider.search_mode,
                            "base_url": provider.base_url,
                        }
                        for provider in providers
                    ],
                    ensure_ascii=False,
                    sort_keys=True,
                )
                if (
                    stored_hash != plan.source_workbook_sha256
                    or stored_count != plan.request_count
                    or stored_providers != expected_providers
                    or stored_queries
                    != "; ".join(sorted({task.query_id for task in plan.tasks}))
                    or stored_languages
                    != "; ".join(sorted({task.language for task in plan.tasks}))
                    or stored_replicates
                    != max((task.replicate for task in plan.tasks), default=1)
                ):
                    raise ApiWorkbookError(
                        "The existing run manifest does not match this plan; use its original source/config."
                    )
                return

            snapshots = workbook[SNAPSHOT_SHEET]
            for query in plan.query_snapshot:
                snapshots.append(
                    [
                        plan.run_id,
                        query.query_id,
                        query.topic,
                        query.english_query,
                        query.chinese_query,
                    ]
                )
            provider_json = json.dumps(
                [
                    {
                        "name": provider.name,
                        "model": provider.model,
                        "search_mode": provider.search_mode,
                        "base_url": provider.base_url,
                    }
                    for provider in providers
                ],
                ensure_ascii=False,
                sort_keys=True,
            )
            manifests.append(
                [
                    plan.run_id,
                    plan.profile,
                    _excel_value(plan.created_at),
                    plan.source_workbook,
                    plan.source_workbook_sha256,
                    provider_json,
                    "; ".join(sorted({task.language for task in plan.tasks})),
                    "; ".join(sorted({task.query_id for task in plan.tasks})),
                    max((task.replicate for task in plan.tasks), default=1),
                    plan.request_count,
                    0,
                    0,
                    0,
                    "planned",
                    _excel_value(datetime.now(timezone.utc)),
                ]
            )
            self._safe_save(workbook)
        finally:
            workbook.close()

    def _append_record(
        self, sheet_name: str, headers: list[str], values: dict[str, Any]
    ) -> None:
        workbook = self._load()
        try:
            sheet = workbook[sheet_name]
            sheet.append([_excel_value(values.get(header)) for header in headers])
            self._safe_save(workbook)
        finally:
            workbook.close()

    def append_attempt(self, record: AttemptRecord) -> None:
        values = {
            "Attempt ID": record.attempt_id,
            "Run ID": record.run_id,
            "Result ID": record.result_id,
            "Attempt Number": record.attempt_number,
            "Started At UTC": record.started_at,
            "Finished At UTC": record.finished_at,
            "Status": record.status,
            "Provider": record.provider,
            "Model": record.model,
            "Error Class": record.error_class,
            "Error Message": record.error_message,
            "Retryable": record.retryable,
            "Request Path": record.request_path,
            "Response Path": record.response_path,
        }
        self._append_record(ATTEMPTS_SHEET, ATTEMPT_HEADERS, values)

    def append_result(self, record: ResultRecord) -> None:
        if record.result_id in self.completed_result_ids(record.run_id):
            raise DuplicateResultError(
                f"Result already exists and was not overwritten: {record.result_id}"
            )
        values = {
            "Run ID": record.run_id,
            "Result ID": record.result_id,
            "Query ID": record.query_id,
            "Topic": record.topic,
            "Provider": record.provider,
            "Provider Code": record.provider_code,
            "Model": record.model,
            "Search Mode": record.search_mode,
            "Language": record.language,
            "Replicate": record.replicate,
            "Prompt": record.prompt,
            "Prompt SHA256": record.prompt_sha256,
            "Answer": record.answer,
            "Company Mentioned?": record.company_mentioned,
            "Position": record.position,
            "Competitors": record.competitors,
            "Citations": record.citations,
            "Citation Domains": record.citation_domains,
            "Review Status": record.review_status,
            "Started At UTC": record.started_at,
            "Completed At UTC": record.completed_at,
            "Latency MS": record.latency_ms,
            "Provider Request ID": record.provider_request_id,
            "Finish Reason": record.finish_reason,
            "Input Tokens": record.input_tokens,
            "Output Tokens": record.output_tokens,
            "Total Tokens": record.total_tokens,
            "Request Path": record.request_path,
            "Response Path": record.response_path,
            "Answer Path": record.answer_path,
            "Response SHA256": record.response_sha256,
        }
        self._append_record(RESULTS_SHEET, RESULT_HEADERS, values)

    def completed_result_ids(self, run_id: str) -> set[str]:
        if not self.path.exists():
            return set()
        workbook = self._load()
        try:
            sheet = workbook[RESULTS_SHEET]
            headers = _header_map(sheet)
            return {
                str(sheet.cell(row, headers["Result ID"]).value)
                for row in range(2, sheet.max_row + 1)
                if str(sheet.cell(row, headers["Run ID"]).value or "") == run_id
            }
        finally:
            workbook.close()

    def next_attempt_number(self, result_id: str) -> int:
        if not self.path.exists():
            return 1
        workbook = self._load()
        try:
            sheet = workbook[ATTEMPTS_SHEET]
            headers = _header_map(sheet)
            numbers = [
                int(sheet.cell(row, headers["Attempt Number"]).value or 0)
                for row in range(2, sheet.max_row + 1)
                if str(sheet.cell(row, headers["Result ID"]).value or "") == result_id
            ]
            return max(numbers, default=0) + 1
        finally:
            workbook.close()

    def uncertain_result_ids(self, run_id: str) -> set[str]:
        if not self.path.exists():
            return set()
        workbook = self._load()
        try:
            sheet = workbook[ATTEMPTS_SHEET]
            headers = _header_map(sheet)
            return {
                str(sheet.cell(row, headers["Result ID"]).value)
                for row in range(2, sheet.max_row + 1)
                if str(sheet.cell(row, headers["Run ID"]).value or "") == run_id
                and str(sheet.cell(row, headers["Status"]).value or "") == "uncertain"
            }
        finally:
            workbook.close()

    def selected_query_ids(self, run_id: str) -> set[str]:
        workbook = self._load()
        try:
            sheet = workbook[MANIFEST_SHEET]
            headers = _header_map(sheet)
            for row in range(2, sheet.max_row + 1):
                if str(sheet.cell(row, headers["Run ID"]).value or "") == run_id:
                    value = str(
                        sheet.cell(row, headers["Selected Query IDs"]).value or ""
                    )
                    return {part.strip() for part in value.split(";") if part.strip()}
            raise ApiWorkbookError(f"Run manifest not found: {run_id}")
        finally:
            workbook.close()

    def run_selection(self, run_id: str) -> dict[str, set[str]]:
        workbook = self._load()
        try:
            sheet = workbook[MANIFEST_SHEET]
            headers = _header_map(sheet)
            for row in range(2, sheet.max_row + 1):
                if str(sheet.cell(row, headers["Run ID"]).value or "") != run_id:
                    continue
                query_text = str(
                    sheet.cell(row, headers["Selected Query IDs"]).value or ""
                )
                language_text = str(sheet.cell(row, headers["Languages"]).value or "")
                provider_text = str(
                    sheet.cell(row, headers["Providers JSON"]).value or "[]"
                )
                try:
                    provider_rows = json.loads(provider_text)
                except json.JSONDecodeError as exc:
                    raise ApiWorkbookError(
                        f"Run {run_id} has malformed provider configuration."
                    ) from exc
                return {
                    "queries": {
                        part.strip() for part in query_text.split(";") if part.strip()
                    },
                    "languages": {
                        part.strip() for part in language_text.split(";") if part.strip()
                    },
                    "providers": {
                        str(item.get("name"))
                        for item in provider_rows
                        if isinstance(item, dict) and item.get("name")
                    },
                }
            raise ApiWorkbookError(f"Run manifest not found: {run_id}")
        finally:
            workbook.close()

    def update_manifest(self, run_id: str, status: str) -> dict[str, int | str]:
        workbook = self._load()
        try:
            results = workbook[RESULTS_SHEET]
            attempts = workbook[ATTEMPTS_SHEET]
            manifests = workbook[MANIFEST_SHEET]
            rh, ah, mh = _header_map(results), _header_map(attempts), _header_map(manifests)
            completed = sum(
                str(results.cell(row, rh["Run ID"]).value or "") == run_id
                for row in range(2, results.max_row + 1)
            )
            failed = 0
            uncertain = 0
            for row in range(2, attempts.max_row + 1):
                if str(attempts.cell(row, ah["Run ID"]).value or "") != run_id:
                    continue
                attempt_status = str(attempts.cell(row, ah["Status"]).value or "")
                failed += attempt_status == "failed"
                uncertain += attempt_status == "uncertain"
            manifest_row = next(
                (
                    row for row in range(2, manifests.max_row + 1)
                    if str(manifests.cell(row, mh["Run ID"]).value or "") == run_id
                ),
                None,
            )
            if manifest_row is None:
                raise ApiWorkbookError(f"Run manifest not found: {run_id}")
            manifests.cell(manifest_row, mh["Completed Results"]).value = completed
            manifests.cell(manifest_row, mh["Failed Attempts"]).value = failed
            manifests.cell(manifest_row, mh["Uncertain Attempts"]).value = uncertain
            manifests.cell(manifest_row, mh["Status"]).value = status
            manifests.cell(manifest_row, mh["Updated At UTC"]).value = _excel_value(
                datetime.now(timezone.utc)
            )
            self._safe_save(workbook)
            return {
                "run_id": run_id,
                "completed": completed,
                "failed_attempts": failed,
                "uncertain_attempts": uncertain,
                "status": status,
            }
        finally:
            workbook.close()

    def status(self, run_id: str) -> dict[str, int | str]:
        workbook = self._load()
        try:
            manifest = workbook[MANIFEST_SHEET]
            headers = _header_map(manifest)
            for row in range(2, manifest.max_row + 1):
                if str(manifest.cell(row, headers["Run ID"]).value or "") == run_id:
                    return {
                        "run_id": run_id,
                        "planned": int(manifest.cell(row, headers["Planned Requests"]).value or 0),
                        "completed": int(manifest.cell(row, headers["Completed Results"]).value or 0),
                        "failed_attempts": int(manifest.cell(row, headers["Failed Attempts"]).value or 0),
                        "uncertain_attempts": int(manifest.cell(row, headers["Uncertain Attempts"]).value or 0),
                        "status": str(manifest.cell(row, headers["Status"]).value or ""),
                    }
            raise ApiWorkbookError(f"Run manifest not found: {run_id}")
        finally:
            workbook.close()

    def list_runs(self) -> list[str]:
        if not self.path.exists():
            return []
        workbook = self._load()
        try:
            sheet = workbook[MANIFEST_SHEET]
            headers = _header_map(sheet)
            return [
                str(sheet.cell(row, headers["Run ID"]).value)
                for row in range(2, sheet.max_row + 1)
                if str(sheet.cell(row, headers["Run ID"]).value or "").strip()
            ]
        finally:
            workbook.close()

    def export_results_csv(self, run_id: str, destination: Path) -> int:
        workbook = self._load()
        try:
            sheet = workbook[RESULTS_SHEET]
            headers = _header_map(sheet)
            rows = [
                [sheet.cell(row, headers[header]).value for header in RESULT_HEADERS]
                for row in range(2, sheet.max_row + 1)
                if str(sheet.cell(row, headers["Run ID"]).value or "") == run_id
            ]
            destination.parent.mkdir(parents=True, exist_ok=True)
            descriptor, temp_name = tempfile.mkstemp(
                prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
            )
            temp_path = Path(temp_name)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8-sig", newline="") as handle:
                    writer = csv.writer(handle)
                    writer.writerow(RESULT_HEADERS)
                    writer.writerows(rows)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp_path, destination)
            finally:
                temp_path.unlink(missing_ok=True)
            return len(rows)
        finally:
            workbook.close()
