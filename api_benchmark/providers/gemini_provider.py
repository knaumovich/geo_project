"""Google Gemini Interactions API adapter with Google Search grounding."""

from __future__ import annotations

from typing import Any

import httpx

from ..citations import extract_citation_urls
from ..config import ProviderConfig
from ..models import BenchmarkTask, ConnectivityResult, ProviderResponse
from .base import (
    Provider,
    ProviderError,
    classify_exception,
    connectivity_failure,
    get_json,
    post_json,
)


def _gemini_answer(raw: dict[str, Any]) -> str:
    direct = raw.get("output_text")
    if direct:
        return str(direct)
    parts: list[str] = []
    for output in raw.get("outputs", raw.get("output", [])) or []:
        if not isinstance(output, dict) or output.get("type") not in {None, "model_output"}:
            continue
        content = output.get("content") or output.get("text")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("text"):
                    parts.append(str(item["text"]))
    answer = "".join(parts)
    if not answer:
        raise ProviderError("Gemini response contains an empty answer.", "empty_response", False)
    return answer


class GeminiProvider(Provider):
    def __init__(self, config: ProviderConfig, client: Any | None = None):
        super().__init__(config, client or httpx.AsyncClient(timeout=config.timeout_seconds))

    def request_payload(self, task: BenchmarkTask) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.config.model,
            "input": task.prompt,
            "store": False,
        }
        if self.config.search_mode == "native":
            payload["tools"] = [{"type": "google_search"}]
        max_output_tokens = self.config.extra.get("max_output_tokens")
        if max_output_tokens:
            payload["generation_config"] = {
                "max_output_tokens": int(max_output_tokens)
            }
        return payload

    async def check_connectivity(self) -> ConnectivityResult:
        try:
            await get_json(
                self.client,
                f"{self.config.base_url.rstrip('/')}/models/{self.config.model}",
                {"x-goog-api-key": self.config.api_key()},
            )
            return ConnectivityResult(
                self.name, self.config.model, "ready", "Credentials, region, and model are available."
            )
        except Exception as exc:
            return connectivity_failure(self.name, self.config.model, classify_exception(exc))

    async def ask(self, task: BenchmarkTask) -> ProviderResponse:
        try:
            raw = await post_json(
                self.client,
                f"{self.config.base_url.rstrip('/')}/interactions",
                self.request_payload(task),
                {
                    "x-goog-api-key": self.config.api_key(),
                    "Content-Type": "application/json",
                },
            )
            answer = _gemini_answer(raw)
            citations = extract_citation_urls(raw, answer)
            search_results = tuple(
                item
                for output in raw.get("outputs", raw.get("output", [])) or []
                if isinstance(output, dict) and output.get("type") == "google_search_result"
                for item in (output.get("results") or [])
                if isinstance(item, dict)
            )
            usage = raw.get("usage") or raw.get("usage_metadata") or {}
            return ProviderResponse(
                provider=self.name,
                model=str(raw.get("model") or self.config.model),
                answer=answer,
                raw_response=raw,
                citations=tuple(citations),
                search_results=search_results,
                usage=dict(usage) if isinstance(usage, dict) else {},
                provider_request_id=str(raw.get("id") or ""),
                finish_reason=str(raw.get("status") or ""),
            )
        except Exception as exc:
            raise classify_exception(exc) from exc
