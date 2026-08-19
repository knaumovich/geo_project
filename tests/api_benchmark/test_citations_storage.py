from __future__ import annotations

import json
from pathlib import Path

import pytest

from api_benchmark.citations import domains_from_urls, extract_citation_urls
from api_benchmark.models import BenchmarkTask
from api_benchmark.storage import ArtifactExistsError, ArtifactStore, redact_secrets


def task() -> BenchmarkTask:
    return BenchmarkTask(
        run_id="RUN",
        result_id="RUN-Q01-GRQ-EN",
        query_id="Q01",
        topic="Topic",
        provider="Groq",
        provider_code="GRQ",
        language="EN",
        prompt="Exact prompt",
    )


def test_structured_and_visible_citations_are_deduplicated():
    raw = {
        "citations": ["https://www.example.com/a"],
        "output": [
            {"content": [{"annotations": [{"url": "https://source.test/x"}]}]}
        ],
    }
    urls = extract_citation_urls(
        raw, "See https://www.example.com/a and https://third.example.org/test)."
    )

    assert urls == [
        "https://www.example.com/a",
        "https://source.test/x",
        "https://third.example.org/test",
    ]
    assert domains_from_urls(urls) == [
        "example.com", "source.test", "third.example.org"
    ]


def test_artifacts_are_redacted_utf8_and_write_once(tmp_path: Path):
    store = ArtifactStore(tmp_path)
    path = store.write_json(
        task(),
        "request",
        1,
        {"authorization": "Bearer secret", "input_tokens": 12, "prompt": "中文"},
    )
    payload = json.loads(path.read_text(encoding="utf-8"))

    assert payload["authorization"] == "[REDACTED]"
    assert payload["input_tokens"] == 12
    assert payload["prompt"] == "中文"
    with pytest.raises(ArtifactExistsError):
        store.write_json(task(), "request", 1, {"prompt": "changed"})


def test_recursive_redaction_does_not_redact_usage_tokens():
    assert redact_secrets(
        {"headers": {"x-api-key": "abc"}, "usage": {"total_tokens": 5}}
    ) == {"headers": {"x-api-key": "[REDACTED]"}, "usage": {"total_tokens": 5}}
