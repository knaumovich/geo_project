"""Zhipu AI Chat Completions adapter with optional web search."""

from __future__ import annotations

from typing import Any

import httpx

from ..citations import extract_citation_urls
from ..config import ProviderConfig
from ..models import BenchmarkTask, ConnectivityResult, ProviderResponse
from .base import (
    Provider,
    answer_from_chat_completion,
    classify_exception,
    connectivity_failure,
    post_json,
)


class ZhipuAIProvider(Provider):
    def __init__(self, config: ProviderConfig, client: Any | None = None):
        super().__init__(config, client or httpx.AsyncClient(timeout=config.timeout_seconds))

    def request_payload(self, task: BenchmarkTask) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": [{"role": "user", "content": task.prompt}],
            "stream": False,
        }
        max_output_tokens = self.config.extra.get("max_output_tokens")
        if max_output_tokens:
            payload["max_tokens"] = int(max_output_tokens)
        thinking = self.config.extra.get("thinking")
        if thinking:
            payload["thinking"] = {"type": str(thinking)}
        if self.config.search_mode == "native":
            web_search: dict[str, Any] = {
                "enable": True,
                "search_result": True,
            }
            engine = self.config.extra.get("search_engine")
            if engine:
                web_search["search_engine"] = str(engine)
            payload["tools"] = [{"type": "web_search", "web_search": web_search}]
        return payload

    async def check_connectivity(self) -> ConnectivityResult:
        try:
            await post_json(
                self.client,
                f"{self.config.base_url.rstrip('/')}/tokenizer",
                {
                    "model": self.config.model,
                    "messages": [{"role": "user", "content": "connectivity check"}],
                },
                {
                    "Authorization": f"Bearer {self.config.api_key()}",
                    "Content-Type": "application/json",
                },
            )
            return ConnectivityResult(
                self.name,
                self.config.model,
                "ready",
                "Credentials and model tokenizer are available; no answer was generated.",
            )
        except Exception as exc:
            error = classify_exception(exc)
            if error.error_class == "invalid_request":
                return ConnectivityResult(
                    self.name,
                    self.config.model,
                    "unverified",
                    "Credentials reached Zhipu, but its tokenizer could not verify this chat model.",
                )
            return connectivity_failure(self.name, self.config.model, error)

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
            search_results = tuple(
                item for item in raw.get("web_search", raw.get("search_results", [])) or []
                if isinstance(item, dict)
            )
            return ProviderResponse(
                provider=self.name,
                model=str(raw.get("model") or self.config.model),
                answer=answer,
                raw_response=raw,
                citations=tuple(citations),
                search_results=search_results,
                usage=dict(raw.get("usage") or {}),
                provider_request_id=str(raw.get("id") or ""),
                finish_reason=finish_reason,
            )
        except Exception as exc:
            raise classify_exception(exc) from exc
