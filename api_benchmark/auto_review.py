"""Apply deterministic review to previously collected, unreviewed API results."""

from __future__ import annotations

import json
from pathlib import Path

from .config import BenchmarkConfig
from .models import BenchmarkTask
from .review import AutomatedReviewEngine
from .storage import ArtifactExistsError, ArtifactStore, ArtifactStoreError
from .workbook import ApiWorkbook


def _relative(path: Path, base: Path) -> str:
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _citation_values(value: object) -> tuple[str, ...]:
    return tuple(
        part.strip() for part in str(value or "").split(";") if part.strip()
    )


def _task_from_row(row: dict, run_id: str) -> BenchmarkTask:
    return BenchmarkTask(
        run_id=run_id,
        result_id=str(row.get("Result ID") or ""),
        query_id=str(row.get("Query ID") or ""),
        topic=str(row.get("Topic") or ""),
        provider=str(row.get("Provider") or ""),
        provider_code=str(row.get("Provider Code") or ""),
        language=str(row.get("Language") or ""),
        prompt=str(row.get("Prompt") or ""),
        replicate=int(row.get("Replicate") or 1),
    )


def review_existing_results(
    config: BenchmarkConfig,
    workbook: ApiWorkbook,
    run_id: str,
    engine: AutomatedReviewEngine,
) -> dict[str, int | str]:
    """Review legacy pending rows idempotently without making provider calls."""
    # Validate the run up front. Without this check a mistyped run ID would look
    # like a successful zero-row review.
    workbook.status(run_id)
    attempts = workbook.attempt_rows(run_id)
    succeeded_attempts = {
        str(row.get("Result ID") or ""): int(row.get("Attempt Number") or 1)
        for row in attempts
        if str(row.get("Status") or "") == "succeeded"
    }
    store = ArtifactStore(config.raw_dir)
    project_root = config.config_path.parent.parent
    reviewed = 0
    skipped = 0
    for row in workbook.result_rows(run_id):
        status = str(row.get("Review Status") or "").strip()
        method = str(row.get("Review Method") or "").strip()
        if method or status in {"reviewed", "auto_reviewed"}:
            skipped += 1
            continue
        task = _task_from_row(row, run_id)
        attempt = succeeded_attempts.get(task.result_id, 1)
        review = engine.analyze(
            str(row.get("Answer") or ""), _citation_values(row.get("Citations"))
        )
        payload = {
            "run_id": run_id,
            "result_id": task.result_id,
            "provider": task.provider,
            "language": task.language,
            "review": review.as_dict(),
        }
        try:
            review_path = store.write_json(task, "review", attempt, payload)
        except ArtifactExistsError:
            review_path = store.path_for(task, "review", attempt)
            try:
                existing = json.loads(review_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise ArtifactStoreError(
                    f"Existing review artifact is unreadable: {review_path}"
                ) from exc
            normalized_payload = json.loads(
                json.dumps(payload, ensure_ascii=False, default=str)
            )
            if existing != normalized_payload:
                raise ArtifactStoreError(
                    f"Existing review artifact differs and was not overwritten: {review_path}"
                )
        workbook.update_automated_review(
            run_id,
            task.result_id,
            company_mentioned=review.company_mentioned,
            position=review.position_value,
            competitors="; ".join(review.competitor_names),
            citations="; ".join(review.citation_urls),
            citation_domains="; ".join(review.citation_domains),
            review_status=review.review_status,
            review_method=review.analyzer_version,
            review_confidence=review.overall_confidence,
            review_evidence_path=_relative(review_path, project_root),
        )
        reviewed += 1
    return {
        "run_id": run_id,
        "automated_reviews_added": reviewed,
        "skipped_existing_reviews": skipped,
    }
