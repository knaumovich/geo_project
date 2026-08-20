"""Bounded retry policy with jitter and provider circuit breaking."""

from __future__ import annotations

import random
from dataclasses import dataclass


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    base_seconds: float = 2.0
    max_seconds: float = 30.0

    def delay(
        self,
        failed_attempt: int,
        random_value: float | None = None,
        retry_after_seconds: float | None = None,
    ) -> float:
        jitter = random.random() if random_value is None else random_value
        exponential = self.base_seconds * (2 ** max(0, failed_attempt - 1))
        calculated = min(self.max_seconds, exponential) * (0.75 + 0.5 * jitter)
        if retry_after_seconds is None:
            return calculated
        return max(calculated, max(0.0, retry_after_seconds))


class CircuitBreaker:
    def __init__(self, failure_limit: int = 5):
        if failure_limit < 1:
            raise ValueError("failure_limit must be at least 1")
        self.failure_limit = failure_limit
        self._consecutive_failures: dict[str, int] = {}

    def record_success(self, provider: str) -> None:
        self._consecutive_failures[provider] = 0

    def record_failure(self, provider: str) -> None:
        self._consecutive_failures[provider] = self._consecutive_failures.get(provider, 0) + 1

    def is_open(self, provider: str) -> bool:
        return self._consecutive_failures.get(provider, 0) >= self.failure_limit

    def trip(self, provider: str) -> None:
        self._consecutive_failures[provider] = self.failure_limit

    def failure_count(self, provider: str) -> int:
        return self._consecutive_failures.get(provider, 0)
