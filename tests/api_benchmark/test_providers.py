from __future__ import annotations

import asyncio

import pytest

from api_benchmark.config import ProviderConfig
from api_benchmark.models import BenchmarkTask
from api_benchmark.providers import GeminiProvider, GroqProvider, ZhipuAIProvider
from api_benchmark.providers.base import ProviderError


def provider_config(name: str, search_mode: str = "none", model: str = "model-test", **extra):
    return ProviderConfig(
        name=name,
        enabled=True,
        model=model,
        api_key_env="TEST_KEY",
        base_url="https://example.invalid/v1",
        search_mode=search_mode,
        timeout_seconds=10,
        max_attempts=3,
        extra=extra,
    )


def task(provider: str) -> BenchmarkTask:
    return BenchmarkTask(
        run_id="RUN",
        result_id=f"RUN-Q01-{provider}-EN",
        query_id="Q01",
        topic="Topic",
        provider=provider,
        provider_code="X",
        language="EN",
        prompt="Do not rewrite me",
    )


class FakeResponse:
    def __init__(self, raw, status_code=200, headers=None):
        self.raw = raw
        self.status_code = status_code
        self.headers = headers or {}

    def json(self):
        return self.raw


class FakeAsyncClient:
    def __init__(self, raw, status_code=200, headers=None):
        self.response = FakeResponse(raw, status_code, headers)
        self.calls = []

    async def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response

    async def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


