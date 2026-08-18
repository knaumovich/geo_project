from __future__ import annotations

from datetime import date

from excel_manager import ExcelManager, ResultUpdate
from task_manager import next_incomplete_task


def _update(answer: str) -> ResultUpdate:
    return ResultUpdate(
        company_mentioned="No",
        position="N/A",
        competitors="",
        citations="",
        full_answer=answer,
        screenshot="",
        notes="",
        collection_date=date(2026, 8, 14),
    )


def test_q01_chatgpt_en_is_first(workbook_path):
    statuses = ExcelManager(workbook_path).load_task_statuses()
    task = next_incomplete_task(statuses)
    assert task is not None
    assert task.key == "GEO-Q01-CGPT-EN"
    assert task.prompt == "English prompt 1"


def test_after_en_completion_q01_chatgpt_zh_is_next(workbook_path):
    manager = ExcelManager(workbook_path)
    first = next_incomplete_task(manager.load_task_statuses())
    manager.update_task(first, _update("First English answer"))

    next_task = next_incomplete_task(manager.load_task_statuses())
    assert next_task is not None
    assert next_task.key == "GEO-Q01-CGPT-ZH"
    assert next_task.prompt == "中文问题 1"


def test_completed_rows_are_skipped(workbook_path):
    manager = ExcelManager(workbook_path)
    for _ in range(4):
        task = next_incomplete_task(manager.load_task_statuses())
        manager.update_task(task, _update(f"Answer for {task.key}"))

    next_task = next_incomplete_task(manager.load_task_statuses())
    assert next_task is not None
    assert next_task.key == "GEO-Q01-PPX-EN"


def test_partially_completed_row_selects_missing_language(workbook_path):
    manager = ExcelManager(workbook_path)
    first = next_incomplete_task(manager.load_task_statuses())
    manager.update_task(first, _update("English only"))

    statuses = manager.load_task_statuses()
    first_row = [s for s in statuses if s.task.test_id == "GEO-Q01-CGPT"]
    assert [status.completed for status in first_row] == [True, False]
    assert next_incomplete_task(statuses).language == "ZH"


def test_skip_exclusion_does_not_complete_task(workbook_path):
    manager = ExcelManager(workbook_path)
    statuses = manager.load_task_statuses()
    first = next_incomplete_task(statuses)
    second = next_incomplete_task(statuses, {first.key})
    assert second.key == "GEO-Q01-CGPT-ZH"
    assert next_incomplete_task(manager.load_task_statuses()).key == first.key
