from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

from excel_manager import QUERY_HEADERS, RESULT_HEADERS
from task_manager import PLATFORM_CODE_TO_NAME


@pytest.fixture
def workbook_path(tmp_path: Path) -> Path:
    path = tmp_path / "GEO_Project_Working_Template.xlsx"
    workbook = Workbook()
    query_sheet = workbook.active
    query_sheet.title = "01_Query_Bank"
    result_sheet = workbook.create_sheet("02_AI_Test_Results")
    extra_sheet = workbook.create_sheet("03_Competitor_Ranking")

    query_sheet.append(QUERY_HEADERS)
    result_sheet.append(RESULT_HEADERS)
    extra_sheet["A1"] = "Preserve me"
    extra_sheet["A1"].fill = PatternFill("solid", fgColor="00FF00")

    for number in range(1, 31):
        query_id = f"Q{number:02d}"
        query_sheet.append(
            [
                query_id,
                f"Topic {number}",
                f"English prompt {number}",
                f"中文问题 {number}",
            ]
        )
        for code, platform in PLATFORM_CODE_TO_NAME.items():
            result_sheet.append(
                [
                    f"GEO-{query_id}-{code}",
                    query_id,
                    f"Topic {number}",
                    platform,
                    *([None] * (len(RESULT_HEADERS) - 4)),
                ]
            )

    query_sheet["A2"].font = Font(bold=True)
    workbook.save(path)
    workbook.close()
    return path
