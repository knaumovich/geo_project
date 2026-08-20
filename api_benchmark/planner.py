"""Read-only query snapshotting and deterministic API task planning."""

from __future__ import annotations

import hashlib
import re
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from excel_manager import ExcelManager

from .config import BenchmarkConfig
from .models import PROVIDER_CODES, BenchmarkTask, QuerySnapshot, RunPlan


class PlanningError(RuntimeError):
    pass


def workbook_sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise PlanningError(f"Could not hash source workbook {path}: {exc}") from exc


def create_run_id(profile: str, now: datetime | None = None) -> str:
    timestamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    safe_profile = re.sub(r"[^a-z0-9-]+", "-", profile.casefold()).strip("-")
    return f"{timestamp:%Y%m%dT%H%M%SZ}-{safe_profile or 'run'}"


def load_query_snapshot(source_workbook: Path) -> tuple[QuerySnapshot, ...]:
    manager = ExcelManager(source_workbook)
    statuses = manager.load_task_statuses()
    grouped: dict[str, dict[str, str]] = {}
    for status in statuses:
        task = status.task
        item = grouped.setdefault(task.query_id, {"topic": task.topic})
        item[task.language] = task.prompt
    snapshots = tuple(
        QuerySnapshot(
            query_id=query_id,
            topic=values["topic"],
            english_query=values["EN"],
            chinese_query=values["ZH"],
        )
        for query_id, values in grouped.items()
    )
    if len(snapshots) != 30:
        raise PlanningError(f"Expected 30 query snapshots, found {len(snapshots)}.")
    return snapshots


def build_run_plan(
    config: BenchmarkConfig,
    run_id: str | None = None,
    query_ids: set[str] | None = None,
    provider_names: set[str] | None = None,
    languages: set[str] | None = None,
) -> RunPlan:
    snapshot = load_query_snapshot(config.source_workbook)
    selected = tuple(
        item for item in snapshot if query_ids is None or item.query_id in query_ids
    )
    if query_ids is not None:
        missing = sorted(query_ids - {item.query_id for item in selected})
        if missing:
            raise PlanningError(f"Unknown query IDs: {', '.join(missing)}")
    providers = tuple(
        provider
        for provider in config.providers
        if provider_names is None or provider.name in provider_names
    )
    if provider_names is not None:
        missing_providers = sorted(provider_names - {item.name for item in providers})
        if missing_providers:
            raise PlanningError(
                f"Unknown or disabled providers: {', '.join(missing_providers)}"
            )
    selected_languages = tuple(
        language
        for language in config.languages
        if languages is None or language in languages
    )
    if languages is not None:
        missing_languages = sorted(languages - set(selected_languages))
        if missing_languages:
            raise PlanningError(
                f"Unknown or disabled languages: {', '.join(missing_languages)}"
            )
    if not providers or not selected_languages:
        raise PlanningError("The plan must include at least one provider and language.")
    actual_run_id = run_id or create_run_id(config.profile)
    tasks: list[BenchmarkTask] = []
    for query in selected:
        for provider in providers:
            provider_code = PROVIDER_CODES.get(
                provider.name,
                re.sub(r"[^A-Z0-9]", "", provider.name.upper())[:4],
            )
            for language in selected_languages:
                prompt = query.english_query if language == "EN" else query.chinese_query
                for replicate in range(1, config.replicates + 1):
                    result_id = (
                        f"{actual_run_id}-{query.query_id}-{provider_code}-{language}"
                    )
                    if config.replicates > 1:
                        result_id += f"-R{replicate:02d}"
                    tasks.append(
                        BenchmarkTask(
                            run_id=actual_run_id,
                            result_id=result_id,
                            query_id=query.query_id,
                            topic=query.topic,
                            provider=provider.name,
                            provider_code=provider_code,
                            language=language,
                            prompt=prompt,
                            replicate=replicate,
                        )
                    )
    if len(tasks) > config.max_requests:
        raise PlanningError(
            f"Plan contains {len(tasks)} requests, above max_requests={config.max_requests}."
        )
    return RunPlan(
        run_id=actual_run_id,
        profile=config.profile,
        created_at=datetime.now(timezone.utc),
        source_workbook=str(config.source_workbook),
        source_workbook_sha256=workbook_sha256(config.source_workbook),
        query_snapshot=snapshot,
        tasks=tuple(tasks),
    )


def task_dimension_key(task: BenchmarkTask) -> str:
    return f"{task.query_id}|{task.provider}|{task.language}|{task.replicate}"


def filter_plan_tasks(plan: RunPlan, task_keys: set[str]) -> RunPlan:
    tasks = tuple(task for task in plan.tasks if task_dimension_key(task) in task_keys)
    if not tasks:
        raise PlanningError("No tasks remain after applying the saved task matrix.")
    return replace(plan, tasks=tasks)


def build_clone_incomplete_plan(
    config: BenchmarkConfig,
    workbook,
    source_run_id: str,
    new_run_id: str,
    *,
    include_uncertain: bool = False,
) -> RunPlan:
    if source_run_id == new_run_id:
        raise PlanningError("The cloned run must use a different run ID.")
    selection = workbook.run_selection(source_run_id)
    enabled_provider_names = {provider.name for provider in config.providers}
    eligible_providers = selection["providers"] & enabled_provider_names
    if not eligible_providers:
        raise PlanningError(
            "None of the source run providers are enabled in the current configuration."
        )
    source_plan = build_run_plan(
        config,
        run_id=source_run_id,
        query_ids=selection["queries"],
        provider_names=eligible_providers,
        languages=selection["languages"],
    )
    saved_matrix = set(workbook.task_matrix(source_run_id))
    if saved_matrix:
        source_plan = filter_plan_tasks(source_plan, saved_matrix)
    completed = workbook.completed_task_keys(source_run_id)
    uncertain_ids = workbook.uncertain_result_ids(source_run_id)
    remaining_keys = {
        task_dimension_key(task)
        for task in source_plan.tasks
        if task_dimension_key(task) not in completed
        and (include_uncertain or task.result_id not in uncertain_ids)
    }
    if not remaining_keys:
        raise PlanningError("The source run has no eligible incomplete tasks to clone.")
    new_plan = build_run_plan(
        config,
        run_id=new_run_id,
        query_ids=selection["queries"],
        provider_names=eligible_providers,
        languages=selection["languages"],
    )
    return filter_plan_tasks(new_plan, remaining_keys)
