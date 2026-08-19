from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path

import pytest
from openpyxl import load_workbook

from api_benchmark.config import BenchmarkConfig, ProviderConfig
from api_benchmark.models import BenchmarkTask, ProviderResponse, QuerySnapshot, RunPlan
from api_benchmark.providers.base import Provider, ProviderError
from api_benchmark.runner import BenchmarkRunner
from api_benchmark.workbook import ApiWorkbook, ApiWorkbookError, DuplicateResultError


def make_config(tmp_path: Path) -> BenchmarkConfig:
    provider = ProviderConfig(
        name="Groq",
        enabled=True,
        model="test-model",
        api_key_env="TEST_KEY",
        base_url="https://example.invalid",
        search_mode="native",
        timeout_seconds=5,
        max_attempts=3,
        extra={},
    )
    return BenchmarkConfig(
        config_path=tmp_path / "config" / "api.toml",
        profile="test",
        source_workbook=tmp_path / "manual.xlsx",
        output_workbook=tmp_path / "api.xlsx",
        raw_dir=tmp_path / "raw",
        log_dir=tmp_path / "logs",
        providers=(provider,),
        languages=("EN",),
        replicates=1,
        max_requests=5,
        retry_base_seconds=0,
        retry_max_seconds=0,
        circuit_breaker_failures=5,
    )


def make_plan() -> RunPlan:
    query = QuerySnapshot("Q01", "Topic", "Prompt", "问题")
    task = BenchmarkTask(
        run_id="RUN",
        result_id="RUN-Q01-GRQ-EN",
        query_id="Q01",
        topic="Topic",
        provider="Groq",
        provider_code="GRQ",
        language="EN",
        prompt="Prompt",
    )
    return RunPlan(
        run_id="RUN",
        profile="test",
        created_at=datetime.now(timezone.utc),
        source_workbook="manual.xlsx",
        source_workbook_sha256="abc",
        query_snapshot=(query,),
        tasks=(task,),
    )


class FakeProvider(Provider):
    def __init__(self, config, failures=0, uncertain=False):
        super().__init__(config)
        self.failures = failures
        self.uncertain = uncertain
        self.calls = 0

    def request_payload(self, task):
        return {"model": self.config.model, "input": task.prompt}

    async def ask(self, task):
        self.calls += 1
        if self.calls <= self.failures:
            raise ProviderError(
                "temporary",
                "timeout" if self.uncertain else "server_error",
                retryable=True,
                uncertain_delivery=self.uncertain,
            )
        return ProviderResponse(
            provider="Groq",
            model="test-model",
            answer="EC International is listed. https://www.example.com/a",
            raw_response={
                "id": "response-1",
                "citations": ["https://www.example.com/a"],
                "usage": {"input_tokens": 2, "output_tokens": 8, "total_tokens": 10},
            },
            citations=("https://www.example.com/a",),
            usage={"input_tokens": 2, "output_tokens": 8, "total_tokens": 10},
            provider_request_id="response-1",
            finish_reason="completed",
        )


async def no_sleep(_):
    return None


def test_runner_writes_separate_readable_workbook_and_resumes(tmp_path):
    config = make_config(tmp_path)
    provider = FakeProvider(config.providers[0])
    runner = BenchmarkRunner(
        config, {"Groq": provider}, company_aliases=("EC International",), sleep=no_sleep
    )

    first = asyncio.run(runner.run(make_plan()))
    second = asyncio.run(runner.run(make_plan()))

    assert first["status"] == "completed"
    assert second["completed"] == 1
    assert provider.calls == 1
    workbook = load_workbook(config.output_workbook, data_only=False)
    try:
        assert workbook.sheetnames == [
            "00_Query_Snapshot", "01_Run_Manifest", "02_API_Results", "03_API_Attempts"
        ]
        results = workbook["02_API_Results"]
        headers = {cell.value: cell.column for cell in results[1]}
        assert results.cell(2, headers["Answer"]).value.startswith("EC International")
        assert results.cell(2, headers["Company Mentioned?"]).value == "Yes"
        assert results.cell(2, headers["Citation Domains"]).value == "example.com"
        assert results.cell(2, headers["Review Status"]).value == "pending"
    finally:
        workbook.close()


def test_retryable_failure_is_recorded_then_succeeds(tmp_path):
    config = make_config(tmp_path)
    provider = FakeProvider(config.providers[0], failures=1)
    runner = BenchmarkRunner(config, {"Groq": provider}, sleep=no_sleep)

    summary = asyncio.run(runner.run(make_plan()))

    assert summary["status"] == "completed"
    assert summary["failed_attempts"] == 1
    assert provider.calls == 2
    assert (config.raw_dir / "RUN" / "Groq" / "RUN-Q01-GRQ-EN-attempt-01-request.json").exists()
    assert (config.raw_dir / "RUN" / "Groq" / "RUN-Q01-GRQ-EN-attempt-02-answer.txt").exists()


def test_uncertain_timeout_is_not_retried(tmp_path):
    config = make_config(tmp_path)
    provider = FakeProvider(config.providers[0], failures=1, uncertain=True)
    runner = BenchmarkRunner(config, {"Groq": provider}, sleep=no_sleep)

    summary = asyncio.run(runner.run(make_plan()))

    assert summary["status"] == "partial"
    assert summary["uncertain_attempts"] == 1
    assert provider.calls == 1

    resumed_provider = FakeProvider(config.providers[0])
    resumed = BenchmarkRunner(config, {"Groq": resumed_provider}, sleep=no_sleep)
    second_summary = asyncio.run(resumed.run(make_plan()))

    assert second_summary["status"] == "partial"
    assert resumed_provider.calls == 0


def test_manifest_restores_pilot_selection(tmp_path):
    config = make_config(tmp_path)
    workbook = ApiWorkbook(config.output_workbook)
    workbook.prepare_run(make_plan(), config.providers)

    assert workbook.run_selection("RUN") == {
        "queries": {"Q01"},
        "languages": {"EN"},
        "providers": {"Groq"},
    }


def test_same_run_id_cannot_be_reused_for_different_queries(tmp_path):
    config = make_config(tmp_path)
    workbook = ApiWorkbook(config.output_workbook)
    original = make_plan()
    workbook.prepare_run(original, config.providers)
    changed_task = BenchmarkTask(
        **{
            **original.tasks[0].__dict__,
            "result_id": "RUN-Q02-GRQ-EN",
            "query_id": "Q02",
        }
    )
    changed = RunPlan(
        **{**original.__dict__, "tasks": (changed_task,)}
    )

    with pytest.raises(ApiWorkbookError, match="does not match"):
        workbook.prepare_run(changed, config.providers)
