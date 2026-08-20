"""Guarded command-line interface for planning and running API benchmarks."""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import sys
from pathlib import Path

from config import load_settings
from normalization import CompetitorNormalizer, NormalizationError

from .auto_review import review_existing_results
from .config import BenchmarkConfigError, load_benchmark_config
from .diagnostics import diagnose_attempts
from .planner import (
    PlanningError,
    build_clone_incomplete_plan,
    build_run_plan,
    filter_plan_tasks,
)
from .providers import GeminiProvider, GroqProvider, ZhipuAIProvider
from .quality import run_api_quality_checks
from .review import AutomatedReviewEngine
from .runner import BenchmarkRunner, configure_api_logging
from .storage import ArtifactStoreError
from .workbook import ApiWorkbook, ApiWorkbookError


def _query_ids(value: str | None) -> set[str] | None:
    if not value:
        return None
    return {part.strip().upper() for part in value.split(",") if part.strip()}


def _provider_names(value: str | None) -> set[str] | None:
    if not value:
        return None
    aliases = {
        "groq": "Groq",
        "gemini": "Gemini",
        "google": "Gemini",
        "zhipu": "Zhipu AI",
        "zhipuai": "Zhipu AI",
        "zhipu ai": "Zhipu AI",
        "zai": "Zhipu AI",
    }
    result: set[str] = set()
    for part in value.split(","):
        cleaned = part.strip()
        if cleaned:
            result.add(aliases.get(cleaned.casefold(), cleaned))
    return result


def _languages(value: str | None) -> set[str] | None:
    if not value:
        return None
    return {part.strip().upper() for part in value.split(",") if part.strip()}


def _plan(config, args):
    return build_run_plan(
        config,
        run_id=getattr(args, "run_id", None),
        query_ids=_query_ids(getattr(args, "queries", None)),
        provider_names=_provider_names(getattr(args, "providers", None)),
        languages=_languages(getattr(args, "languages", None)),
    )


def _load(args):
    config = load_benchmark_config(Path(args.config) if args.config else None)
    configure_api_logging(config.log_dir)
    return config


def _review_engine(settings) -> AutomatedReviewEngine:
    normalizer = CompetitorNormalizer.from_csv(settings.competitor_aliases_path)
    return AutomatedReviewEngine(settings.all_company_aliases, normalizer)


def cmd_preflight(args) -> int:
    config = _load(args)
    plan = _plan(config, args)
    print(f"Source workbook: {config.source_workbook}")
    print(f"Source SHA256: {plan.source_workbook_sha256}")
    print(f"Output workbook: {config.output_workbook}")
    print(f"Planned requests: {plan.request_count}")
    missing: list[str] = []
    selected = {task.provider for task in plan.tasks}
    for provider in config.providers:
        if provider.name not in selected:
            continue
        present = bool(provider.api_key())
        print(
            f"{provider.name}: model={provider.model}, search={provider.search_mode}, "
            f"ceiling={provider.max_requests_per_run}, "
            f"{provider.api_key_env}={'configured' if present else 'MISSING'}"
        )
        if not present:
            missing.append(provider.api_key_env)
    settings = load_settings()
    aliases = settings.all_company_aliases
    print(
        "Company aliases: "
        + (f"configured ({len(aliases)})" if aliases else "MISSING")
    )
    if not aliases:
        missing.append("TARGET_COMPANY/COMPANY_ALIASES")
    competitor_count = CompetitorNormalizer.from_csv(
        settings.competitor_aliases_path
    ).mapping_count
    print(
        "Competitor aliases: "
        + (
            f"configured ({competitor_count})"
            if competitor_count
            else "EMPTY (results will require human competitor review)"
        )
    )
    if missing:
        print("Missing required configuration: " + ", ".join(missing))
        return 2
    if args.check_connectivity:
        print("Connectivity checks use provider endpoints but do not generate benchmark answers.")
        providers = _providers(config, selected)
        results = asyncio.run(_connectivity_checks(providers))
        print(json.dumps(results, indent=2, ensure_ascii=False))
        return 0 if all(row["status"] == "ready" for row in results) else 1
    print("Preflight passed. No provider request was made.")
    return 0


def cmd_plan(args) -> int:
    config = _load(args)
    plan = _plan(config, args)
    print(f"Run ID: {plan.run_id}")
    print(f"Profile: {plan.profile}")
    print(f"Source SHA256: {plan.source_workbook_sha256}")
    print(f"Requests: {plan.request_count}")
    for provider, count in _provider_counts(plan).items():
        configured = config.provider(provider)
        print(
            f"{provider}: requests={count}, ceiling={configured.max_requests_per_run}, "
            f"model={configured.model}, search={configured.search_mode}"
        )
    for task in plan.tasks:
        print(
            f"{task.result_id}\t{task.query_id}\t{task.provider}\t{task.language}\t"
            f"sha256={task.prompt_sha256}"
        )
    print("Dry run only: no API request and no workbook write occurred.")
    return 0


