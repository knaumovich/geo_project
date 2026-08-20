"""Groq Chat Completions adapter with opt-in Compound web search."""

from __future__ import annotations

from typing import Any

import httpx

from ..citations import extract_citation_urls
from ..config import ProviderConfig
from ..models import BenchmarkTask, ConnectivityResult, ProviderResponse
from .base import (
    Provider,
    ProviderError,
    answer_from_chat_completion,
    classify_exception,
    connectivity_failure,
    get_json,
    post_json,
)


class GroqProvider(Provider):
    SEARCH_MODELS = {"groq/compound", "groq/compound-mini"}

    def __init__(self, config: ProviderConfig, client: Any | None = None):
        super().__init__(config, client or httpx.AsyncClient(timeout=config.timeout_seconds))
        if config.search_mode == "native" and config.model not in self.SEARCH_MODELS:
            raise ProviderError(
                "Groq native web search requires model groq/compound or groq/compound-mini.",
                "configuration",
                False,
            )

    def request_payload(self, task: BenchmarkTask) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": [{"role": "user", "content": task.prompt}],
            "stream": False,
        }
        max_output_tokens = self.config.extra.get("max_output_tokens")
        if max_output_tokens:
            payload["max_tokens"] = int(max_output_tokens)
        return payload

    async def check_connectivity(self) -> ConnectivityResult:
        try:
            raw = await get_json(
                self.client,
                f"{self.config.base_url.rstrip('/')}/models",
                {
                    "Authorization": f"Bearer {self.config.api_key()}",
                    "Content-Type": "application/json",
                },
            )
            available = {
                str(item.get("id"))
                for item in raw.get("data", [])
                if isinstance(item, dict) and item.get("id")
            }
            if self.config.model not in available:
                return ConnectivityResult(
                    self.name,
                    self.config.model,
                    "unavailable",
                    "Credentials worked, but the configured model is not in the account model catalog.",
                )
            return ConnectivityResult(
                self.name, self.config.model, "ready", "Credentials and model are available."
            )
        except Exception as exc:
            return connectivity_failure(self.name, self.config.model, classify_exception(exc))

    async def ask(self, task: BenchmarkTask) -> ProviderResponse:
        try:
            raw = await post_json(
                self.client,
                f"{self.config.base_url.rstrip('/')}/chat/completions",
                self.request_payload(task),
                {
                    "Authorization": f"Bearer {self.config.api_key()}",
                    "Content-Type": "application/json",
                },
            )
            answer, finish_reason = answer_from_chat_completion(raw)
            citations = extract_citation_urls(raw, answer)
            choices = raw.get("choices") or []
            message = choices[0].get("message", {}) if choices and isinstance(choices[0], dict) else {}
            executed_tools = (
                message.get("executed_tools")
                or raw.get("executed_tools")
                or (raw.get("x_groq") or {}).get("executed_tools")
                or []
            )
            search_results: list[dict[str, Any]] = []
            for tool in executed_tools:
                if not isinstance(tool, dict):
                    continue
                for item in tool.get("search_results", []) or []:
                    if isinstance(item, dict):
                        search_results.append(item)
            return ProviderResponse(
                provider=self.name,
                model=str(raw.get("model") or self.config.model),
                answer=answer,
                raw_response=raw,
                citations=tuple(citations),
                search_results=tuple(search_results),
                usage=dict(raw.get("usage") or {}),
                provider_request_id=str(raw.get("id") or ""),
                finish_reason=finish_reason,
            )
        except Exception as exc:
            raise classify_exception(exc) from exc
