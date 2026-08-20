from __future__ import annotations

from pathlib import Path
from dataclasses import replace

import pytest
from openpyxl import load_workbook

from api_benchmark.config import BenchmarkConfig, ProviderConfig
from api_benchmark.planner import (
    PlanningError,
    build_clone_incomplete_plan,
    build_run_plan,
)
from api_benchmark.workbook import ApiWorkbook


def make_config(tmp_path: Path, workbook_path: Path, max_requests: int = 180):
    providers = tuple(
        ProviderConfig(
            name=name,
            enabled=True,
            model=f"{name}-model",
            api_key_env=f"{name.upper()}_KEY",
            base_url="https://example.invalid",
            search_mode="native" if name == "Gemini" else "none",
            timeout_seconds=10,
            max_attempts=3,
            extra={},
        )
        for name in ("Groq", "Gemini", "Zhipu AI")
    )
    return BenchmarkConfig(
        config_path=tmp_path / "config" / "api.toml",
        profile="free-tier",
        source_workbook=workbook_path,
        output_workbook=tmp_path / "api.xlsx",
        raw_dir=tmp_path / "raw",
        log_dir=tmp_path / "logs",
        providers=providers,
        languages=("EN", "ZH"),
        replicates=1,
        max_requests=max_requests,
        retry_base_seconds=0,
        retry_max_seconds=0,
        circuit_breaker_failures=5,
    )


def test_full_plan_has_180_tasks_in_expected_order(tmp_path, workbook_path):
    plan = build_run_plan(make_config(tmp_path, workbook_path), run_id="RUN")

    assert plan.request_count == 180
    assert [
        (task.query_id, task.provider, task.language)
        for task in plan.tasks[:6]
    ] == [
        ("Q01", "Groq", "EN"),
        ("Q01", "Groq", "ZH"),
        ("Q01", "Gemini", "EN"),
        ("Q01", "Gemini", "ZH"),
        ("Q01", "Zhipu AI", "EN"),
        ("Q01", "Zhipu AI", "ZH"),
    ]
    assert plan.tasks[0].prompt == "English prompt 1"
    assert plan.tasks[1].prompt == "中文问题 1"


def test_pilot_query_filter_creates_six_tasks(tmp_path, workbook_path):
    plan = build_run_plan(
        make_config(tmp_path, workbook_path), run_id="RUN", query_ids={"Q05"}
    )

    assert plan.request_count == 6
    assert {task.query_id for task in plan.tasks} == {"Q05"}


def test_canary_filters_to_three_english_provider_calls(tmp_path, workbook_path):
    plan = build_run_plan(
        make_config(tmp_path, workbook_path),
        run_id="RUN",
        query_ids={"Q01"},
        languages={"EN"},
    )

    assert plan.request_count == 3
    assert {task.provider for task in plan.tasks} == {
        "Groq", "Gemini", "Zhipu AI"
    }
    assert {task.language for task in plan.tasks} == {"EN"}


def test_provider_filter_preserves_configured_order(tmp_path, workbook_path):
    plan = build_run_plan(
        make_config(tmp_path, workbook_path),
        run_id="RUN",
        query_ids={"Q01"},
        provider_names={"Zhipu AI", "Groq"},
        languages={"ZH"},
    )

    assert [(task.provider, task.language) for task in plan.tasks] == [
        ("Groq", "ZH"), ("Zhipu AI", "ZH")
    ]


def test_unknown_query_and_request_ceiling_are_rejected(tmp_path, workbook_path):
    config = make_config(tmp_path, workbook_path, max_requests=5)
    with pytest.raises(PlanningError, match="Unknown query"):
        build_run_plan(config, run_id="RUN", query_ids={"Q99"})
    with pytest.raises(PlanningError, match="above max_requests"):
        build_run_plan(config, run_id="RUN", query_ids={"Q01"})


def test_clone_incomplete_omits_successful_task(tmp_path, workbook_path):
    config = make_config(tmp_path, workbook_path)
    source = build_run_plan(
        config, run_id="SOURCE", query_ids={"Q01"}, languages={"EN"}
    )
    ledger = ApiWorkbook(config.output_workbook)
    ledger.prepare_run(source, config.providers)
    workbook = load_workbook(config.output_workbook)
    try:
        sheet = workbook["02_API_Results"]
        headers = {cell.value: cell.column for cell in sheet[1]}
        row = sheet.max_row + 1
        successful = next(task for task in source.tasks if task.provider == "Zhipu AI")
        values = {
            "Run ID": "SOURCE",
            "Result ID": successful.result_id,
            "Query ID": successful.query_id,
            "Provider": successful.provider,
            "Language": successful.language,
            "Replicate": successful.replicate,
        }
        for header, value in values.items():
            sheet.cell(row, headers[header]).value = value
        workbook.save(config.output_workbook)
    finally:
        workbook.close()

    clone = build_clone_incomplete_plan(
        config, ledger, "SOURCE", "CLONE"
    )

    assert clone.request_count == 2
    assert {task.provider for task in clone.tasks} == {"Groq", "Gemini"}
    assert all(task.run_id == "CLONE" for task in clone.tasks)

    without_gemini = replace(
        config,
        providers=tuple(
            provider for provider in config.providers if provider.name != "Gemini"
        ),
    )
    limited_clone = build_clone_incomplete_plan(
        without_gemini, ledger, "SOURCE", "CLONE-WITH-DISABLED"
    )
    assert [task.provider for task in limited_clone.tasks] == ["Groq"]