def _providers(config, selected: set[str]):
    classes = {
        "Groq": GroqProvider,
        "Gemini": GeminiProvider,
        "Zhipu AI": ZhipuAIProvider,
    }
    unsupported = sorted(selected - set(classes))
    if unsupported:
        raise BenchmarkConfigError(
            "No provider adapter is installed for: " + ", ".join(unsupported)
        )
    return {
        provider.name: classes[provider.name](provider)
        for provider in config.providers
        if provider.name in selected
    }


def _provider_counts(plan) -> dict[str, int]:
    counts: dict[str, int] = {}
    for task in plan.tasks:
        counts[task.provider] = counts.get(task.provider, 0) + 1
    return counts


def _enforce_provider_limits(config, plan, allow_over_limit: bool) -> None:
    exceeded: list[str] = []
    for name, count in _provider_counts(plan).items():
        limit = config.provider(name).max_requests_per_run
        if count > limit:
            exceeded.append(f"{name}={count}>{limit}")
    if exceeded and not allow_over_limit:
        raise BenchmarkConfigError(
            "Provider request ceiling exceeded ("
            + ", ".join(exceeded)
            + "). Reduce the plan or pass --allow-over-limit explicitly."
        )


async def _connectivity_checks(providers) -> list[dict[str, str]]:
    results = []
    try:
        for provider in providers.values():
            check = await provider.check_connectivity()
            results.append(
                {
                    "provider": check.provider,
                    "model": check.model,
                    "status": check.status,
                    "detail": check.detail,
                }
            )
    finally:
        for provider in providers.values():
            close = getattr(provider.client, "aclose", None)
            if callable(close):
                await close()
    return results


def cmd_run(args) -> int:
    if not args.confirm:
        print(
            "Refusing to make live API requests without --confirm. Run `plan` first."
        )
        return 2
    config = _load(args)
    plan = _plan(config, args)
    _enforce_provider_limits(config, plan, args.allow_over_limit)
    selected = {task.provider for task in plan.tasks}
    missing = [
        provider.api_key_env
        for provider in config.providers
        if provider.name in selected and not provider.api_key()
    ]
    if missing:
        print("Missing API key environment variables: " + ", ".join(missing))
        return 2
    settings = load_settings()
    if not settings.all_company_aliases:
        print(
            "TARGET_COMPANY/COMPANY_ALIASES are not configured; refusing to save "
            "systematically incorrect mention flags."
        )
        return 2
    runner = BenchmarkRunner(
        config,
        _providers(config, selected),
        company_aliases=settings.all_company_aliases,
        review_engine=_review_engine(settings),
    )

    def progress(result_id: str, current: int, total: int, outcome: str) -> None:
        print(f"[{current}/{total}] {result_id} — {outcome.replace('_', ' ')}")

    summary = asyncio.run(runner.run(plan, progress=progress))
    print(json.dumps(summary, indent=2))
    return 0 if summary["status"] == "completed" else 1


def cmd_status(args) -> int:
    config = _load(args)
    workbook = ApiWorkbook(config.output_workbook)
    summary = workbook.status(args.run_id)
    summary["review"] = workbook.review_progress(args.run_id)
    summary["by_provider"] = workbook.provider_progress(args.run_id)
    print(json.dumps(summary, indent=2))
    return 0


def cmd_attempts(args) -> int:
    config = _load(args)
    rows = ApiWorkbook(config.output_workbook).attempt_rows(args.run_id)
    if args.failed_only:
        rows = [row for row in rows if str(row.get("Status") or "") != "succeeded"]
    print(json.dumps(rows, indent=2, ensure_ascii=False, default=str))
    return 0


def cmd_diagnose(args) -> int:
    config = _load(args)
    rows = ApiWorkbook(config.output_workbook).attempt_rows(args.run_id)
    diagnostics = diagnose_attempts(rows)
    print(json.dumps(diagnostics, indent=2, ensure_ascii=False, default=str))
    return 0 if not diagnostics else 1


