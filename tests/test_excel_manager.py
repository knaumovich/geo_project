from __future__ import annotations

from datetime import date

import pytest
from openpyxl import load_workbook

from excel_manager import CompletedTaskError, ExcelManager, ResultUpdate


def _result(answer: str, screenshot: str = "") -> ResultUpdate:
    return ResultUpdate(
        company_mentioned="Yes",
        position="2",
        competitors="Deloitte; Accenture",
        citations="example.com; source.org",
        full_answer=answer,
        screenshot=screenshot,
        notes="Reviewed",
        collection_date=date(2026, 8, 14),
    )


def _headers(sheet):
    return {cell.value: cell.column for cell in sheet[1] if cell.value}


def test_saving_en_does_not_overwrite_zh_data(workbook_path):
    workbook = load_workbook(workbook_path)
    sheet = workbook["02_AI_Test_Results"]
    headers = _headers(sheet)
    row = 2
    zh_values = {
        "ZH Company Mentioned?": "No",
        "ZH Position": "N/A",
        "ZH Competitors": "Existing ZH competitor",
        "ZH Citations / Domains": "zh.example",
        "ZH Full Answer": "原始中文回答",
        "ZH Screenshot": "screenshots/ChatGPT/original.png",
    }
    for header, value in zh_values.items():
        sheet.cell(row, headers[header]).value = value
    workbook.save(workbook_path)
    workbook.close()

    manager = ExcelManager(workbook_path)
    task = manager.load_task_statuses()[0].task
    manager.update_task(task, _result("Exact English answer", "screenshots/ChatGPT/en.png"))

    reopened = load_workbook(workbook_path)
    sheet = reopened["02_AI_Test_Results"]
    headers = _headers(sheet)
    assert sheet.cell(row, headers["EN Full Answer"]).value == "Exact English answer"
    for header, expected in zh_values.items():
        assert sheet.cell(row, headers[header]).value == expected
    assert reopened["03_Competitor_Ranking"]["A1"].value == "Preserve me"
    assert reopened["03_Competitor_Ranking"]["A1"].fill.fgColor.rgb == "0000FF00"
    reopened.close()


def test_saving_zh_does_not_overwrite_en_data(workbook_path):
    manager = ExcelManager(workbook_path)
    en_task = manager.load_task_statuses()[0].task
    manager.update_task(en_task, _result("Original English"))
    zh_task = manager.load_task_statuses()[1].task
    manager.update_task(zh_task, _result("原始中文回答"))

    reopened = load_workbook(workbook_path)
    sheet = reopened["02_AI_Test_Results"]
    headers = _headers(sheet)
    assert sheet.cell(2, headers["EN Full Answer"]).value == "Original English"
    assert sheet.cell(2, headers["ZH Full Answer"]).value == "原始中文回答"
    assert reopened.sheetnames == [
        "01_Query_Bank",
        "02_AI_Test_Results",
        "03_Competitor_Ranking",
    ]
    reopened.close()

    assert manager.load_task_statuses()[0].completed is True
    assert manager.load_task_statuses()[1].completed is True


def test_completed_answer_is_not_overwritten(workbook_path):
    manager = ExcelManager(workbook_path)
    task = manager.load_task_statuses()[0].task
    manager.update_task(task, _result("Original"))
    with pytest.raises(CompletedTaskError):
        manager.update_task(task, _result("Replacement"))

    workbook = load_workbook(workbook_path)
    sheet = workbook["02_AI_Test_Results"]
    assert sheet["J2"].value == "Original"
    workbook.close()


def test_backup_is_readable(workbook_path, tmp_path):
    manager = ExcelManager(workbook_path)
    backup = manager.create_backup(tmp_path / "backups")
    copied = load_workbook(backup)
    assert "02_AI_Test_Results" in copied.sheetnames
    copied.close()
