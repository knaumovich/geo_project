"""Actionable, provider-neutral diagnostics for recorded API attempts."""

from __future__ import annotations

from typing import Any

from .providers.base import classify_exception


ACTIONS = {
    "authentication": "Verify the provider API key and create a new key if necessary.",
    "billing": "Check the provider quota, free-tier limits, and billing dashboard.",
    "configuration": "Correct the local provider configuration before retrying.",
    "connection": "Check DNS/network access, then retry after connectivity is restored.",
    "invalid_request": "Inspect the saved request and provider documentation before retrying.",
    "location_restricted": "Run from a supported network/region or disable this provider.",
    "model_unavailable": "Choose a model currently available to this provider account.",
    "rate_limit": "Wait for the provider quota window to reset, then resume.",
    "response_parse_error": "Inspect the preserved provider response and update the adapter.",
    "server_error": "Retry later; the provider returned a transient server error.",
    "timeout": "Check the provider dashboard before explicitly retrying an uncertain request.",
}


def diagnose_attempts(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    diagnostics: list[dict[str, Any]] = []
    for row in rows:
        status = str(row.get("Status") or "")
        if status == "succeeded":
            continue
        error_class = str(row.get("Error Class") or "provider_error")
        message = str(row.get("Error Message") or "")
        inferred = classify_exception(RuntimeError(message)).error_class
        if error_class in {"invalid_request", "provider_error"} or (
            error_class == "billing" and inferred == "rate_limit"
        ):
            if inferred != "provider_error":
                error_class = inferred
        diagnostics.append(
            {
                "result_id": row.get("Result ID"),
                "attempt": row.get("Attempt Number"),
                "provider": row.get("Provider"),
                "model": row.get("Model"),
                "status": status,
                "error_class": error_class,
                "message": message,
                "retryable": bool(row.get("Retryable"))
                or error_class in {"connection", "rate_limit", "server_error"},
                "request_path": row.get("Request Path"),
                "response_path": row.get("Response Path"),
                "recommended_action": ACTIONS.get(
                    error_class,
                    "Inspect the recorded request, response artifact, and provider console.",
                ),
            }
        )
    return diagnostics
