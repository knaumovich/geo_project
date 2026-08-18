# GEO Data Collector

## Purpose

This local Streamlit tool supports a manual consumer-UI GEO visibility benchmark across ChatGPT, DeepSeek, and Perplexity. It determines the next response slot from the existing Excel workbook, presents the exact bilingual prompt, preserves the first pasted response and screenshot, performs deterministic company/domain checks, and writes reviewed results back to the correct EN or ZH columns.

The application does **not** automate, log in to, or query any AI website.

## Setup

From this project directory:

```bash
python -m venv .venv
source .venv/bin/activate        # macOS/Linux
# .venv\Scripts\activate         # Windows PowerShell
pip install -r requirements.txt
```

Copy the configuration template:

```bash
cp .env.example .env
```

Then run:

```bash
streamlit run app.py
```

## Configuration

Edit `.env` before collecting real responses:

```dotenv
TARGET_COMPANY=Your official company name
COMPANY_ALIASES="Short name
中文名称
Alternative spelling"
```

The official name is automatically included in mention detection. Alias matching is Unicode-normalized and case-insensitive. Leave neither field blank for real collection; the app visibly warns when no company is configured.

The app looks for the existing workbook in this order:

1. `data/GEO_Project_Working_Template.xlsx`
2. `GEO_Project_Working_Template.xlsx` in the project root (the location supplied with this repository)

To use another path, set `GEO_WORKBOOK_PATH` in `.env`. Relative paths are resolved from the project directory. The app never creates a replacement workbook when the configured file is missing.

## Workflow

```text
Open task
→ copy the exact prompt
→ run it manually in the specified AI platform
→ paste the first response
→ upload a screenshot
→ Analyze response
→ review/edit company mention, position, competitors, citations, and notes
→ Save & Next
```

`Analyze response` preserves the pasted UTF-8 response before parsing. `Save & Next` updates only the current language fields (plus the shared Date and Notes fields), then reloads progress from Excel. `Skip` changes only the current app session. `Mark Problem` writes an open item to `logs/problems.csv` and leaves the response incomplete.

Existing raw responses and screenshots are not replaced unless the explicit replacement checkbox is selected. Completed Excel answer slots are never overwritten through the normal workflow.

## Data locations

- Workbook: `data/GEO_Project_Working_Template.xlsx` or the existing project-root copy
- Raw responses: `raw_responses/GEO-Q01-CGPT-EN.txt`
- Screenshots: `screenshots/<Platform>/GEO-Q01-CGPT-EN.png`
- Application log: `logs/geo_monitor.log`
- Problem log: `logs/problems.csv`
- One pre-modification backup per app session: `backups/`

These research artifacts, logs, backups, and `.env` are ignored by Git by default.

## Recovery and data integrity

Excel is the only completion source of truth. After a restart, the app validates the workbook, checks every EN and ZH `Full Answer` cell, and selects the first incomplete slot in Q01–Q30 / ChatGPT–DeepSeek–Perplexity order. No separate progress database is used.

Workbook updates are saved to a temporary `.xlsx`, reopened and validated, then atomically replace the original. If the workbook is open/locked, malformed, or cannot be written, the app reports an actionable error and keeps the original file. Close the workbook in Excel before retrying a write.

## Tests

Tests create temporary workbooks and never write to the production workbook:

```bash
pytest -q
```
