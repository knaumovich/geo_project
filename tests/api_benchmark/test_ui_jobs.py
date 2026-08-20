from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from api_benchmark.config import BenchmarkConfig, ProviderConfig
from api_benchmark.models import BenchmarkTask, QuerySnapshot, RunPlan
from api_benchmark.ui_jobs import (
    UiJob,
    UiJobError,
    clone_arguments,
    connectivity_arguments,
    job_state_path,
    load_ui_job,
    provider_limit_violations,
    resume_arguments,
    review_arguments,
    run_arguments,
    start_ui_job,
    tail_job_log,
    unique_run_id,
    write_ui_job,
)
from api_benchmark.ui_worker import _validated_command


def make_config(tmp_path: Path, limit: int = 2) -> BenchmarkConfig:
    provider = ProviderConfig(
        name="Groq",
        enabled=True,
        model="test-model",
        api_key_env="TEST_KEY",
        base_url="https://example.invalid",
        search_mode="none",
        timeout_seconds=5,
        max_attempts=2,
        extra={"max_requests_per_run": limit},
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
        max_requests=10,
        retry_base_seconds=0,
        retry_max_seconds=0,
        circuit_breaker_failures=2,
    )


def make_plan(count: int) -> RunPlan:
    tasks = tuple(
        BenchmarkTask(
            run_id="RUN",
            result_id=f"RUN-Q{index:02d}-GRQ-EN",
            query_id=f"Q{index:02d}",
            topic="Topic",
            provider="Groq",
            provider_code="GRQ",
            language="EN",
            prompt=f"Prompt {index}",
        )
        for index in range(1, count + 1)
    )
    return RunPlan(
        run_id="RUN",
        profile="test",
        created_at=datetime.now(timezone.utc),
        source_workbook="manual.xlsx",
        source_workbook_sha256="abc",
        query_snapshot=(QuerySnapshot("Q01", "Topic", "Prompt", "问题"),),
        tasks=tasks,
    )


def test_ui_command_builders_use_argument_lists():
    assert run_arguments(
        "RUN", ["Q01"], ["Groq"], ["EN"], allow_over_limit=True
    ) == (
        "run", "--confirm", "--run-id", "RUN", "--queries", "Q01",
        "--providers", "Groq", "--languages", "EN", "--allow-over-limit",
    )
    assert connectivity_arguments(["Q01"], ["Groq"], ["EN"])[0:2] == (
        "preflight", "--check-connectivity"
    )
    assert resume_arguments("RUN", retry_uncertain=True)[-1] == "--retry-uncertain"
    assert clone_arguments("OLD", "NEW")[0:5] == (
        "clone-failed", "--from-run", "OLD", "--new-run-id", "NEW"
    )
    assert review_arguments("RUN") == ("review-auto", "--run-id", "RUN")


def test_provider_limit_violations_are_explicit(tmp_path):
    assert provider_limit_violations(make_config(tmp_path, limit=1), make_plan(2)) == (
        "Groq: 2 planned, limit 1",
    )


def test_unique_run_id_does_not_reuse_existing_id(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "api_benchmark.ui_jobs.create_run_id", lambda profile: "STAMP-test"
    )
    assert unique_run_id(make_config(tmp_path), []) == "STAMP-test"
    assert unique_run_id(
        make_config(tmp_path), ["STAMP-test", "STAMP-test-2"]
    ) == "STAMP-test-3"


def test_job_state_round_trip_and_log_tail(tmp_path):
    config = make_config(tmp_path)
    path = job_state_path(config)
    log = tmp_path / "job.log"
    log.write_text("one\ntwo\nthree\n", encoding="utf-8")
    job = UiJob(
        job_id="JOB",
        action="review",
        run_id="RUN",
        pid=123,
        status="completed",
        started_at_utc="now",
        command=("python", "-m", "api_benchmark.cli"),
        log_path=str(log),
        exit_code=0,
    )
    write_ui_job(path, job)

    assert load_ui_job(config) == job
    assert tail_job_log(job, max_lines=2) == "two\nthree"


def test_malformed_job_state_is_actionable(tmp_path):
    config = make_config(tmp_path)
    path = job_state_path(config)
    path.parent.mkdir(parents=True)
    path.write_text("not json", encoding="utf-8")

    with pytest.raises(UiJobError, match="malformed"):
        load_ui_job(config)


def test_start_job_uses_detached_worker_without_shell(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    captured = {}

    class Process:
        pid = 43210

    def fake_popen(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return Process()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    job = start_ui_job(
        config,
        action="review",
        run_id="RUN",
        cli_arguments=review_arguments("RUN"),
    )

    assert job.status == "running"
    assert job.pid == 43210
    assert "api_benchmark.ui_worker" in captured["command"]
    assert "shell" not in captured["kwargs"]
    assert captured["kwargs"].get("start_new_session") is True
    saved = load_ui_job(config)
    assert saved == job
    assert saved.command[1:3] == ("-m", "api_benchmark.cli")


def test_active_job_blocks_a_second_process(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    active = UiJob(
        job_id="JOB",
        action="run",
        run_id="RUN",
        pid=123,
        status="running",
        started_at_utc="now",
        command=(sys.executable, "-m", "api_benchmark.cli", "run"),
        log_path=str(tmp_path / "job.log"),
    )
    write_ui_job(job_state_path(config), active)
    monkeypatch.setattr("api_benchmark.ui_jobs._pid_alive", lambda job: True)

    with pytest.raises(UiJobError, match="already running"):
        start_ui_job(
            config,
            action="review",
            run_id="RUN",
            cli_arguments=review_arguments("RUN"),
        )


def test_action_cannot_launch_an_unapproved_subcommand(tmp_path):
    with pytest.raises(UiJobError, match="requires the review-auto command"):
        start_ui_job(
            make_config(tmp_path),
            action="review",
            run_id="RUN",
            cli_arguments=("export", "--run-id", "RUN"),
        )


def test_worker_rejects_non_cli_commands():
    with pytest.raises(UiJobError, match="only the API benchmark CLI"):
        _validated_command(json.dumps([sys.executable, "-c", "print('unsafe')"]))

    valid = [
        sys.executable,
        "-m",
        "api_benchmark.cli",
        "--config",
        "/tmp/config.toml",
        "review-auto",
        "--run-id",
        "RUN",
    ]
    assert _validated_command(json.dumps(valid)) == valid