def cmd_resume(args) -> int:
    config = _load(args)
    workbook = ApiWorkbook(config.output_workbook)
    selection = workbook.run_selection(args.run_id)
    if not args.queries:
        args.queries = ",".join(sorted(selection["queries"]))
    if not args.providers:
        args.providers = ",".join(sorted(selection["providers"]))
    if not args.languages:
        args.languages = ",".join(sorted(selection["languages"]))
    if not args.confirm:
        print(
            "Refusing to resume live API requests without --confirm. "
            "Inspect `status` first."
        )
        return 2
    plan = _plan(config, args)
    matrix = set(workbook.task_matrix(args.run_id))
    if matrix:
        plan = filter_plan_tasks(plan, matrix)
    _enforce_provider_limits(config, plan, args.allow_over_limit)
    selected = {task.provider for task in plan.tasks}
    missing = [
        provider.api_key_env
        for provider in config.providers
        if provider.name in selected and not provider.api_key()
    ]
    if missing:
        print("Missing API key environment variables: " + ", ".join(missing))
        return 2
    settings = load_settings()
    if not settings.all_company_aliases:
        print(
            "TARGET_COMPANY/COMPANY_ALIASES are not configured; refusing to resume."
        )
        return 2
    runner = BenchmarkRunner(
        config,
        _providers(config, selected),
        company_aliases=settings.all_company_aliases,
        review_engine=_review_engine(settings),
    )

    def progress(result_id: str, current: int, total: int, outcome: str) -> None:
        print(f"[{current}/{total}] {result_id} — {outcome.replace('_', ' ')}")

    summary = asyncio.run(
        runner.run(plan, progress=progress, retry_uncertain=args.retry_uncertain)
    )
    print(json.dumps(summary, indent=2))
    return 0 if summary["status"] == "completed" else 1


def cmd_clone_failed(args) -> int:
    config = _load(args)
    workbook = ApiWorkbook(config.output_workbook)
    plan = build_clone_incomplete_plan(
        config,
        workbook,
        args.from_run,
        args.new_run_id,
        include_uncertain=args.include_uncertain,
    )
    _enforce_provider_limits(config, plan, args.allow_over_limit)
    print(f"Source run: {args.from_run}")
    print(f"New run: {plan.run_id}")
    print(f"Incomplete tasks selected: {plan.request_count}")
    for task in plan.tasks:
        print(f"{task.result_id}\t{task.query_id}\t{task.provider}\t{task.language}")
    if not args.confirm:
        print("Dry run only: pass --confirm to execute this cloned plan.")
        return 0
    selected = {task.provider for task in plan.tasks}
    missing = [
        provider.api_key_env
        for provider in config.providers
        if provider.name in selected and not provider.api_key()
    ]
    if missing:
        print("Missing API key environment variables: " + ", ".join(missing))
        return 2
    settings = load_settings()
    if not settings.all_company_aliases:
        print("TARGET_COMPANY/COMPANY_ALIASES are not configured; refusing to run.")
        return 2
    runner = BenchmarkRunner(
        config,
        _providers(config, selected),
        company_aliases=settings.all_company_aliases,
        review_engine=_review_engine(settings),
    )

    def progress(result_id: str, current: int, total: int, outcome: str) -> None:
        print(f"[{current}/{total}] {result_id} — {outcome.replace('_', ' ')}")

    summary = asyncio.run(runner.run(plan, progress=progress))
    print(json.dumps(summary, indent=2))
    return 0 if summary["status"] == "completed" else 1


def cmd_export(args) -> int:
    config = _load(args)
    destination = Path(args.output)
    if not destination.is_absolute():
        destination = config.config_path.parent.parent / destination
    count = ApiWorkbook(config.output_workbook).export_results_csv(
        args.run_id, destination
    )
    print(f"Exported {count} results to {destination}")
    return 0


def cmd_quality(args) -> int:
    config = _load(args)
    workbook = ApiWorkbook(config.output_workbook)
    issues = run_api_quality_checks(
        workbook, config.config_path.parent.parent, args.run_id
    )
    rows = [issue.as_dict() for issue in issues]
    summary = {
        "run_id": args.run_id,
        "errors": sum(row["severity"] == "error" for row in rows),
        "warnings": sum(row["severity"] == "warning" for row in rows),
        "information": sum(row["severity"] == "info" for row in rows),
        "issues": rows,
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    if args.output:
        destination = Path(args.output)
        if not destination.is_absolute():
            destination = config.config_path.parent.parent / destination
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=["severity", "code", "run_id", "result_id", "provider", "message"],
            )
            writer.writeheader()
            writer.writerows(rows)
        print(f"Exported quality report to {destination}")
    return 1 if summary["errors"] else 0


