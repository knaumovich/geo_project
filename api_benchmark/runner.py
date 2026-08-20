"""Sequential, resumable API execution with immutable evidence artifacts."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .config import BenchmarkConfig
from .models import AttemptRecord, ResultRecord, RunPlan
from .providers.base import Provider, ProviderError, classify_exception
from .review import AutomatedReview, AutomatedReviewEngine, FieldAssessment
from .retry import CircuitBreaker, RetryPolicy
from .storage import ArtifactStore, ArtifactStoreError
from .workbook import ApiWorkbook


LOGGER = logging.getLogger("geo_api_benchmark")
ProgressCallback = Callable[[str, int, int, str], None]


def _relative(path: Path, base: Path) -> str:
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _usage_value(usage: dict, *names: str) -> int | None:
    for name in names:
        value = usage.get(name)
        if isinstance(value, int):
            return value
    return None


class BenchmarkRunner:
    def __init__(
        self,
        config: BenchmarkConfig,
        providers: dict[str, Provider],
        company_aliases: tuple[str, ...] = (),
        review_engine: AutomatedReviewEngine | None = None,
        sleep: Callable[[float], object] = asyncio.sleep,
    ):
        self.config = config
        self.providers = providers
        self.company_aliases = company_aliases
        self.review_engine = review_engine or AutomatedReviewEngine(company_aliases)
        self.sleep = sleep
        self.workbook = ApiWorkbook(config.output_workbook)
        self.store = ArtifactStore(config.raw_dir)
        self.breaker = CircuitBreaker(config.circuit_breaker_failures)

    async def run(
        self,
        plan: RunPlan,
        progress: ProgressCallback | None = None,
        retry_uncertain: bool = False,
    ) -> dict[str, int | str]:
        self.workbook.prepare_run(plan, self.config.providers)
        self.workbook.update_manifest(plan.run_id, "running")
        completed = self.workbook.completed_result_ids(plan.run_id)
        uncertain = self.workbook.uncertain_result_ids(plan.run_id)
        total = plan.request_count
        for index, task in enumerate(plan.tasks, start=1):
            if task.result_id in completed:
                if progress:
                    progress(task.result_id, index, total, "already_complete")
                continue
            if task.result_id in uncertain and not retry_uncertain:
                LOGGER.warning(
                    "Skipping uncertain result until explicitly released: %s",
                    task.result_id,
                )
                if progress:
                    progress(task.result_id, index, total, "uncertain_quarantined")
                continue
            provider = self.providers.get(task.provider)
            if provider is None:
                raise ProviderError(
                    f"No adapter was supplied for {task.provider}.",
                    "configuration",
                    False,
                )
            if self.breaker.is_open(task.provider):
                LOGGER.error(
                    "Circuit breaker open for %s; skipped %s",
                    task.provider,
                    task.result_id,
                )
                if progress:
                    progress(task.result_id, index, total, "circuit_open_skipped")
                continue
            provider_config = self.config.provider(task.provider)
            policy = RetryPolicy(
                max_attempts=provider_config.max_attempts,
                base_seconds=self.config.retry_base_seconds,
                max_seconds=self.config.retry_max_seconds,
            )
            outcome = await self._run_task(task, provider, policy)
            completed = self.workbook.completed_result_ids(plan.run_id)
            if progress:
                progress(task.result_id, index, total, outcome)
        completed = self.workbook.completed_result_ids(plan.run_id)
        status = "completed" if len(completed) == total else "partial"
        return self.workbook.update_manifest(plan.run_id, status)

    async def _run_task(self, task, provider: Provider, policy: RetryPolicy) -> str:
        attempt = self.workbook.next_attempt_number(task.result_id)
        if attempt > policy.max_attempts:
            return "attempts_exhausted"
        while attempt <= policy.max_attempts:
            request_payload = provider.request_payload(task)
            request_envelope = {
                "run_id": task.run_id,
                "result_id": task.result_id,
                "provider": task.provider,
                "attempt": attempt,
                "requested_at": datetime.now(timezone.utc).isoformat(),
                "request": request_payload,
            }
            request_path = self.store.write_json(
                task, "request", attempt, request_envelope
            )
            started = datetime.now(timezone.utc)
            response_path = ""
            try:
                response = await provider.ask(task)
                finished = datetime.now(timezone.utc)
                raw_path = self.store.write_json(
                    task, "response", attempt, response.raw_response
                )
                answer_path = self.store.write_answer(task, attempt, response.answer)
                response_path = _relative(raw_path, self.config.config_path.parent.parent)
                request_relative = _relative(
                    request_path, self.config.config_path.parent.parent
                )
                answer_relative = _relative(
                    answer_path, self.config.config_path.parent.parent
                )
                review = self._review_response(response.answer, response.citations)
                review_path = ""
                try:
                    stored_review_path = self.store.write_json(
                        task,
                        "review",
                        attempt,
                        {
                            "run_id": task.run_id,
                            "result_id": task.result_id,
                            "provider": task.provider,
                            "language": task.language,
                            "review": review.as_dict(),
                        },
                    )
                    review_path = _relative(
                        stored_review_path, self.config.config_path.parent.parent
                    )
                except ArtifactStoreError as exc:
                    LOGGER.exception(
                        "Could not preserve review evidence for %s: %s",
                        task.result_id,
                        exc,
                    )
                    review = replace(
                        review,
                        overall_confidence="low",
                        review_status="needs_review",
                        review_reasons=review.review_reasons
                        + (
                            "The deterministic review evidence artifact could not be stored.",
                        ),
                    )
                usage = response.usage
                result = ResultRecord(
                    run_id=task.run_id,
                    result_id=task.result_id,
                    query_id=task.query_id,
                    topic=task.topic,
                    provider=task.provider,
                    provider_code=task.provider_code,
                    model=response.model,
                    search_mode=provider.config.search_mode,
                    language=task.language,
                    replicate=task.replicate,
                    prompt=task.prompt,
                    prompt_sha256=task.prompt_sha256,
                    answer=response.answer,
                    company_mentioned=review.company_mentioned,
                    position=review.position_value,
                    competitors="; ".join(review.competitor_names),
                    citations="; ".join(review.citation_urls),
                    citation_domains="; ".join(review.citation_domains),
                    review_status=review.review_status,
                    started_at=started,
                    completed_at=finished,
                    latency_ms=max(0, int((finished - started).total_seconds() * 1000)),
                    provider_request_id=response.provider_request_id,
                    finish_reason=response.finish_reason,
                    input_tokens=_usage_value(usage, "input_tokens", "prompt_tokens"),
                    output_tokens=_usage_value(usage, "output_tokens", "completion_tokens"),
                    total_tokens=_usage_value(usage, "total_tokens"),
                    request_path=request_relative,
                    response_path=response_path,
                    answer_path=answer_relative,
                    response_sha256=hashlib.sha256(raw_path.read_bytes()).hexdigest(),
                    review_method=review.analyzer_version,
                    review_confidence=review.overall_confidence,
                    review_evidence_path=review_path,
                )
                self.workbook.append_result(result)
                self.workbook.append_attempt(
                    AttemptRecord(
                        attempt_id=f"{task.result_id}-A{attempt:02d}",
                        run_id=task.run_id,
                        result_id=task.result_id,
                        attempt_number=attempt,
                        started_at=started,
                        finished_at=finished,
                        status="succeeded",
                        provider=task.provider,
                        model=response.model,
                        request_path=request_relative,
                        response_path=response_path,
                    )
                )
                self.breaker.record_success(task.provider)
                LOGGER.info("API result saved: %s", task.result_id)
                return "saved"
            except Exception as exc:
                finished = datetime.now(timezone.utc)
                error = classify_exception(exc)
                status = "uncertain" if error.uncertain_delivery else "failed"
                if error.response_body is not None:
                    try:
                        error_path = self.store.write_json(
                            task,
                            "error",
                            attempt,
                            {
                                "run_id": task.run_id,
                                "result_id": task.result_id,
                                "provider": task.provider,
                                "attempt": attempt,
                                "status_code": error.status_code,
                                "error_class": error.error_class,
                                "message": error.message,
                                "retry_after_seconds": error.retry_after_seconds,
                                "provider_response": error.response_body,
                            },
                        )
                        response_path = _relative(
                            error_path, self.config.config_path.parent.parent
                        )
                    except ArtifactStoreError as artifact_exc:
                        LOGGER.exception(
                            "Could not preserve provider error response for %s: %s",
                            task.result_id,
                            artifact_exc,
                        )
                self.workbook.append_attempt(
                    AttemptRecord(
                        attempt_id=f"{task.result_id}-A{attempt:02d}",
                        run_id=task.run_id,
                        result_id=task.result_id,
                        attempt_number=attempt,
                        started_at=started,
                        finished_at=finished,
                        status=status,
                        provider=task.provider,
                        model=provider.config.model,
                        error_class=error.error_class,
                        error_message=error.message,
                        retryable=error.retryable,
                        request_path=_relative(
                            request_path, self.config.config_path.parent.parent
                        ),
                        response_path=response_path,
                    )
                )
                self.breaker.record_failure(task.provider)
                if error.error_class in {
                    "authentication",
                    "billing",
                    "configuration",
                    "location_restricted",
                    "model_unavailable",
                }:
                    self.breaker.trip(task.provider)
                LOGGER.error(
                    "API attempt failed for %s: %s", task.result_id, error
                )
                if (
                    not error.retryable
                    or error.uncertain_delivery
                    or attempt >= policy.max_attempts
                    or self.breaker.is_open(task.provider)
                ):
                    if error.uncertain_delivery:
                        return "uncertain"
                    if self.breaker.is_open(task.provider):
                        return "circuit_open_after_failure"
                    if attempt >= policy.max_attempts:
                        return "attempts_exhausted"
                    return "failed_nonretryable"
                await self.sleep(
                    policy.delay(
                        attempt,
                        retry_after_seconds=error.retry_after_seconds,
                    )
                )
                attempt += 1
        return "attempts_exhausted"

    def _review_response(self, answer: str, citations: tuple[str, ...]) -> AutomatedReview:
        try:
            return self.review_engine.analyze(answer, citations)
        except Exception as exc:
            LOGGER.exception("Deterministic response review failed: %s", exc)
            return self._failed_review(
                "The deterministic analyzer failed; all review fields require human confirmation."
            )

    @staticmethod
    def _failed_review(reason: str) -> AutomatedReview:
        unavailable = FieldAssessment((), "low", reason)
        return AutomatedReview(
            company=FieldAssessment("No", "low", reason),
            position=FieldAssessment("N/A", "low", reason),
            competitors=unavailable,
            citations=unavailable,
            citation_domains=(),
            unknown_candidates=(),
            overall_confidence="low",
            review_status="needs_review",
            review_reasons=(reason,),
        )


def configure_api_logging(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("geo_api_benchmark")
    logger.setLevel(logging.INFO)
    target = (log_dir / "api_benchmark.log").resolve()
    if any(
        isinstance(handler, logging.FileHandler)
        and Path(handler.baseFilename).resolve() == target
        for handler in logger.handlers
    ):
        return
    handler = logging.FileHandler(target, encoding="utf-8")
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    logger.addHandler(handler)
