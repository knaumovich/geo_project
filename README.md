# GEO Data Collector

## Purpose

This local Streamlit tool supports a manual consumer-UI GEO visibility benchmark across ChatGPT, DeepSeek, and Perplexity. It determines the next response slot from the existing Excel workbook, presents the exact bilingual prompt, preserves the first pasted response, performs deterministic company/domain checks, and writes reviewed results back to the correct EN or ZH columns. Screenshots remain supported but are optional.

The manual collector does **not** automate or log in to any AI website. A separate,
explicitly confirmed API benchmark is also available for reproducible provider-API
experiments; its results never enter the manual-results worksheet.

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

The sidebar contains separate `Collector`, `Data quality`, and `API benchmark` views.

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

Optional safety and normalization settings:

```dotenv
BACKUP_RETENTION=10
COMPETITOR_ALIASES_PATH=config/competitor_aliases.csv
```

`BACKUP_RETENTION` keeps the newest verified workbook backups. It defaults to 10.

## Workflow

```text
Open task
→ copy the exact prompt
→ run it manually in the specified AI platform
→ paste the first response
→ optionally upload a screenshot
→ Analyze response
→ review/edit company mention, position, competitors, citations, and notes
→ Save & Next
```

`Analyze response` preserves the pasted UTF-8 response before parsing. `Save & Next` updates only the current language fields (plus the shared Date and Notes fields), then reloads progress from Excel. `Skip` changes only the current app session. `Mark Problem` writes an open item to `logs/problems.csv` and leaves the response incomplete.

Existing raw responses and screenshots are not replaced unless the explicit replacement checkbox is selected. Completed Excel answer slots are never overwritten through the normal workflow.

## Task navigation and recovery

The Collector sidebar can filter incomplete tasks by query, platform, and language. Select any incomplete task and click `Open selected task`, or use `Return to first incomplete` to resume workbook order. Completed slots are not offered for editing.

If response analysis succeeded but the workbook save did not, the next visit to that incomplete task shows the preserved raw-response file. Click `Load preserved response` to restore the exact UTF-8 text without pasting it again.

Before every save, the app compares the current workbook with the version seen when the task was opened. If the workbook changed elsewhere, the target row identity and empty Full Answer slot are revalidated. A response completed by another process is never overwritten.

## Competitor normalization

Optional deterministic mappings live in `config/competitor_aliases.csv`:

```csv
canonical_name,alias
Canonical Consulting Group,CCG
Canonical Consulting Group,Canonical Consulting
```

Matching is Unicode-normalized and case-insensitive. Unknown names are preserved unchanged. When a configured alias changes the reviewed text, the app previews the exact semicolon-separated value before save. The user can disable alias application for an individual response.

Do not add fuzzy or guessed mappings. Add only aliases that have been manually confirmed to represent the same company.

## Automated API benchmark

The API engine is deliberately isolated from the consumer-UI benchmark:

- source prompts are read from `01_Query_Bank` without rewriting or translation;
- API results go to `data/GEO_API_Benchmark.xlsx`, never `02_AI_Test_Results`;
- requests, raw provider responses, and answer text are preserved under
  `raw_api_responses/<run-id>/<provider>/`;
- the Excel run manifest and result rows provide restart/resume state;
- credentials are read only from environment variables and are redacted from artifacts;
- SDK retries are disabled; the runner records and controls its own bounded retries;
- ambiguous timeouts are not retried automatically, including after restart.

The default `free-tier` profile lives in `config/api_benchmark.toml`. Review the
model names, search modes, output-token limits, and paths before the first live run.
It uses:

- Groq `openai/gpt-oss-120b`, with web search off;
- Gemini `gemini-2.5-flash`, with Google Search grounding on;
- Zhipu AI `glm-4.7-flash`, with web search off and thinking disabled.

The no-search defaults for Groq and Zhipu avoid silently invoking separately metered
search tools. Gemini Search is subject to the current Google free-tier quota. Free
quotas and model availability can change, so verify the provider consoles before a
large run. To opt into Groq search, change its model to `groq/compound` or
`groq/compound-mini` and set `search_mode = "native"`. Zhipu search can be enabled by
setting its `search_mode = "native"`.

Groq retired the earlier `llama-3.3-70b-versatile` default on August 16, 2026;
`openai/gpt-oss-120b` is its documented production replacement. Gemini enforces
regional availability based on the network making the request. A location error is
non-retryable: run Gemini from a supported network or omit it with `--providers`.