def cmd_review_auto(args) -> int:
    config = _load(args)
    settings = load_settings()
    if not settings.all_company_aliases:
        print(
            "TARGET_COMPANY/COMPANY_ALIASES are not configured; refusing to review."
        )
        return 2
    summary = review_existing_results(
        config,
        ApiWorkbook(config.output_workbook),
        args.run_id,
        _review_engine(settings),
    )
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Automated GEO API benchmark")
    parser.add_argument("--config", help="Path to API benchmark TOML configuration")
    subparsers = parser.add_subparsers(dest="command", required=True)

    preflight = subparsers.add_parser(
        "preflight", help="Validate configuration; provider checks are opt-in"
    )
    preflight.add_argument("--queries", help="Comma-separated pilot query IDs")
    preflight.add_argument("--providers", help="Comma-separated provider names")
    preflight.add_argument("--languages", help="Comma-separated EN/ZH languages")
    preflight.add_argument(
        "--check-connectivity",
        action="store_true",
        help="Call non-generation provider endpoints to verify credentials/model access",
    )
    preflight.set_defaults(func=cmd_preflight)

    plan = subparsers.add_parser("plan", help="Print an exact dry-run task plan")
    plan.add_argument("--queries", help="Comma-separated pilot query IDs")
    plan.add_argument("--providers", help="Comma-separated provider names")
    plan.add_argument("--languages", help="Comma-separated EN/ZH languages")
    plan.add_argument("--run-id")
    plan.set_defaults(func=cmd_plan)

    run = subparsers.add_parser("run", help="Execute a new benchmark run")
    run.add_argument("--queries", help="Comma-separated pilot query IDs")
    run.add_argument("--providers", help="Comma-separated provider names")
    run.add_argument("--languages", help="Comma-separated EN/ZH languages")
    run.add_argument("--run-id")
    run.add_argument("--confirm", action="store_true", help="Confirm live API requests")
    run.add_argument(
        "--allow-over-limit",
        action="store_true",
        help="Explicitly override provider request ceilings",
    )
    run.set_defaults(func=cmd_run)

    resume = subparsers.add_parser("resume", help="Resume a prior run from its workbook ledger")
    resume.add_argument("--queries", help="Must match the original query selection")
    resume.add_argument("--providers", help="Must match the original provider selection")
    resume.add_argument("--languages", help="Must match the original language selection")
    resume.add_argument("--run-id", required=True)
    resume.add_argument("--confirm", action="store_true", help="Confirm additional live API requests")
    resume.add_argument("--allow-over-limit", action="store_true")
    resume.add_argument(
        "--retry-uncertain",
        action="store_true",
        help="Explicitly retry attempts whose delivery status was ambiguous",
    )
    resume.set_defaults(func=cmd_resume)

    status = subparsers.add_parser("status", help="Show workbook-derived run status")
    status.add_argument("--run-id", required=True)
    status.set_defaults(func=cmd_status)

    attempts = subparsers.add_parser("attempts", help="Show recorded attempts for a run")
    attempts.add_argument("--run-id", required=True)
    attempts.add_argument("--failed-only", action="store_true")
    attempts.set_defaults(func=cmd_attempts)

    diagnose = subparsers.add_parser(
        "diagnose", help="Show actionable diagnostics for unsuccessful attempts"
    )
    diagnose.add_argument("--run-id", required=True)
    diagnose.set_defaults(func=cmd_diagnose)

    clone = subparsers.add_parser(
        "clone-failed",
        help="Create a new run containing only eligible incomplete tasks",
    )
    clone.add_argument("--from-run", required=True)
    clone.add_argument("--new-run-id", required=True)
    clone.add_argument("--include-uncertain", action="store_true")
    clone.add_argument("--allow-over-limit", action="store_true")
    clone.add_argument("--confirm", action="store_true")
    clone.set_defaults(func=cmd_clone_failed)

    export = subparsers.add_parser("export", help="Export one run's results to UTF-8 CSV")
    export.add_argument("--run-id", required=True)
    export.add_argument("--output", required=True)
    export.set_defaults(func=cmd_export)

    quality = subparsers.add_parser(
        "quality", help="Run read-only API workbook/artifact integrity checks"
    )
    quality.add_argument("--run-id", required=True)
    quality.add_argument("--output", help="Optional CSV report path")
    quality.set_defaults(func=cmd_quality)

    review_auto = subparsers.add_parser(
        "review-auto",
        help="Deterministically review previously collected pending answers; no API calls",
    )
    review_auto.add_argument("--run-id", required=True)
    review_auto.set_defaults(func=cmd_review_auto)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (
        BenchmarkConfigError,
        PlanningError,
        ApiWorkbookError,
        NormalizationError,
        ArtifactStoreError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
