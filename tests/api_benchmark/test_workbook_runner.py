from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest
from openpyxl import load_workbook

from normalization import CompetitorNormalizer

from api_benchmark.auto_review import review_existing_results
from api_benchmark.config import BenchmarkConfig, ProviderConfig
from api_benchmark.models import BenchmarkTask, ProviderResponse, QuerySnapshot, RunPlan
from api_benchmark.providers.base import Provider, ProviderError
from api_benchmark.runner import BenchmarkRunner
from api_benchmark.quality import run_api_quality_checks
from api_benchmark.review import AutomatedReviewEngine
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


class HttpFailureProvider(FakeProvider):
    async def ask(self, task):
        self.calls += 1
        raise ProviderError(
            "Provider HTTP 400: bad input",
            "invalid_request",
            retryable=False,
            status_code=400,
            response_body={"error": {"message": "bad input"}},
        )


class RankedFakeProvider(FakeProvider):
    async def ask(self, task):
        self.calls += 1
        return ProviderResponse(
            provider="Groq",
            model="test-model",
            answer="1. McKinsey\n2. EC International",
            raw_response={"id": "ranked-1"},
            provider_request_id="ranked-1",
            finish_reason="completed",
        )


class FirstSuccessThenRateLimited(FakeProvider):
    async def ask(self, task):
        if self.calls == 0:
            return await super().ask(task)
        self.calls += 1
        raise ProviderError(
            "Rate limit reached; try again in 16.62s",
            "rate_limit",
            retryable=True,
            status_code=429,
            retry_after_seconds=16.62,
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
        assert results.cell(2, headers["Review Status"]).value == "needs_review"
        assert results.cell(2, headers["Review Confidence"]).value == "low"
        assert results.cell(2, headers["Review Method"]).value == "deterministic-v1"
        review_path = results.cell(2, headers["Review Evidence Path"]).value
        assert review_path.endswith("attempt-01-review.json")
        assert (tmp_path / review_path).is_file()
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


def test_provider_retry_after_delay_is_honored(tmp_path):
    config = make_config(tmp_path)
    provider = FakeProvider(config.providers[0], failures=1)
    delays = []

    async def capture_sleep(delay):
        delays.append(delay)

    original_ask = provider.ask

    async def ask_with_retry_after(task):
        if provider.calls == 0:
            provider.calls += 1
            raise ProviderError(
                "Rate limit reached; try again in 16.62s",
                "rate_limit",
                retryable=True,
                status_code=429,
                retry_after_seconds=16.62,
            )
        provider.failures = 0
        return await original_ask(task)

    provider.ask = ask_with_retry_after
    runner = BenchmarkRunner(config, {"Groq": provider}, sleep=capture_sleep)

    summary = asyncio.run(runner.run(make_plan()))

    assert summary["status"] == "completed"
    assert delays == [16.62]


def test_progress_reports_every_task_when_circuit_breaker_skips_remaining(tmp_path):
    config = make_config(tmp_path)
    config = replace(
        config,
        providers=(replace(config.providers[0], max_attempts=1),),
        circuit_breaker_failures=1,
    )
    base = make_plan()
    tasks = tuple(
        BenchmarkTask(
            **{
                **base.tasks[0].__dict__,
                "result_id": f"RUN-Q{number:02d}-GRQ-EN",
                "query_id": f"Q{number:02d}",
            }
        )
        for number in range(1, 5)
    )
    plan = RunPlan(**{**base.__dict__, "tasks": tasks})
    provider = FirstSuccessThenRateLimited(config.providers[0])
    progress = []

    summary = asyncio.run(
        BenchmarkRunner(config, {"Groq": provider}, sleep=no_sleep).run(
            plan,
            progress=lambda result_id, current, total, outcome: progress.append(
                (current, total, outcome)
            ),
        )
    )

    assert summary["status"] == "partial"
    assert provider.calls == 2
    assert progress == [
        (1, 4, "saved"),
        (2, 4, "circuit_open_after_failure"),
        (3, 4, "circuit_open_skipped"),
        (4, 4, "circuit_open_skipped"),
    ]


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


def test_http_error_body_is_preserved_and_linked_from_attempt(tmp_path):
    config = make_config(tmp_path)
    provider = HttpFailureProvider(config.providers[0])
    runner = BenchmarkRunner(config, {"Groq": provider}, sleep=no_sleep)

    summary = asyncio.run(runner.run(make_plan()))

    assert summary["status"] == "partial"
    attempts = ApiWorkbook(config.output_workbook).attempt_rows("RUN")
    assert attempts[0]["Response Path"].endswith("attempt-01-error.json")
    error_path = config.config_path.parent.parent / attempts[0]["Response Path"]
    assert '"bad input"' in error_path.read_text(encoding="utf-8")


def test_review_update_preserves_answer_and_quality_passes(tmp_path):
    config = make_config(tmp_path)
    runner = BenchmarkRunner(
        config,
        {"Groq": FakeProvider(config.providers[0])},
        company_aliases=("EC International",),
        sleep=no_sleep,
    )
    asyncio.run(runner.run(make_plan()))
    workbook = ApiWorkbook(config.output_workbook)
    original_answer = workbook.result_rows("RUN")[0]["Answer"]

    workbook.update_result_review(
        "RUN",
        "RUN-Q01-GRQ-EN",
        company_mentioned="Yes",
        position="1",
        competitors="Example Rival",
        citations="https://www.example.com/a",
        citation_domains="example.com",
        notes="Reviewed manually",
    )

    row = workbook.result_rows("RUN")[0]
    assert row["Answer"] == original_answer
    assert row["Review Status"] == "reviewed"
    assert row["Review Notes"] == "Reviewed manually"
    assert workbook.review_progress("RUN") == {
        "collected": 1,
        "reviewed": 1,
        "human_reviewed": 1,
        "auto_reviewed": 0,
        "needs_review": 0,
        "pending": 0,
    }
    assert workbook.provider_progress("RUN") == {
        "Groq": {"planned": 1, "completed": 1, "failed_attempts": 0}
    }
    assert not [
        issue for issue in run_api_quality_checks(workbook, tmp_path, "RUN")
        if issue.severity == "error"
    ]
    answer_path = tmp_path / row["Answer Path"]
    answer_path.write_text("tampered", encoding="utf-8")
    assert "answer_mismatch" in {
        issue.code for issue in run_api_quality_checks(workbook, tmp_path, "RUN")
    }


def test_review_migrates_legacy_workbook_columns(tmp_path):
    config = make_config(tmp_path)
    runner = BenchmarkRunner(
        config, {"Groq": FakeProvider(config.providers[0])}, sleep=no_sleep
    )
    asyncio.run(runner.run(make_plan()))
    legacy = load_workbook(config.output_workbook)
    try:
        results = legacy["02_API_Results"]
        headers = {cell.value: cell.column for cell in results[1]}
        results.delete_cols(headers["Review Method"], 5)
        manifests = legacy["01_Run_Manifest"]
        manifest_headers = {cell.value: cell.column for cell in manifests[1]}
        manifests.delete_cols(manifest_headers["Task Matrix JSON"], 1)
        legacy.save(config.output_workbook)
    finally:
        legacy.close()

    workbook = ApiWorkbook(config.output_workbook)
    workbook.update_result_review(
        "RUN",
        "RUN-Q01-GRQ-EN",
        company_mentioned="No",
        position="N/A",
        competitors="",
        citations="",
        citation_domains="",
        notes="Migrated safely",
    )

    assert workbook.result_rows("RUN")[0]["Review Notes"] == "Migrated safely"
    migrated = load_workbook(config.output_workbook, read_only=True)
    try:
        migrated_headers = {
            cell.value for cell in migrated["02_API_Results"][1]
        }
        assert {
            "Review Method",
            "Review Confidence",
            "Review Evidence Path",
            "Review Notes",
            "Reviewed At UTC",
        }.issubset(migrated_headers)
    finally:
        migrated.close()


def test_quality_detects_missing_review_evidence(tmp_path):
    config = make_config(tmp_path)
    runner = BenchmarkRunner(
        config,
        {"Groq": FakeProvider(config.providers[0])},
        company_aliases=("EC International",),
        sleep=no_sleep,
    )
    asyncio.run(runner.run(make_plan()))
    workbook = ApiWorkbook(config.output_workbook)
    row = workbook.result_rows("RUN")[0]
    (tmp_path / row["Review Evidence Path"]).unlink()

    assert "missing_review_evidence" in {
        issue.code for issue in run_api_quality_checks(workbook, tmp_path, "RUN")
    }


def test_high_confidence_runner_result_is_auto_reviewed(tmp_path):
    config = make_config(tmp_path)
    normalizer = CompetitorNormalizer({"mckinsey": "McKinsey & Company"})
    engine = AutomatedReviewEngine(("EC International",), normalizer)
    runner = BenchmarkRunner(
        config,
        {"Groq": RankedFakeProvider(config.providers[0])},
        company_aliases=("EC International",),
        review_engine=engine,
        sleep=no_sleep,
    )

    asyncio.run(runner.run(make_plan()))

    workbook = ApiWorkbook(config.output_workbook)
    row = workbook.result_rows("RUN")[0]
    assert row["Review Status"] == "auto_reviewed"
    assert row["Review Confidence"] == "high"
    assert row["Position"] == "2"
    assert row["Competitors"] == "McKinsey & Company"
    assert workbook.review_progress("RUN")["auto_reviewed"] == 1
    assert not [
        issue
        for issue in run_api_quality_checks(workbook, tmp_path, "RUN")
        if issue.severity == "error"
    ]


def test_batch_auto_review_migrates_pending_result_without_api_call(tmp_path):
    config = make_config(tmp_path)
    provider = FakeProvider(config.providers[0])
    runner = BenchmarkRunner(
        config,
        {"Groq": provider},
        company_aliases=("EC International",),
        sleep=no_sleep,
    )
    asyncio.run(runner.run(make_plan()))
    ledger_file = load_workbook(config.output_workbook)
    try:
        sheet = ledger_file["02_API_Results"]
        headers = {cell.value: cell.column for cell in sheet[1]}
        for header in (
            "Review Method", "Review Confidence", "Review Evidence Path",
        ):
            sheet.cell(2, headers[header]).value = ""
        sheet.cell(2, headers["Review Status"]).value = "pending"
        review_path = config.raw_dir / "RUN" / "Groq" / (
            "RUN-Q01-GRQ-EN-attempt-01-review.json"
        )
        review_path.unlink()
        ledger_file.save(config.output_workbook)
    finally:
        ledger_file.close()

    summary = review_existing_results(
        config,
        ApiWorkbook(config.output_workbook),
        "RUN",
        AutomatedReviewEngine(
            ("EC International",),
            CompetitorNormalizer({"example rival": "Example Rival"}),
        ),
    )

    assert provider.calls == 1
    assert summary["automated_reviews_added"] == 1
    row = ApiWorkbook(config.output_workbook).result_rows("RUN")[0]
    assert row["Review Method"] == "deterministic-v1"
    assert row["Review Status"] == "needs_review"
    assert (tmp_path / row["Review Evidence Path"]).is_file()

    repeated = review_existing_results(
        config,
        ApiWorkbook(config.output_workbook),
        "RUN",
        AutomatedReviewEngine(("EC International",)),
    )
    assert repeated["automated_reviews_added"] == 0
    assert repeated["skipped_existing_reviews"] == 1


def test_batch_auto_review_rejects_unknown_run_id(tmp_path):
    config = make_config(tmp_path)
    ApiWorkbook(config.output_workbook).prepare_run(make_plan(), config.providers)

    with pytest.raises(ApiWorkbookError, match="Run manifest not found"):
        review_existing_results(
            config,
            ApiWorkbook(config.output_workbook),
            "MISSING",
            AutomatedReviewEngine(("EC International",)),
        )
