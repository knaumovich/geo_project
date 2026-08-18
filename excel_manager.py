"""Validated, workbook-preserving access to the GEO Excel template."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from quality_checks import ResponseRecord
from task_manager import (
    LANGUAGE_ORDER,
    PLATFORM_CODE_TO_NAME,
    PLATFORM_ORDER,
    GeoTask,
    TaskStatus,
)


LOGGER = logging.getLogger("geo_monitor")
QUERY_SHEET = "01_Query_Bank"
RESULTS_SHEET = "02_AI_Test_Results"
QUERY_HEADERS = ["Query ID", "Topic", "English Query", "Chinese Query"]
RESULT_HEADERS = [
    "Test ID",
    "Query ID",
    "Topic",
    "Platform",
    "Date",
    "EN Company Mentioned?",
    "EN Position",
    "EN Competitors",
    "EN Citations / Domains",
    "EN Full Answer",
    "EN Screenshot",
    "ZH Company Mentioned?",
    "ZH Position",
    "ZH Competitors",
    "ZH Citations / Domains",
    "ZH Full Answer",
    "ZH Screenshot",
    "Notes",
]
EXPECTED_QUERY_IDS = tuple(f"Q{number:02d}" for number in range(1, 31))
PLATFORM_NAME_TO_CODE = {name: code for code, name in PLATFORM_CODE_TO_NAME.items()}


class WorkbookError(RuntimeError):
    pass


class WorkbookValidationError(WorkbookError):
    pass


class WorkbookWriteError(WorkbookError):
    pass


class CompletedTaskError(WorkbookWriteError):
    pass


@dataclass(frozen=True)
class WorkbookFingerprint:
    sha256: str
    size: int
    modified_ns: int


@dataclass(frozen=True)
class ResultUpdate:
    company_mentioned: str
    position: str
    competitors: str
    citations: str
    full_answer: str
    screenshot: str
    notes: str
    collection_date: date


def _is_populated(value: object) -> bool:
    return value is not None and str(value).strip() != ""


class ExcelManager:
    def __init__(self, workbook_path: Path):
        self.workbook_path = Path(workbook_path)

    def _load(self):
        if not self.workbook_path.exists():
            raise WorkbookError(
                "Workbook not found. Place GEO_Project_Working_Template.xlsx in "
                f"{self.workbook_path.parent} or set GEO_WORKBOOK_PATH in .env."
            )
        try:
            return load_workbook(self.workbook_path, data_only=False)
        except PermissionError as exc:
            raise WorkbookError(
                "The workbook cannot be opened. Close it in Excel and try again."
            ) from exc
        except (BadZipFile, InvalidFileException, OSError, ValueError) as exc:
            raise WorkbookError(
                f"The workbook at {self.workbook_path} is unreadable or malformed: {exc}"
            ) from exc

    def fingerprint(self) -> WorkbookFingerprint:
        """Return a content-aware workbook version marker for conflict detection."""
        if not self.workbook_path.exists():
            raise WorkbookError(f"Workbook not found: {self.workbook_path}")
        try:
            stat = self.workbook_path.stat()
            digest = hashlib.sha256(self.workbook_path.read_bytes()).hexdigest()
        except (PermissionError, OSError) as exc:
            raise WorkbookError(f"Could not fingerprint the workbook: {exc}") from exc
        return WorkbookFingerprint(digest, stat.st_size, stat.st_mtime_ns)

    @staticmethod
    def _header_map(worksheet) -> dict[str, int]:
        return {
            str(cell.value).strip(): cell.column
            for cell in worksheet[1]
            if cell.value is not None and str(cell.value).strip()
        }

    def _validate_loaded(self, workbook) -> None:
        missing_sheets = [
            name for name in (QUERY_SHEET, RESULTS_SHEET) if name not in workbook.sheetnames
        ]
        if missing_sheets:
            raise WorkbookValidationError(
                "Workbook is missing required worksheet(s): " + ", ".join(missing_sheets)
            )

        query_sheet = workbook[QUERY_SHEET]
        results_sheet = workbook[RESULTS_SHEET]
        query_headers = self._header_map(query_sheet)
        result_headers = self._header_map(results_sheet)
        missing_query_headers = [h for h in QUERY_HEADERS if h not in query_headers]
        missing_result_headers = [h for h in RESULT_HEADERS if h not in result_headers]
        if missing_query_headers or missing_result_headers:
            details = []
            if missing_query_headers:
                details.append(f"{QUERY_SHEET}: {', '.join(missing_query_headers)}")
            if missing_result_headers:
                details.append(f"{RESULTS_SHEET}: {', '.join(missing_result_headers)}")
            raise WorkbookValidationError("Missing required columns — " + " | ".join(details))

        query_rows: dict[str, int] = {}
        for row in range(2, query_sheet.max_row + 1):
            query_id = query_sheet.cell(row, query_headers["Query ID"]).value
            if not _is_populated(query_id):
                continue
            query_id = str(query_id).strip()
            if query_id in query_rows:
                raise WorkbookValidationError(f"Duplicate Query ID: {query_id}")
            query_rows[query_id] = row
            for header in QUERY_HEADERS[1:]:
                if not _is_populated(query_sheet.cell(row, query_headers[header]).value):
                    raise WorkbookValidationError(
                        f"{QUERY_SHEET} row {row} has no value for {header}."
                    )
        if set(query_rows) != set(EXPECTED_QUERY_IDS):
            missing = sorted(set(EXPECTED_QUERY_IDS) - set(query_rows))
            unexpected = sorted(set(query_rows) - set(EXPECTED_QUERY_IDS))
            raise WorkbookValidationError(
                f"Expected Query IDs Q01-Q30. Missing: {missing or 'none'}; "
                f"unexpected: {unexpected or 'none'}."
            )

        expected_test_ids = {
            f"GEO-{query_id}-{code}"
            for query_id in EXPECTED_QUERY_IDS
            for code in PLATFORM_CODE_TO_NAME
        }
        result_rows: dict[str, int] = {}
        for row in range(2, results_sheet.max_row + 1):
            test_id_value = results_sheet.cell(row, result_headers["Test ID"]).value
            if not _is_populated(test_id_value):
                continue
            test_id = str(test_id_value).strip()
            if test_id in result_rows:
                raise WorkbookValidationError(f"Duplicate Test ID: {test_id}")
            result_rows[test_id] = row
            match = re.fullmatch(r"GEO-(Q\d{2})-(CGPT|DS|PPX)", test_id)
            if not match:
                raise WorkbookValidationError(f"Invalid Test ID format at row {row}: {test_id}")
            expected_query, platform_code = match.groups()
            actual_query = str(
                results_sheet.cell(row, result_headers["Query ID"]).value or ""
            ).strip()
            actual_platform = str(
                results_sheet.cell(row, result_headers["Platform"]).value or ""
            ).strip()
            if actual_query != expected_query:
                raise WorkbookValidationError(
                    f"{test_id} maps to Query ID {actual_query!r}, expected {expected_query!r}."
                )
            expected_platform = PLATFORM_CODE_TO_NAME[platform_code]
            if actual_platform != expected_platform:
                raise WorkbookValidationError(
                    f"{test_id} maps to platform {actual_platform!r}, "
                    f"expected {expected_platform!r}."
                )
        if set(result_rows) != expected_test_ids:
            missing = sorted(expected_test_ids - set(result_rows))
            unexpected = sorted(set(result_rows) - expected_test_ids)
            raise WorkbookValidationError(
                f"Expected 90 GEO test rows. Missing: {missing or 'none'}; "
                f"unexpected: {unexpected or 'none'}."
            )

    def validate(self) -> None:
        workbook = self._load()
        try:
            self._validate_loaded(workbook)
        finally:
            workbook.close()
        LOGGER.info("Workbook loaded and validated: %s", self.workbook_path)

    def load_task_statuses(self) -> list[TaskStatus]:
        workbook = self._load()
        try:
            self._validate_loaded(workbook)
            query_sheet = workbook[QUERY_SHEET]
            results_sheet = workbook[RESULTS_SHEET]
            qh = self._header_map(query_sheet)
            rh = self._header_map(results_sheet)

            queries: dict[str, dict[str, str]] = {}
            for row in range(2, query_sheet.max_row + 1):
                query_id = query_sheet.cell(row, qh["Query ID"]).value
                if not _is_populated(query_id):
                    continue
                query_id = str(query_id).strip()
                queries[query_id] = {
                    "topic": str(query_sheet.cell(row, qh["Topic"]).value),
                    "EN": str(query_sheet.cell(row, qh["English Query"]).value),
                    "ZH": str(query_sheet.cell(row, qh["Chinese Query"]).value),
                }

            result_by_key: dict[tuple[str, str], tuple[int, str, str, str]] = {}
            for row in range(2, results_sheet.max_row + 1):
                test_id = results_sheet.cell(row, rh["Test ID"]).value
                if not _is_populated(test_id):
                    continue
                query_id = str(results_sheet.cell(row, rh["Query ID"]).value).strip()
                platform = str(results_sheet.cell(row, rh["Platform"]).value).strip()
                notes = str(results_sheet.cell(row, rh["Notes"]).value or "")
                result_by_key[(query_id, platform)] = (row, str(test_id).strip(), notes, query_id)

            statuses: list[TaskStatus] = []
            for query_id in EXPECTED_QUERY_IDS:
                for platform in PLATFORM_ORDER:
                    row, test_id, notes, _ = result_by_key[(query_id, platform)]
                    for language in LANGUAGE_ORDER:
                        answer_header = f"{language} Full Answer"
                        answer = results_sheet.cell(row, rh[answer_header]).value
                        task = GeoTask(
                            test_id=test_id,
                            query_id=query_id,
                            topic=queries[query_id]["topic"],
                            platform=platform,
                            language=language,
                            prompt=queries[query_id][language],
                            excel_row=row,
                        )
                        statuses.append(
                            TaskStatus(task=task, completed=_is_populated(answer), existing_notes=notes)
                        )
            return statuses
        finally:
            workbook.close()

    def load_response_records(self) -> list[ResponseRecord]:
        """Load all 180 response slots for read-only quality inspection."""
        workbook = self._load()
        try:
            self._validate_loaded(workbook)
            query_sheet = workbook[QUERY_SHEET]
            results_sheet = workbook[RESULTS_SHEET]
            qh = self._header_map(query_sheet)
            rh = self._header_map(results_sheet)

            queries: dict[str, dict[str, str]] = {}
            for row in range(2, query_sheet.max_row + 1):
                query_id_value = query_sheet.cell(row, qh["Query ID"]).value
                if not _is_populated(query_id_value):
                    continue
                query_id = str(query_id_value).strip()
                queries[query_id] = {
                    "topic": str(query_sheet.cell(row, qh["Topic"]).value or ""),
                    "EN": str(query_sheet.cell(row, qh["English Query"]).value or ""),
                    "ZH": str(query_sheet.cell(row, qh["Chinese Query"]).value or ""),
                }

            result_rows: dict[tuple[str, str], int] = {}
            for row in range(2, results_sheet.max_row + 1):
                test_id = results_sheet.cell(row, rh["Test ID"]).value
                if not _is_populated(test_id):
                    continue
                query_id = str(results_sheet.cell(row, rh["Query ID"]).value).strip()
                platform = str(results_sheet.cell(row, rh["Platform"]).value).strip()
                result_rows[(query_id, platform)] = row

            records: list[ResponseRecord] = []
            for query_id in EXPECTED_QUERY_IDS:
                for platform in PLATFORM_ORDER:
                    row = result_rows[(query_id, platform)]
                    test_id = str(results_sheet.cell(row, rh["Test ID"]).value).strip()
                    result_topic = str(results_sheet.cell(row, rh["Topic"]).value or "")
                    notes = str(results_sheet.cell(row, rh["Notes"]).value or "")
                    collection_date = results_sheet.cell(row, rh["Date"]).value
                    for language in LANGUAGE_ORDER:
                        task = GeoTask(
                            test_id=test_id,
                            query_id=query_id,
                            topic=queries[query_id]["topic"],
                            platform=platform,
                            language=language,
                            prompt=queries[query_id][language],
                            excel_row=row,
                        )
                        records.append(
                            ResponseRecord(
                                task=task,
                                result_topic=result_topic,
                                collection_date=collection_date,
                                company_mentioned=str(
                                    results_sheet.cell(
                                        row, rh[f"{language} Company Mentioned?"]
                                    ).value
                                    or ""
                                ).strip(),
                                position=str(
                                    results_sheet.cell(row, rh[f"{language} Position"]).value
                                    or ""
                                ).strip(),
                                competitors=str(
                                    results_sheet.cell(row, rh[f"{language} Competitors"]).value
                                    or ""
                                ),
                                citations=str(
                                    results_sheet.cell(
                                        row, rh[f"{language} Citations / Domains"]
                                    ).value
                                    or ""
                                ),
                                full_answer=str(
                                    results_sheet.cell(row, rh[f"{language} Full Answer"]).value
                                    or ""
                                ),
                                screenshot=str(
                                    results_sheet.cell(row, rh[f"{language} Screenshot"]).value
                                    or ""
                                ),
                                notes=notes,
                            )
                        )
            return records
        finally:
            workbook.close()

    def create_backup(self, backups_dir: Path, retention: int = 10) -> Path:
        if retention < 1:
            raise WorkbookWriteError("Backup retention must be at least 1.")
        backups_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S-%f")
        destination = backups_dir / f"{self.workbook_path.stem}-{timestamp}.xlsx"
        try:
            source_digest = hashlib.sha256(self.workbook_path.read_bytes()).hexdigest()
            shutil.copy2(self.workbook_path, destination)
            if hashlib.sha256(destination.read_bytes()).hexdigest() != source_digest:
                destination.unlink(missing_ok=True)
                raise WorkbookWriteError("Workbook backup verification failed.")
            probe = load_workbook(destination, data_only=False)
            try:
                self._validate_loaded(probe)
            finally:
                probe.close()
        except (PermissionError, OSError) as exc:
            raise WorkbookWriteError(f"Could not create workbook backup: {exc}") from exc

        candidates = sorted(
            backups_dir.glob(f"{self.workbook_path.stem}-*.xlsx"),
            key=lambda path: path.name,
            reverse=True,
        )
        for stale_backup in candidates[retention:]:
            try:
                stale_backup.unlink()
                LOGGER.info("Pruned old workbook backup: %s", stale_backup)
            except OSError as exc:
                LOGGER.warning("Could not prune old backup %s: %s", stale_backup, exc)
        return destination

    def update_task(
        self,
        task: GeoTask,
        update: ResultUpdate,
        expected_fingerprint: WorkbookFingerprint | None = None,
    ) -> None:
        if not update.full_answer:
            raise WorkbookWriteError("The full response is empty and was not saved.")
        if update.company_mentioned not in {"Yes", "No"}:
            raise WorkbookWriteError("Company mentioned must be Yes or No.")

        current_fingerprint = self.fingerprint()
        changed_since_open = (
            expected_fingerprint is not None and current_fingerprint != expected_fingerprint
        )
        workbook = self._load()
        temp_path: Path | None = None
        try:
            self._validate_loaded(workbook)
            sheet = workbook[RESULTS_SHEET]
            headers = self._header_map(sheet)
            row = task.excel_row
            actual_test_id = str(sheet.cell(row, headers["Test ID"]).value or "").strip()
            actual_query_id = str(sheet.cell(row, headers["Query ID"]).value or "").strip()
            actual_platform = str(sheet.cell(row, headers["Platform"]).value or "").strip()
            if (actual_test_id, actual_query_id, actual_platform) != (
                task.test_id,
                task.query_id,
                task.platform,
            ):
                raise WorkbookWriteError(
                    "Workbook row identity changed since the task was loaded; reload the app."
                )

            full_answer_header = f"{task.language} Full Answer"
            if _is_populated(sheet.cell(row, headers[full_answer_header]).value):
                raise CompletedTaskError(
                    f"{task.key} already has a Full Answer. It was not overwritten."
                )

            if changed_since_open:
                LOGGER.warning(
                    "Workbook changed after task open; row identity and empty target slot "
                    "were revalidated for %s before save.",
                    task.key,
                )

            values = {
                "Date": update.collection_date,
                f"{task.language} Company Mentioned?": update.company_mentioned,
                f"{task.language} Position": update.position,
                f"{task.language} Competitors": update.competitors,
                f"{task.language} Citations / Domains": update.citations,
                full_answer_header: update.full_answer,
                f"{task.language} Screenshot": update.screenshot,
                "Notes": update.notes,
            }
            for header, value in values.items():
                sheet.cell(row, headers[header]).value = value

            descriptor, temp_name = tempfile.mkstemp(
                prefix=f".{self.workbook_path.stem}.",
                suffix=".tmp.xlsx",
                dir=self.workbook_path.parent,
            )
            os.close(descriptor)
            temp_path = Path(temp_name)
            workbook.save(temp_path)
            workbook.close()

            try:
                probe = load_workbook(temp_path, data_only=False)
                try:
                    self._validate_loaded(probe)
                finally:
                    probe.close()
            except Exception as exc:
                raise WorkbookWriteError(
                    f"Temporary workbook verification failed; original was preserved: {exc}"
                ) from exc

            latest_fingerprint = self.fingerprint()
            if latest_fingerprint != current_fingerprint:
                raise WorkbookWriteError(
                    "The workbook changed again while this response was being saved. "
                    "The original and the external changes were preserved; reload and retry."
                )

            try:
                os.replace(temp_path, self.workbook_path)
                temp_path = None
            except PermissionError as exc:
                raise WorkbookWriteError(
                    "Could not replace the workbook. Close it in Excel and try again."
                ) from exc
            except OSError as exc:
                raise WorkbookWriteError(f"Could not save the workbook: {exc}") from exc
        except (WorkbookError, WorkbookWriteError):
            raise
        except PermissionError as exc:
            raise WorkbookWriteError(
                "The workbook appears to be locked. Close it in Excel and try again."
            ) from exc
        except OSError as exc:
            raise WorkbookWriteError(f"Could not write the workbook: {exc}") from exc
        finally:
            try:
                workbook.close()
            except Exception:
                pass
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

        LOGGER.info("Response saved to workbook: %s", task.key)
