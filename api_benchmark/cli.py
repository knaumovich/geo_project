"""Guarded command-line interface for planning and running API benchmarks."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from config import load_settings

from .config import BenchmarkConfigError, load_benchmark_config
from .planner import PlanningError, build_run_plan
from .providers import GeminiProvider, GroqProvider, ZhipuAIProvider
from .runner import BenchmarkRunner, configure_api_logging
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
            f"{provider.api_key_env}={'configured' if present else 'MISSING'}"
        )
        if not present:
            missing.append(provider.api_key_env)
    aliases = load_settings().all_company_aliases
    print(
        "Company aliases: "
        + (f"configured ({len(aliases)})" if aliases else "MISSING")
    )
    if not aliases:
        missing.append("TARGET_COMPANY/COMPANY_ALIASES")
    if missing:
        print("Missing required configuration: " + ", ".join(missing))
        return 2
    print("Preflight passed. No API request was made.")
    return 0


def cmd_plan(args) -> int:
    config = _load(args)
    plan = _plan(config, args)
    print(f"Run ID: {plan.run_id}")
    print(f"Profile: {plan.profile}")
    print(f"Source SHA256: {plan.source_workbook_sha256}")
    print(f"Requests: {plan.request_count}")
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


def cmd_run(args) -> int:
    if not args.confirm:
        print(
            "Refusing to make live API requests without --confirm. Run `plan` first."
        )
        return 2
    config = _load(args)
    plan = _plan(config, args)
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
    )

    def progress(result_id: str, current: int, total: int) -> None:
        print(f"[{current}/{total}] {result_id}")

    summary = asyncio.run(runner.run(plan, progress=progress))
    print(json.dumps(summary, indent=2))
    return 0 if summary["status"] == "completed" else 1


def cmd_status(args) -> int:
    config = _load(args)
    summary = ApiWorkbook(config.output_workbook).status(args.run_id)
    print(json.dumps(summary, indent=2))
    return 0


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
    )

    def progress(result_id: str, current: int, total: int) -> None:
        print(f"[{current}/{total}] {result_id}")

    summary = asyncio.run(
        runner.run(plan, progress=progress, retry_uncertain=args.retry_uncertain)
    )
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Automated GEO API benchmark")
    parser.add_argument("--config", help="Path to API benchmark TOML configuration")
    subparsers = parser.add_subparsers(dest="command", required=True)

    preflight = subparsers.add_parser("preflight", help="Validate configuration without API calls")
    preflight.add_argument("--queries", help="Comma-separated pilot query IDs")
    preflight.add_argument("--providers", help="Comma-separated provider names")
    preflight.add_argument("--languages", help="Comma-separated EN/ZH languages")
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
    run.set_defaults(func=cmd_run)

    resume = subparsers.add_parser("resume", help="Resume a prior run from its workbook ledger")
    resume.add_argument("--queries", help="Must match the original query selection")
    resume.add_argument("--providers", help="Must match the original provider selection")
    resume.add_argument("--languages", help="Must match the original language selection")
    resume.add_argument("--run-id", required=True)
    resume.add_argument("--confirm", action="store_true", help="Confirm additional live API requests")
    resume.add_argument(
        "--retry-uncertain",
        action="store_true",
        help="Explicitly retry attempts whose delivery status was ambiguous",
    )
    resume.set_defaults(func=cmd_resume)

    status = subparsers.add_parser("status", help="Show workbook-derived run status")
    status.add_argument("--run-id", required=True)
    status.set_defaults(func=cmd_status)

    export = subparsers.add_parser("export", help="Export one run's results to UTF-8 CSV")
    export.add_argument("--run-id", required=True)
    export.add_argument("--output", required=True)
    export.set_defaults(func=cmd_export)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (BenchmarkConfigError, PlanningError, ApiWorkbookError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
