from __future__ import annotations

from dataclasses import replace
from datetime import date

from excel_manager import ExcelManager, ResultUpdate
from quality_checks import run_quality_checks
from task_manager import next_incomplete_task
from utils import append_problem, preserve_raw_response


def _complete_first(workbook_path, raw_dir):
    manager = ExcelManager(workbook_path)
    task = next_incomplete_task(manager.load_task_statuses())
    answer = "Exact preserved response"
    preserve_raw_response(task, answer, raw_dir)
    manager.update_task(
        task,
        ResultUpdate(
            company_mentioned="Yes",
            position="1",
            competitors="Deloitte; McKinsey",
            citations="example.com",
            full_answer=answer,
            screenshot="",
            notes="",
            collection_date=date(2026, 8, 18),
        ),
    )
    return manager, task


def test_clean_completed_record_has_no_quality_issues(workbook_path, tmp_path):
    raw_dir = tmp_path / "raw"
    manager, _ = _complete_first(workbook_path, raw_dir)
    issues = run_quality_checks(manager.load_response_records(), raw_dir, tmp_path / "problems.csv")
    assert issues == []


def test_detects_raw_mismatch_and_field_inconsistencies(workbook_path, tmp_path):
    raw_dir = tmp_path / "raw"
    manager, task = _complete_first(workbook_path, raw_dir)
    records = manager.load_response_records()
    first = records[0]
    records[0] = replace(
        first,
        company_mentioned="No",
        position="2",
        citations="https://example.com/path",
        competitors="Deloitte; deloitte",
        collection_date=None,
    )
    (raw_dir / f"{task.key}.txt").write_text("Different", encoding="utf-8")
    issues = run_quality_checks(records, raw_dir, tmp_path / "problems.csv")
    codes = {issue.code for issue in issues if issue.task_key == task.key}
    assert {
        "raw_response_mismatch",
        "date_missing",
        "mention_position_conflict",
        "citation_domain_invalid",
        "competitor_duplicate",
    }.issubset(codes)


def test_staged_raw_response_is_reported_for_incomplete_slot(workbook_path, tmp_path):
    manager = ExcelManager(workbook_path)
    task = next_incomplete_task(manager.load_task_statuses())
    raw_dir = tmp_path / "raw"
    preserve_raw_response(task, "Staged but not in Excel", raw_dir)
    issues = run_quality_checks(manager.load_response_records(), raw_dir, tmp_path / "problems.csv")
    assert [(issue.code, issue.task_key) for issue in issues] == [
        ("staged_raw_response", task.key)
    ]


def test_completed_task_with_open_problem_is_reported(workbook_path, tmp_path):
    raw_dir = tmp_path / "raw"
    manager, task = _complete_first(workbook_path, raw_dir)
    append_problem(tmp_path, task, "Previously unavailable")
    issues = run_quality_checks(
        manager.load_response_records(), raw_dir, tmp_path / "problems.csv"
    )
    assert any(issue.code == "completed_with_open_problem" for issue in issues)


def test_unexpected_raw_filename_is_reported(workbook_path, tmp_path):
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    (raw_dir / "unknown.txt").write_text("orphan", encoding="utf-8")
    issues = run_quality_checks(
        ExcelManager(workbook_path).load_response_records(),
        raw_dir,
        tmp_path / "problems.csv",
    )
    assert any(issue.code == "unexpected_raw_file" for issue in issues)