Provider references: [Groq models](https://console.groq.com/docs/models),
[Groq web search](https://console.groq.com/docs/tool-use/built-in-tools/web-search),
[Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing),
[Gemini Google Search](https://ai.google.dev/gemini-api/docs/google-search), and
[Zhipu GLM-4.7-Flash](https://docs.bigmodel.cn/cn/guide/models/free/glm-4.7-flash).

Add only the keys for providers you intend to select:

```dotenv
GROQ_API_KEY=...
GEMINI_API_KEY=...
ZHIPUAI_API_KEY=...
```

`TARGET_COMPANY`/`COMPANY_ALIASES` must also be configured. The live runner refuses
to start without them because otherwise every automatic mention flag would be wrong.

### Safe pilot sequence

All planning and preflight commands are free of provider requests. First inspect a
three-call Q01 English canary:

```bash
python -m api_benchmark.cli plan --queries Q01 --languages EN
python -m api_benchmark.cli preflight --queries Q01 --languages EN
```

After checking the exact prompts, models, search modes, key presence, and expected
count, explicitly authorize the three API calls:

```bash
python -m api_benchmark.cli run --confirm --queries Q01 --languages EN
```

Then run the Q01–Q05 bilingual pilot (30 calls):

```bash
python -m api_benchmark.cli plan --queries Q01,Q02,Q03,Q04,Q05
python -m api_benchmark.cli run --confirm --queries Q01,Q02,Q03,Q04,Q05
```

Omit the filters only after validating the pilot; the full default plan is 180 calls:

```bash
python -m api_benchmark.cli plan
python -m api_benchmark.cli run --confirm
```

Inspect, resume, and export a run using the run ID printed by `plan`/`run` and stored
in the manifest:

```bash
python -m api_benchmark.cli status --run-id <run-id>
python -m api_benchmark.cli resume --run-id <run-id> --confirm
python -m api_benchmark.cli export --run-id <run-id> --output exports/<run-id>.csv
```

If an attempt has an ambiguous timeout, normal resume leaves it quarantined. After
checking the provider dashboard and deciding that a duplicate call is acceptable,
release it explicitly:

```bash
python -m api_benchmark.cli resume --run-id <run-id> --confirm --retry-uncertain
```

You can restrict a canary to one provider or language with, for example,
`--providers Groq`, `--providers Gemini`, `--providers "Zhipu AI"`, or
`--languages ZH`. Separate multiple provider names with commas and quote the value
when it contains `Zhipu AI`. Provider and query selections are stored in the manifest
and restored automatically by `resume`.

## Data quality

Choose `Data quality` in the sidebar for a read-only report. Checks include:

- Excel answers missing preserved raw files;
- Excel/raw-response mismatches;
- missing dates or invalid reviewed values;
- company-mention and position conflicts;
- malformed citation-domain entries;
- duplicate competitor names;
- staged raw responses for incomplete slots;
- Query Bank/result-row topic differences;
- unexpected raw-response filenames;
- completed tasks that still have open problem records.

Filter the report by severity, platform, and language, or download it as CSV. This view never writes to Excel or changes artifacts. Screenshots are not required by the quality checks.

## Data locations

- Workbook: `data/GEO_Project_Working_Template.xlsx` or the existing project-root copy
- Raw responses: `raw_responses/GEO-Q01-CGPT-EN.txt`
- Screenshots: `screenshots/<Platform>/GEO-Q01-CGPT-EN.png`
- Application log: `logs/geo_monitor.log`
- Problem log: `logs/problems.csv`
- One verified pre-modification backup per app session: `backups/`
- Competitor alias configuration: `config/competitor_aliases.csv`
- API benchmark configuration: `config/api_benchmark.toml`
- API benchmark workbook: `data/GEO_API_Benchmark.xlsx`
- Raw API evidence: `raw_api_responses/<run-id>/<provider>/`
- API runner log: `logs/api_runs/api_benchmark.log`

These research artifacts, logs, backups, and `.env` are ignored by Git by default.

## Recovery and data integrity

Excel is the only completion source of truth. After a restart, the app validates the workbook, checks every EN and ZH `Full Answer` cell, and selects the first incomplete slot in Q01–Q30 / ChatGPT–DeepSeek–Perplexity order. No separate progress database is used.

Workbook updates are saved to a temporary `.xlsx`, reopened and validated, then atomically replace the original. If the workbook is open/locked, malformed, or cannot be written, the app reports an actionable error and keeps the original file. Backups are hash-checked, reopened, and pruned according to `BACKUP_RETENTION`. Close the workbook in Excel before retrying a write.

## Tests

Tests create temporary workbooks and never write to the production workbook:

```bash
pytest -q
```

Provider tests use mocked responses. The test suite never makes a metered or live API
request.

## Current API benchmark limitations

- API answers are a separate experimental condition and are not identical to the
  consumer web interfaces used in the manual benchmark.
- Execution is intentionally sequential in version 0.2 for predictable spend and
  simple recovery.
- Competitors and company position remain pending manual review; the runner does not
  invent or heuristically rank them.
- The Streamlit API view plans and monitors runs. Live execution stays in the CLI so
  a browser refresh cannot interrupt or duplicate a long run.
