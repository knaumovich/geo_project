from __future__ import annotations

from dataclasses import replace

import pytest

from api_benchmark.cli import _enforce_provider_limits
from api_benchmark.config import BenchmarkConfig, BenchmarkConfigError, ProviderConfig
from api_benchmark.diagnostics import diagnose_attempts
from api_benchmark.planner import build_run_plan



def make_config(tmp_path, workbook_path):
    providers = tuple(
        ProviderConfig(
            name=name,
            enabled=True,
            model=f"{name}-model",
            api_key_env=f"{name.upper()}_KEY",
            base_url="https://example.invalid",
            search_mode="none",
            timeout_seconds=10,
            max_attempts=3,
            extra={},
        )
        for name in ("Groq", "Gemini", "Zhipu AI")
    )
    return BenchmarkConfig(
        config_path=tmp_path / "config" / "api.toml",
        profile="test",
        source_workbook=workbook_path,
        output_workbook=tmp_path / "api.xlsx",
        raw_dir=tmp_path / "raw",
        log_dir=tmp_path / "logs",
        providers=providers,
        languages=("EN", "ZH"),
        replicates=1,
        max_requests=180,
        retry_base_seconds=0,
        retry_max_seconds=0,
        circuit_breaker_failures=5,
    )


def test_diagnostics_upgrade_legacy_error_classification():
    rows = [
        {
            "Result ID": "RUN-Q01-GRQ-EN",
            "Attempt Number": 1,
            "Provider": "Groq",
            "Model": "retired-model",
            "Status": "failed",
            "Error Class": "invalid_request",
            "Error Message": "The model `retired-model` does not exist or you do not have access",
            "Retryable": False,
        }
    ]

    result = diagnose_attempts(rows)[0]

    assert result["error_class"] == "model_unavailable"
    assert "available" in result["recommended_action"]


def test_diagnostics_correct_legacy_groq_billing_misclassification():
    rows = [
        {
            "Result ID": "RUN-Q01-GRQ-ZH",
            "Attempt Number": 1,
            "Provider": "Groq",
            "Model": "openai/gpt-oss-120b",
            "Status": "failed",
            "Error Class": "billing",
            "Error Message": (
                "Provider HTTP 429: Rate limit reached. Please try again in 16.62s. "
                "Upgrade at https://console.groq.com/settings/billing"
            ),
            "Retryable": False,
        }
    ]

    result = diagnose_attempts(rows)[0]

    assert result["error_class"] == "rate_limit"
    assert result["retryable"] is True
    assert "Wait" in result["recommended_action"]


def test_provider_request_ceiling_requires_explicit_override(tmp_path, workbook_path):
    config = make_config(tmp_path, workbook_path)
    limited = replace(
        config.providers[0],
        extra={**config.providers[0].extra, "max_requests_per_run": 1},
    )
    config = replace(config, providers=(limited, *config.providers[1:]))
    plan = build_run_plan(config, run_id="RUN", query_ids={"Q01"})

    with pytest.raises(BenchmarkConfigError, match="ceiling exceeded"):
        _enforce_provider_limits(config, plan, allow_over_limit=False)

    _enforce_provider_limits(config, plan, allow_over_limit=True)
