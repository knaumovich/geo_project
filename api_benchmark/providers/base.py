"""Provider interface and stable error classification."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
import re
from typing import Any

import httpx

from ..config import ProviderConfig
from ..models import BenchmarkTask, ConnectivityResult, ProviderResponse


@dataclass
class ProviderError(RuntimeError):
    message: str
    error_class: str = "provider_error"
    retryable: bool = False
    uncertain_delivery: bool = False
    status_code: int | None = None
    response_body: Any | None = None
    retry_after_seconds: float | None = None

    def __str__(self) -> str:
        return self.message


class Provider(ABC):
    def __init__(self, config: ProviderConfig, client: Any | None = None):
        self.config = config
        self.client = client

    @property
    def name(self) -> str:
        return self.config.name

    @abstractmethod
    def request_payload(self, task: BenchmarkTask) -> dict[str, Any]:
        """Build the exact provider request without credentials."""

    @abstractmethod
    async def ask(self, task: BenchmarkTask) -> ProviderResponse:
        """Execute one non-streaming request."""

    async def check_connectivity(self) -> ConnectivityResult:
        """Validate credentials/model without generating a benchmark answer."""
        return ConnectivityResult(
            self.name,
            self.config.model,
            "unverified",
            "This provider does not expose a non-generating connectivity check.",
        )


def object_to_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            return model_dump(mode="json")
        except TypeError:
            return model_dump()
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    raise ProviderError(
        f"Provider returned an unsupported response type: {type(value).__name__}",
        error_class="response_parse_error",
        retryable=False,
    )


def classify_exception(exc: Exception) -> ProviderError:
    if isinstance(exc, ProviderError):
        return exc
    status_code = getattr(exc, "status_code", None)
    response = getattr(exc, "response", None)
    if status_code is None and response is not None:
        status_code = getattr(response, "status_code", None)
    name = type(exc).__name__.casefold()
    message = str(exc) or type(exc).__name__
    retry_after_seconds = _retry_after_seconds(exc, message)
    if status_code in {401, 403} or "authentication" in name or "permission" in name:
        return ProviderError(message, "authentication", False, False, status_code)
    normalized_message = message.casefold()
    if any(
        marker in normalized_message
        for marker in ("model_not_found", "model not found", "model `")
    ) and any(
        marker in normalized_message
        for marker in ("does not exist", "do not have access", "not found")
    ):
        return ProviderError(message, "model_unavailable", False, False, status_code)
    if "not available in your current location" in normalized_message:
        return ProviderError(message, "location_restricted", False, False, status_code)
    if status_code == 402 or any(
        marker in normalized_message
        for marker in (
            "insufficient_quota",
            "insufficient quota",
            "credit balance",
            "billing hard limit",
            "billing_hard_limit",
            "payment required",
            "add credit",
        )
    ):
        return ProviderError(message, "billing", False, False, status_code)
    if status_code == 429 or "ratelimit" in name or "rate limit" in message.casefold():
        return ProviderError(
            message,
            "rate_limit",
            True,
            False,
            status_code,
            retry_after_seconds=retry_after_seconds,
        )
    if any(
        marker in normalized_message for marker in ("billing", "payment")
    ):
        return ProviderError(message, "billing", False, False, status_code)
    if isinstance(status_code, int) and status_code >= 500:
        return ProviderError(message, "server_error", True, False, status_code)
    if "timeout" in name or isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return ProviderError(message, "timeout", True, True, status_code)
    if "connection" in name or isinstance(exc, (ConnectionError, httpx.ConnectError)):
        return ProviderError(message, "connection", True, False, status_code)
    if status_code in {400, 404, 409, 422}:
        return ProviderError(message, "invalid_request", False, False, status_code)
    return ProviderError(message, "provider_error", False, False, status_code)


def _retry_after_seconds(exc: Exception, message: str) -> float | None:
    explicit = getattr(exc, "retry_after_seconds", None)
    try:
        if explicit is not None and float(explicit) >= 0:
            return float(explicit)
    except (TypeError, ValueError):
        pass
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is not None:
        raw_header = headers.get("retry-after") or headers.get("Retry-After")
        try:
            if raw_header is not None and float(raw_header) >= 0:
                return float(raw_header)
        except (TypeError, ValueError):
            pass
    for pattern in (
        r"try again in\s+([0-9]+(?:\.[0-9]+)?)\s*s",
        r"retry after\s+([0-9]+(?:\.[0-9]+)?)\s*(?:s|seconds?)?",
    ):
        match = re.search(pattern, message, re.IGNORECASE)
        if match:
            return float(match.group(1))
    return None


async def post_json(
    client: Any,
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
) -> dict[str, Any]:
    """POST JSON and return a validated mapping without exposing credentials."""
    response = await client.post(url, json=payload, headers=headers)
    try:
        raw = response.json()
    except Exception as exc:
        status = getattr(response, "status_code", None)
        raise ProviderError(
            "Provider returned a response that was not valid JSON.",
            "response_parse_error",
            bool(status and status >= 500),
            False,
            status,
        ) from exc
    status = getattr(response, "status_code", 200)
    if status >= 400:
        if isinstance(raw, dict):
            detail = raw.get("error") or raw.get("message") or raw
        else:
            detail = raw
        error = RuntimeError(f"Provider HTTP {status}: {detail}")
        error.status_code = status  # type: ignore[attr-defined]
        retry_after = getattr(response, "headers", {}).get("retry-after")
        if retry_after is not None:
            error.retry_after_seconds = retry_after  # type: ignore[attr-defined]
        classified = classify_exception(error)
        classified.response_body = raw
        raise classified
    if not isinstance(raw, dict):
        raise ProviderError(
            "Provider returned a JSON value that was not an object.",
            "response_parse_error",
            False,
        )
    return raw


async def get_json(
    client: Any,
    url: str,
    headers: dict[str, str],
) -> dict[str, Any]:
    """GET JSON and apply the same stable error handling as provider POSTs."""
    response = await client.get(url, headers=headers)
    try:
        raw = response.json()
    except Exception as exc:
        status = getattr(response, "status_code", None)
        raise ProviderError(
            "Provider returned a response that was not valid JSON.",
            "response_parse_error",
            bool(status and status >= 500),
            False,
            status,
        ) from exc
    status = getattr(response, "status_code", 200)
    if status >= 400:
        detail = (
            raw.get("error") or raw.get("message") or raw
            if isinstance(raw, dict)
            else raw
        )
        error = RuntimeError(f"Provider HTTP {status}: {detail}")
        error.status_code = status  # type: ignore[attr-defined]
        retry_after = getattr(response, "headers", {}).get("retry-after")
        if retry_after is not None:
            error.retry_after_seconds = retry_after  # type: ignore[attr-defined]
        classified = classify_exception(error)
        classified.response_body = raw
        raise classified
    if not isinstance(raw, dict):
        raise ProviderError(
            "Provider returned a JSON value that was not an object.",
            "response_parse_error",
            False,
        )
    return raw


def connectivity_failure(provider: str, model: str, error: ProviderError) -> ConnectivityResult:
    status = "misconfigured" if error.error_class in {"authentication", "configuration"} else "unavailable"
    return ConnectivityResult(provider, model, status, str(error))


def answer_from_chat_completion(raw: dict[str, Any]) -> tuple[str, str]:
    choices = raw.get("choices") or []
    if not choices:
        raise ProviderError(
            "Provider response has no choices.", "response_parse_error", False
        )
    choice = choices[0] or {}
    message = choice.get("message") or {}
    content = message.get("content")
    if isinstance(content, list):
        parts = [
            str(item.get("text", ""))
            for item in content
            if isinstance(item, dict) and item.get("text")
        ]
        answer = "".join(parts)
    else:
        answer = str(content or "")
    if not answer:
        raise ProviderError(
            "Provider response contains an empty answer.",
            "empty_response",
            False,
        )
    return answer, str(choice.get("finish_reason") or "")