def test_groq_preserves_prompt_and_parses_compound_search_results(monkeypatch):
    monkeypatch.setenv("TEST_KEY", "secret")
    client = FakeAsyncClient(
        {
            "id": "g1",
            "model": "groq/compound-mini",
            "choices": [{
                "message": {
                    "content": "Groq answer",
                    "executed_tools": [{
                        "type": "search",
                        "search_results": [{"url": "https://www.groq-source.test/a"}],
                    }],
                },
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 4, "completion_tokens": 7},
        }
    )
    provider = GroqProvider(
        provider_config("Groq", "native", "groq/compound-mini", max_output_tokens=100),
        client=client,
    )

    result = asyncio.run(provider.ask(task("Groq")))

    url, kwargs = client.calls[0]
    assert url.endswith("/chat/completions")
    assert kwargs["json"]["messages"] == [{"role": "user", "content": "Do not rewrite me"}]
    assert set(kwargs["json"]) == {"model", "messages", "stream", "max_tokens"}
    assert kwargs["headers"]["Authorization"] == "Bearer secret"
    assert result.answer == "Groq answer"
    assert result.citations == ("https://www.groq-source.test/a",)
    assert result.search_results == ({"url": "https://www.groq-source.test/a"},)


def test_groq_rejects_native_search_on_plain_model():
    with pytest.raises(ProviderError, match="requires model"):
        GroqProvider(
            provider_config("Groq", "native", "llama-3.3-70b-versatile"),
            client=FakeAsyncClient({}),
        )


def test_gemini_uses_interactions_api_and_google_search(monkeypatch):
    monkeypatch.setenv("TEST_KEY", "gem-key")
    client = FakeAsyncClient(
        {
            "id": "interaction-1",
            "model": "gemini-2.5-flash",
            "status": "completed",
            "outputs": [
                {
                    "type": "google_search_result",
                    "results": [{"url": "https://gemini-source.test/x", "title": "X"}],
                },
                {
                    "type": "model_output",
                    "content": [{
                        "type": "output_text",
                        "text": "Gemini answer",
                        "annotations": [{"url": "https://gemini-source.test/x"}],
                    }],
                },
            ],
            "usage": {"input_tokens": 5, "output_tokens": 8},
        }
    )
    provider = GeminiProvider(
        provider_config("Gemini", "native", "gemini-2.5-flash", max_output_tokens=200),
        client=client,
    )

    result = asyncio.run(provider.ask(task("Gemini")))

    url, kwargs = client.calls[0]
    assert url.endswith("/interactions")
    assert kwargs["json"]["input"] == "Do not rewrite me"
    assert kwargs["json"]["store"] is False
    assert kwargs["json"]["tools"] == [{"type": "google_search"}]
    assert kwargs["headers"]["x-goog-api-key"] == "gem-key"
    assert result.answer == "Gemini answer"
    assert result.citations == ("https://gemini-source.test/x",)
    assert result.search_results[0]["title"] == "X"


def test_zhipu_preserves_prompt_and_native_search_is_opt_in(monkeypatch):
    monkeypatch.setenv("TEST_KEY", "zhipu-key")
    client = FakeAsyncClient(
        {
            "id": "z1",
            "model": "glm-4.7-flash",
            "choices": [{"message": {"content": "智谱回答"}, "finish_reason": "stop"}],
            "web_search": [{"link": "https://zhipu-source.test/y"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 5},
        }
    )
    provider = ZhipuAIProvider(
        provider_config(
            "Zhipu AI",
            "native",
            "glm-4.7-flash",
            thinking="disabled",
            search_engine="search_std",
        ),
        client=client,
    )

    result = asyncio.run(provider.ask(task("Zhipu AI")))

    _, kwargs = client.calls[0]
    assert kwargs["json"]["messages"] == [{"role": "user", "content": "Do not rewrite me"}]
    assert kwargs["json"]["tools"] == [{
        "type": "web_search",
        "web_search": {
            "enable": True,
            "search_result": True,
            "search_engine": "search_std",
        },
    }]
    assert result.answer == "智谱回答"
    assert result.citations == ("https://zhipu-source.test/y",)

    no_search = ZhipuAIProvider(
        provider_config("Zhipu AI", "none", "glm-4.7-flash"), client=client
    )
    assert "tools" not in no_search.request_payload(task("Zhipu AI"))


def test_http_quota_error_is_classified_as_non_retryable_billing():
    client = FakeAsyncClient(
        {"error": {"message": "insufficient_quota: add credit"}}, status_code=429
    )
    provider = GeminiProvider(provider_config("Gemini"), client=client)

    with pytest.raises(ProviderError) as caught:
        asyncio.run(provider.ask(task("Gemini")))

    assert caught.value.error_class == "billing"
    assert caught.value.retryable is False


def test_groq_tpm_limit_with_billing_url_remains_retryable_rate_limit():
    client = FakeAsyncClient(
        {
            "error": {
                "message": (
                    "Rate limit reached for model `openai/gpt-oss-120b` on tokens "
                    "per minute. Please try again in 16.62s. Need more tokens? "
                    "Upgrade at https://console.groq.com/settings/billing"
                ),
                "type": "tokens",
                "code": "rate_limit_exceeded",
            }
        },
        status_code=429,
    )
    provider = GroqProvider(
        provider_config("Groq", model="openai/gpt-oss-120b"), client=client
    )

    with pytest.raises(ProviderError) as caught:
        asyncio.run(provider.ask(task("Groq")))

    assert caught.value.error_class == "rate_limit"
    assert caught.value.retryable is True
    assert caught.value.retry_after_seconds == 16.62


def test_retry_after_header_is_preserved_for_rate_limit():
    client = FakeAsyncClient(
        {"error": {"message": "Rate limit reached"}},
        status_code=429,
        headers={"retry-after": "12.5"},
    )
    provider = GroqProvider(
        provider_config("Groq", model="openai/gpt-oss-120b"), client=client
    )

    with pytest.raises(ProviderError) as caught:
        asyncio.run(provider.ask(task("Groq")))

    assert caught.value.retry_after_seconds == 12.5


@pytest.mark.parametrize(
    ("status", "payload", "error_class"),
    [
        (
            404,
            {"error": {"message": "The model `old-model` does not exist or you do not have access", "code": "model_not_found"}},
            "model_unavailable",
        ),
        (
            400,
            {"error": {"message": "This API is not available in your current location"}},
            "location_restricted",
        ),
    ],
)
def test_actionable_configuration_errors_are_not_retried(status, payload, error_class):
    provider = GeminiProvider(
        provider_config("Gemini"), client=FakeAsyncClient(payload, status_code=status)
    )

    with pytest.raises(ProviderError) as caught:
        asyncio.run(provider.ask(task("Gemini")))

    assert caught.value.error_class == error_class
    assert caught.value.retryable is False
    assert caught.value.response_body == payload


def test_non_generation_connectivity_checks(monkeypatch):
    monkeypatch.setenv("TEST_KEY", "secret")
    groq = GroqProvider(
        provider_config("Groq", model="openai/gpt-oss-120b"),
        client=FakeAsyncClient({"data": [{"id": "openai/gpt-oss-120b"}]}),
    )
    gemini = GeminiProvider(
        provider_config("Gemini", model="gemini-2.5-flash"),
        client=FakeAsyncClient({"name": "models/gemini-2.5-flash"}),
    )
    zhipu = ZhipuAIProvider(
        provider_config("Zhipu AI", model="glm-4.7-flash"),
        client=FakeAsyncClient({"usage": {"prompt_tokens": 2}}),
    )

    assert asyncio.run(groq.check_connectivity()).status == "ready"
    assert asyncio.run(gemini.check_connectivity()).status == "ready"
    assert asyncio.run(zhipu.check_connectivity()).status == "ready"
    assert groq.client.calls[0][0].endswith("/models")
    assert gemini.client.calls[0][0].endswith("/models/gemini-2.5-flash")
    assert zhipu.client.calls[0][0].endswith("/tokenizer")
