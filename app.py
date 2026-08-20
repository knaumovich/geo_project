"""Streamlit entry point for the local GEO response collection workflow."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import re
from datetime import date
from pathlib import Path

import streamlit as st

from config import Settings, load_settings
from excel_manager import ExcelManager, ResultUpdate, WorkbookError
from normalization import CompetitorNormalizer, NormalizationError
from quality_checks import QualityIssue, run_quality_checks
from response_parser import detect_company_mention, extract_domains
from task_manager import GeoTask, TaskStatus, calculate_progress, next_incomplete_task
from utils import (
    ArtifactError,
    append_problem,
    configure_logging,
    load_problem_rows,
    load_raw_response,
    normalize_semicolon_list,
    preserve_raw_response,
    project_relative_path,
    store_screenshot,
)
from api_benchmark.config import BenchmarkConfigError, load_benchmark_config
from api_benchmark.citations import domains_from_urls
from api_benchmark.diagnostics import diagnose_attempts
from api_benchmark.planner import PlanningError, build_run_plan
from api_benchmark.quality import ApiQualityIssue, run_api_quality_checks
from api_benchmark.ui_jobs import (
    UiJobError,
    clone_arguments,
    connectivity_arguments,
    provider_limit_violations,
    refresh_ui_job,
    resume_arguments,
    review_arguments,
    run_arguments,
    start_ui_job,
    tail_job_log,
    unique_run_id,
)
from api_benchmark.workbook import ApiWorkbook, ApiWorkbookError


LOGGER = logging.getLogger("geo_monitor")
POSITION_OPTIONS = ["N/A", "Mention only", *[str(number) for number in range(1, 11)]]


def _show_progress(progress: dict[str, object]) -> None:
    st.subheader("Current progress")
    overall, rows = st.columns(2)
    overall.metric(
        "Responses completed",
        f"{progress['completed_responses']} / {progress['total_responses']}",
    )
    rows.metric(
        "Test rows fully completed",
        f"{progress['fully_completed_rows']} / {progress['total_rows']}",
    )

    platform_columns = st.columns(3)
    by_platform = progress["by_platform"]
    for column, platform in zip(platform_columns, ("ChatGPT", "DeepSeek", "Perplexity")):
        item = by_platform[platform]
        column.metric(platform, f"{item['completed']} / {item['total']}")

    language_columns = st.columns(2)
    by_language = progress["by_language"]
    language_columns[0].metric(
        "English", f"{by_language['EN']['completed']} / {by_language['EN']['total']}"
    )
    language_columns[1].metric(
        "Chinese", f"{by_language['ZH']['completed']} / {by_language['ZH']['total']}"
    )


def _show_task(task: GeoTask) -> None:
    st.subheader("Current task")
    first, second, third = st.columns(3)
    first.markdown(f"**Test ID**  \n{task.test_id}")
    first.markdown(f"**Query**  \n{task.query_id}")
    second.markdown(f"**Platform**  \n{task.platform}")
    second.markdown(f"**Language**  \n{task.language_name}")
    third.markdown(f"**Topic**  \n{task.topic}")

    st.markdown("**Exact prompt**")
    st.code(task.prompt, language=None, wrap_lines=True)
    st.caption("Use the copy icon in the prompt box, then paste this text without changes.")


def _clear_analysis_for(task: GeoTask | None = None) -> None:
    analysis = st.session_state.get("analysis")
    if analysis and (task is None or analysis.get("task_key") == task.key):
        del st.session_state["analysis"]


def _review_keys(task: GeoTask) -> dict[str, str]:
    prefix = f"review_{task.key}"
    return {
        "mentioned": f"{prefix}_mentioned",
        "position": f"{prefix}_position",
        "competitors": f"{prefix}_competitors",
        "citations": f"{prefix}_citations",
        "notes": f"{prefix}_notes",
        "apply_normalization": f"{prefix}_apply_normalization",
    }


def _open_problem_count(settings: Settings) -> int:
    try:
        return sum(
            str(row.get("status", "open")).strip().casefold() == "open"
            for row in load_problem_rows(settings.logs_dir)
        )
    except ArtifactError as exc:
        st.sidebar.warning(str(exc))
        return 0


def _choose_task(
    statuses: list[TaskStatus], skipped_tasks: set[str], settings: Settings
) -> GeoTask | None:
    incomplete = [status for status in statuses if not status.completed]
    incomplete_by_key = {status.task.key: status.task for status in incomplete}

    st.sidebar.subheader("Task navigation")
    open_problems = _open_problem_count(settings)
    st.sidebar.caption(
        f"{len(incomplete)} incomplete response(s) · {open_problems} open problem(s)"
    )
    query_filter = st.sidebar.selectbox(
        "Query filter", ["All", *sorted({item.task.query_id for item in incomplete})]
    )
    platform_filter = st.sidebar.selectbox(
        "Platform filter", ["All", "ChatGPT", "DeepSeek", "Perplexity"]
    )
    language_filter = st.sidebar.selectbox(
        "Language filter", ["All", "English", "Chinese"]
    )

    filtered = [
        status
        for status in incomplete
        if (query_filter == "All" or status.task.query_id == query_filter)
        and (platform_filter == "All" or status.task.platform == platform_filter)
        and (language_filter == "All" or status.task.language_name == language_filter)
    ]
    if filtered:
        options = [status.task.key for status in filtered]
        labels = {
            status.task.key: (
                f"{status.task.key} — {status.task.topic}"
                + (" [skipped]" if status.task.key in skipped_tasks else "")
            )
            for status in filtered
        }
        selected_key = st.sidebar.selectbox(
            "Open incomplete task", options, format_func=lambda key: labels[key]
        )
        if st.sidebar.button("Open selected task", width="stretch"):
            st.session_state["manual_task_key"] = selected_key
            skipped_tasks.discard(selected_key)
            _clear_analysis_for()
            st.rerun()
    else:
        st.sidebar.info("No incomplete tasks match these filters.")

    if st.sidebar.button("Return to first incomplete", width="stretch"):
        st.session_state.pop("manual_task_key", None)
        skipped_tasks.clear()
        _clear_analysis_for()
        st.rerun()

    manual_key = st.session_state.get("manual_task_key")
    if manual_key in incomplete_by_key:
        return incomplete_by_key[manual_key]
    st.session_state.pop("manual_task_key", None)
    return next_incomplete_task(statuses, skipped_tasks)


def _issues_csv(issues: list[QualityIssue]) -> str:
    output = io.StringIO()
    fieldnames = ["severity", "code", "task", "query", "platform", "language", "message"]
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(issue.as_dict() for issue in issues)
    return output.getvalue()


def _api_issues_csv(issues: list[ApiQualityIssue]) -> str:
    output = io.StringIO()
    fieldnames = ["severity", "code", "run_id", "result_id", "provider", "message"]
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(issue.as_dict() for issue in issues)
    return output.getvalue()


def _review_list(value: str) -> list[str]:
    return [item.strip() for item in re.split(r"[;\n]+", value) if item.strip()]


def _show_data_quality(manager: ExcelManager, settings: Settings) -> None:
    st.subheader("Data quality")
    st.caption(
        "Read-only checks against Excel and preserved raw responses. No workbook cells "
        "or artifacts are changed from this view."
    )
    try:
        records = manager.load_response_records()
        issues = run_quality_checks(
            records,
            settings.raw_responses_dir,
            settings.logs_dir / "problems.csv",
        )
    except WorkbookError as exc:
        st.error(str(exc))
        return

    error_count = sum(issue.severity == "error" for issue in issues)
    warning_count = sum(issue.severity == "warning" for issue in issues)
    info_count = sum(issue.severity == "info" for issue in issues)
    columns = st.columns(3)
    columns[0].metric("Errors", error_count)
    columns[1].metric("Warnings", warning_count)
    columns[2].metric("Information", info_count)

    severities = st.multiselect(
        "Severity", ["error", "warning", "info"], default=["error", "warning", "info"]
    )
    platforms = st.multiselect(
        "Platform",
        ["ChatGPT", "DeepSeek", "Perplexity"],
        default=["ChatGPT", "DeepSeek", "Perplexity"],
    )
    languages = st.multiselect("Language", ["EN", "ZH"], default=["EN", "ZH"])
    filtered = [
        issue
        for issue in issues
        if issue.severity in severities
        and (not issue.platform or issue.platform in platforms)
        and (not issue.language or issue.language in languages)
    ]

    if filtered:
        st.dataframe(
            [issue.as_dict() for issue in filtered],
            width="stretch",
            hide_index=True,
        )
    else:
        st.success("No quality issues match the selected filters.")
    st.download_button(
        "Download quality report CSV",
        data=_issues_csv(filtered),
        file_name="geo_quality_report.csv",
        mime="text/csv",
    )


@st.fragment(run_every="3s")
def _show_api_job_monitor(config) -> None:
    """Render process state while workbook-derived progress remains authoritative."""
    try:
        job = refresh_ui_job(config)
    except UiJobError as exc:
        st.error(str(exc))
        return
    if job is None:
        return
    with st.container(border=True):
        st.markdown("**Background API job**")
        identity, process, outcome = st.columns(3)
        identity.metric("Action", job.action)
        process.metric("Process", "Running" if job.active else "Finished")
        outcome.metric(
            "Exit code",
            "—" if job.exit_code is None else str(job.exit_code),
        )
        if job.run_id:
            st.caption(f"Run ID: {job.run_id}")
            try:
                ledger = ApiWorkbook(config.output_workbook)
                if job.run_id in ledger.list_runs():
                    status = ledger.status(job.run_id)
                    planned = int(status["planned"])
                    completed = int(status["completed"])
                    st.progress(
                        completed / planned if planned else 0.0,
                        text=f"Responses saved: {completed} / {planned}",
                    )
                    progress_columns = st.columns(3)
                    progress_columns[0].metric(
                        "Failed attempts", status["failed_attempts"]
                    )
                    progress_columns[1].metric(
                        "Uncertain attempts", status["uncertain_attempts"]
                    )
                    progress_columns[2].metric("Run state", status["status"])
            except ApiWorkbookError as exc:
                st.warning(str(exc))
        if job.status == "completed":
            st.success("The background operation finished successfully.")
        elif job.status in {"failed", "failed_to_start", "interrupted"}:
            st.error(job.message or "The background operation did not finish successfully.")
        try:
            output = tail_job_log(job)
        except UiJobError as exc:
            st.warning(str(exc))
            output = ""
        with st.expander("Background job output", expanded=not job.active):
            st.code(output or "Waiting for output…", language=None)
        if not job.active and st.button(
            "Refresh run list", key=f"refresh_job_{job.job_id}"
        ):
            st.rerun(scope="app")


def _show_api_benchmark() -> None:
    st.subheader("Automated API benchmark")
    st.caption(
        "Plan, start, monitor, resume, and review the separate API experiment. "
        "Long operations run in a local background worker and survive page refreshes."
    )
    try:
        config = load_benchmark_config()
    except BenchmarkConfigError as exc:
        st.error(str(exc))
        return

    ledger = ApiWorkbook(config.output_workbook)
    _show_api_job_monitor(config)
    try:
        current_job = refresh_ui_job(config)
    except UiJobError as exc:
        st.error(str(exc))
        current_job = None
    job_active = bool(current_job and current_job.active)
    if job_active:
        st.info(
            "One background operation is active. Start and resume controls remain "
            "locked until it finishes."
        )

    settings = load_settings()
    try:
        competitor_alias_count = CompetitorNormalizer.from_csv(
            settings.competitor_aliases_path
        ).mapping_count
    except NormalizationError as exc:
        st.error(str(exc))
        return
    if competitor_alias_count == 0:
        st.warning(
            "Competitor alias configuration is empty. API answers will still be "
            "collected, but competitor checks will be routed to human review."
        )

    query_options = [f"Q{number:02d}" for number in range(1, 31)]
    selected_queries = st.multiselect(
        "Queries", query_options, default=["Q01"], help="Start with a small pilot."
    )
    selected_providers = st.multiselect(
        "Providers",
        [provider.name for provider in config.providers],
        default=[provider.name for provider in config.providers],
    )
    selected_languages = st.multiselect(
        "Languages", list(config.languages), default=["EN"]
    )
    if not selected_queries or not selected_providers or not selected_languages:
        st.info("Choose at least one query, provider, and language to build a plan.")
        return

    try:
        plan = build_run_plan(
            config,
            run_id="DRY-RUN",
            query_ids=set(selected_queries),
            provider_names=set(selected_providers),
            languages=set(selected_languages),
        )
    except PlanningError as exc:
        st.error(str(exc))
        return

    count, source, output = st.columns(3)
    count.metric("Planned API calls", plan.request_count)
    source.metric("Queries", len(selected_queries))
    output.metric("Result workbook", config.output_workbook.name)

    st.markdown("**Provider configuration**")
    provider_rows = []
    missing_keys = []
    for provider in config.all_providers or config.providers:
        configured = bool(provider.api_key())
        provider_rows.append(
            {
                "Provider": provider.name,
                "Enabled": "Yes" if provider.enabled else "No",
                "Model": provider.model,
                "Search mode": provider.search_mode,
                "Request ceiling": provider.max_requests_per_run,
                "API key": "Configured" if configured else "Missing",
            }
        )
        if provider.enabled and provider.name in selected_providers and not configured:
            missing_keys.append(provider.api_key_env)
    st.dataframe(provider_rows, hide_index=True, width="stretch")
    if missing_keys:
        st.warning(
            "Add these variables to .env before a live run: " + ", ".join(missing_keys)
        )
    if not settings.all_company_aliases:
        st.warning(
            "Configure TARGET_COMPANY/COMPANY_ALIASES before starting API calls."
        )

    violations = provider_limit_violations(config, plan)
    if violations:
        st.warning("Provider request ceiling exceeded: " + "; ".join(violations))

    st.markdown("**Preflight**")
    if not missing_keys and settings.all_company_aliases:
        st.success(
            "Local preflight passed: source workbook, prompt plan, target aliases, "
            "and selected API-key variables are available."
        )
    st.caption(
        "Connectivity checks contact provider model/tokenizer endpoints but do not "
        "generate benchmark answers or write result rows."
    )
    if st.button(
        "Check selected provider connectivity",
        disabled=job_active or bool(missing_keys) or not settings.all_company_aliases,
        width="stretch",
    ):
        try:
            start_ui_job(
                config,
                action="connectivity",
                run_id="",
                cli_arguments=connectivity_arguments(
                    selected_queries, selected_providers, selected_languages
                ),
            )
            st.rerun()
        except UiJobError as exc:
            st.error(str(exc))

    st.markdown("**Dry-run tasks**")
    st.dataframe(
        [
            {
                "Result ID": task.result_id,
                "Query": task.query_id,
                "Provider": task.provider,
                "Language": task.language,
                "Prompt SHA256": task.prompt_sha256,
            }
            for task in plan.tasks
        ],
        hide_index=True,
        width="stretch",
    )

    st.markdown("**Start this plan**")
    allow_over_limit = False
    if violations:
        allow_over_limit = st.checkbox(
            "I explicitly approve exceeding the configured provider request ceiling",
            key="api_allow_over_limit",
        )
    confirm_run = st.checkbox(
        f"I confirm that this will send {plan.request_count} live API request(s) "
        "and may consume quota or incur charges",
        key="api_confirm_new_run",
    )
    start_blocked = (
        job_active
        or bool(missing_keys)
        or not settings.all_company_aliases
        or not confirm_run
        or (bool(violations) and not allow_over_limit)
    )
    if st.button(
        "Start API benchmark",
        type="primary",
        disabled=start_blocked,
        width="stretch",
    ):
        try:
            run_id = unique_run_id(config, ledger.list_runs())
            start_ui_job(
                config,
                action="run",
                run_id=run_id,
                cli_arguments=run_arguments(
                    run_id,
                    selected_queries,
                    selected_providers,
                    selected_languages,
                    allow_over_limit=allow_over_limit,
                ),
            )
            st.session_state["api_started_run"] = run_id
            st.rerun()
        except (ApiWorkbookError, UiJobError) as exc:
            st.error(str(exc))

    with st.expander("CLI fallback"):
        query_arg = ",".join(selected_queries)
        provider_arg = ",".join(selected_providers)
        language_arg = ",".join(selected_languages)
        st.code(
            "python -m api_benchmark.cli plan "
            f'--queries {query_arg} --providers "{provider_arg}" '
            f"--languages {language_arg}",
            language="bash",
        )

    try:
        run_ids = ledger.list_runs()
        if run_ids:
            st.divider()
            st.markdown("**Existing runs**")
            selected_run = st.selectbox("Run ID", list(reversed(run_ids)))
            run_status = ledger.status(selected_run)
            review_progress = ledger.review_progress(selected_run)
            run_status["review"] = review_progress
            run_status["by_provider"] = ledger.provider_progress(selected_run)
            st.json(run_status)
            selection = ledger.run_selection(selected_run)
            configured_by_name = {
                provider.name: provider
                for provider in (config.all_providers or config.providers)
            }
            disabled_run_providers = sorted(
                provider
                for provider in selection["providers"]
                if provider not in {item.name for item in config.providers}
            )
            missing_run_keys = sorted(
                configured_by_name[provider].api_key_env
                for provider in selection["providers"]
                if provider in configured_by_name
                and not configured_by_name[provider].api_key()
            )
            if disabled_run_providers:
                st.warning(
                    "Enable these providers in api_benchmark.toml before resuming: "
                    + ", ".join(disabled_run_providers)
                )
            if missing_run_keys:
                st.warning(
                    "Keys required to resume this run are missing: "
                    + ", ".join(missing_run_keys)
                )
            run_limit_violations = [
                (
                    f"{provider}: {values['planned']} planned, limit "
                    f"{configured_by_name[provider].max_requests_per_run}"
                )
                for provider, values in run_status["by_provider"].items()
                if provider in configured_by_name
                and int(values["planned"])
                > configured_by_name[provider].max_requests_per_run
            ]
            allow_existing_over_limit = False
            if run_limit_violations:
                st.warning(
                    "This saved run exceeds current provider ceilings: "
                    + "; ".join(run_limit_violations)
                )
                allow_existing_over_limit = st.checkbox(
                    "I explicitly approve the ceiling override for this run operation",
                    key=f"api_existing_over_limit_{selected_run}",
                )

            st.markdown("**Run operations**")
            if str(run_status["status"]) != "completed":
                retry_uncertain = st.checkbox(
                    "Explicitly retry uncertain requests",
                    help=(
                        "Use only after checking the provider dashboard; an uncertain "
                        "request may already have consumed quota."
                    ),
                    key=f"api_retry_uncertain_{selected_run}",
                )
                confirm_resume = st.checkbox(
                    "I confirm that Resume may send additional live API requests",
                    key=f"api_confirm_resume_{selected_run}",
                )
                if st.button(
                    "Resume incomplete run",
                    disabled=(
                        job_active
                        or not confirm_resume
                        or bool(missing_run_keys)
                        or bool(disabled_run_providers)
                        or not settings.all_company_aliases
                        or (
                            bool(run_limit_violations)
                            and not allow_existing_over_limit
                        )
                    ),
                    width="stretch",
                    key=f"api_resume_{selected_run}",
                ):
                    try:
                        start_ui_job(
                            config,
                            action="resume",
                            run_id=selected_run,
                            cli_arguments=resume_arguments(
                                selected_run,
                                retry_uncertain=retry_uncertain,
                                allow_over_limit=allow_existing_over_limit,
                            ),
                        )
                        st.rerun()
                    except UiJobError as exc:
                        st.error(str(exc))

                with st.expander("Clone remaining tasks into a fresh run"):
                    include_uncertain = st.checkbox(
                        "Include uncertain requests in the clone",
                        key=f"api_clone_uncertain_{selected_run}",
                    )
                    confirm_clone = st.checkbox(
                        "I confirm that the cloned run may send live API requests",
                        key=f"api_confirm_clone_{selected_run}",
                    )
                    if st.button(
                        "Clone and run remaining tasks",
                        disabled=(
                            job_active
                            or not confirm_clone
                            or bool(missing_run_keys)
                            or bool(disabled_run_providers)
                            or not settings.all_company_aliases
                            or (
                                bool(run_limit_violations)
                                and not allow_existing_over_limit
                            )
                        ),
                        width="stretch",
                        key=f"api_clone_{selected_run}",
                    ):
                        try:
                            new_run_id = unique_run_id(config, run_ids)
                            start_ui_job(
                                config,
                                action="clone",
                                run_id=new_run_id,
                                cli_arguments=clone_arguments(
                                    selected_run,
                                    new_run_id,
                                    include_uncertain=include_uncertain,
                                    allow_over_limit=allow_existing_over_limit,
                                ),
                            )
                            st.rerun()
                        except UiJobError as exc:
                            st.error(str(exc))

            if st.button(
                "Run deterministic review on pending answers",
                disabled=job_active or not settings.all_company_aliases,
                width="stretch",
                key=f"api_auto_review_{selected_run}",
                help="This does not contact any AI provider.",
            ):
                try:
                    start_ui_job(
                        config,
                        action="review",
                        run_id=selected_run,
                        cli_arguments=review_arguments(selected_run),
                    )
                    st.rerun()
                except UiJobError as exc:
                    st.error(str(exc))

            diagnostics = diagnose_attempts(ledger.attempt_rows(selected_run))
            if diagnostics:
                with st.expander("Attempt diagnostics"):
                    st.dataframe(diagnostics, hide_index=True, width="stretch")
            results = ledger.result_rows(selected_run)
            if results:
                st.markdown("**Review collected API responses**")
                collected, automatic, human, pending = st.columns(4)
                collected.metric("Collected", review_progress["collected"])
                automatic.metric("Auto-reviewed", review_progress["auto_reviewed"])
                human.metric("Human-reviewed", review_progress["human_reviewed"])
                pending.metric("Needs review", review_progress["needs_review"])
                pending_only = st.checkbox(
                    "Show pending review only",
                    value=True,
                    key=f"api_pending_{selected_run}",
                )
                review_rows = [
                    row
                    for row in results
                    if not pending_only
                    or str(row.get("Review Status") or "")
                    in {"", "pending", "needs_review"}
                ]
                if not review_rows:
                    st.success("All collected responses in this run are reviewed.")
                else:
                    selected_result_id = st.selectbox(
                        "API result",
                        [str(row["Result ID"]) for row in review_rows],
                        key=f"api_result_{selected_run}_{pending_only}",
                    )
                    row = next(
                        item for item in review_rows
                        if str(item["Result ID"]) == selected_result_id
                    )
                    st.caption(
                        f"{row['Query ID']} · {row['Provider']} · {row['Language']} · "
                        f"{row['Model']} · search={row['Search Mode']}"
                    )
                    review_status = str(row.get("Review Status") or "pending")
                    review_confidence = str(row.get("Review Confidence") or "legacy")
                    st.caption(
                        f"Review: {review_status} · confidence={review_confidence} · "
                        f"method={row.get('Review Method') or 'legacy'}"
                    )
                    st.markdown("**Exact prompt**")
                    st.code(str(row.get("Prompt") or ""), language=None, wrap_lines=True)
                    st.text_area(
                        "Preserved API answer",
                        value=str(row.get("Answer") or ""),
                        height=260,
                        disabled=True,
                        key=f"api_answer_{selected_result_id}",
                    )
                    evidence_value = str(row.get("Review Evidence Path") or "").strip()
                    if evidence_value:
                        evidence_path = Path(evidence_value)
                        if not evidence_path.is_absolute():
                            evidence_path = config.config_path.parent.parent / evidence_path
                        with st.expander("Deterministic review evidence"):
                            try:
                                evidence_payload = json.loads(
                                    evidence_path.read_text(encoding="utf-8")
                                )
                                st.json(evidence_payload.get("review", evidence_payload))
                            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                                st.warning(f"Could not read review evidence: {exc}")
                    with st.form(f"api_review_form_{selected_result_id}"):
                        current_mention = str(row.get("Company Mentioned?") or "No")
                        mentioned = st.radio(
                            "Company mentioned",
                            ["Yes", "No"],
                            index=0 if current_mention == "Yes" else 1,
                            horizontal=True,
                        )
                        current_position = str(row.get("Position") or "")
                        if current_position not in POSITION_OPTIONS:
                            current_position = "Mention only" if mentioned == "Yes" else "N/A"
                        position = st.selectbox(
                            "Company position",
                            POSITION_OPTIONS,
                            index=POSITION_OPTIONS.index(current_position),
                        )
                        competitors = st.text_area(
                            "Competitors",
                            value=str(row.get("Competitors") or "").replace("; ", "\n"),
                        )
                        citations = st.text_area(
                            "Citations / URLs",
                            value=str(row.get("Citations") or "").replace("; ", "\n"),
                        )
                        notes = st.text_area(
                            "Review notes", value=str(row.get("Review Notes") or "")
                        )
                        submitted = st.form_submit_button("Save review & next", type="primary")
                    if submitted:
                        try:
                            citation_urls = _review_list(citations)
                            ledger.update_result_review(
                                selected_run,
                                selected_result_id,
                                company_mentioned=mentioned,
                                position=position,
                                competitors="; ".join(_review_list(competitors)),
                                citations="; ".join(citation_urls),
                                citation_domains="; ".join(domains_from_urls(citation_urls)),
                                notes=notes.strip(),
                            )
                            st.success(f"Reviewed {selected_result_id}.")
                            st.rerun()
                        except ApiWorkbookError as exc:
                            st.error(str(exc))

                st.markdown("**API data quality**")
                quality_issues = run_api_quality_checks(
                    ledger, config.config_path.parent.parent, selected_run
                )
                quality_columns = st.columns(3)
                quality_columns[0].metric(
                    "Errors", sum(issue.severity == "error" for issue in quality_issues)
                )
                quality_columns[1].metric(
                    "Warnings", sum(issue.severity == "warning" for issue in quality_issues)
                )
                quality_columns[2].metric(
                    "Information", sum(issue.severity == "info" for issue in quality_issues)
                )
                if quality_issues:
                    with st.expander("Show quality issues"):
                        st.dataframe(
                            [issue.as_dict() for issue in quality_issues],
                            hide_index=True,
                            width="stretch",
                        )
                else:
                    st.success("No API workbook or artifact integrity issues found.")
                st.download_button(
                    "Download API quality report CSV",
                    data=_api_issues_csv(quality_issues),
                    file_name=f"{selected_run}-quality.csv",
                    mime="text/csv",
                )
        else:
            st.info("No API run ledger exists yet. A confirmed CLI run creates it.")
    except ApiWorkbookError as exc:
        st.error(str(exc))


def _load_normalizer(settings: Settings) -> CompetitorNormalizer:
    try:
        normalizer = CompetitorNormalizer.from_csv(settings.competitor_aliases_path)
    except NormalizationError as exc:
        st.warning(f"Competitor aliases were not loaded: {exc}")
        return CompetitorNormalizer()
    st.sidebar.caption(
        f"Competitor aliases: {normalizer.mapping_count} mapping(s) from "
        f"{settings.competitor_aliases_path.name}"
    )
    return normalizer


def _show_collector(
    manager: ExcelManager,
    settings: Settings,
    statuses: list[TaskStatus],
    normalizer: CompetitorNormalizer,
) -> None:
    if "skipped_tasks" not in st.session_state:
        st.session_state["skipped_tasks"] = set()
    skipped_tasks: set[str] = st.session_state["skipped_tasks"]
    task = _choose_task(statuses, skipped_tasks, settings)

    if task is None:
        remaining = [status for status in statuses if not status.completed]
        if not remaining:
            st.success("All 180 GEO responses are complete.")
            return
        st.info(
            f"All {len(remaining)} remaining task(s) were skipped in this app session. "
            "They remain available through Task navigation."
        )
        return

    if st.session_state.get("opened_task") != task.key:
        LOGGER.info("Task opened: %s", task.key)
        st.session_state["opened_task"] = task.key
        try:
            st.session_state["opened_fingerprint"] = manager.fingerprint()
        except WorkbookError as exc:
            st.error(str(exc))
            return

    if flash := st.session_state.pop("flash_message", None):
        st.success(flash)

    _show_task(task)
    response_key = f"response_{task.key}"
    upload_key = f"screenshot_{task.key}"
    replace_key = f"replace_{task.key}"

    try:
        preserved_response = load_raw_response(task, settings.raw_responses_dir)
    except ArtifactError as exc:
        st.error(str(exc))
        preserved_response = None
    current_response = st.session_state.get(response_key, "")
    if preserved_response is not None:
        st.info(
            f"A preserved raw response exists for this incomplete task: "
            f"raw_responses/{task.artifact_stem}.txt"
        )
        if not current_response:
            if st.button("Load preserved response", width="stretch"):
                st.session_state[response_key] = preserved_response
                st.rerun()
        elif current_response == preserved_response:
            st.caption("The text area matches the preserved raw response.")
        else:
            st.warning(
                "The text area differs from the preserved response. Replacement requires "
                "the explicit confirmation checkbox below."
            )

    response = st.text_area(
        "Paste AI response",
        height=300,
        key=response_key,
        placeholder="Paste the first response returned by the specified platform.",
    )
    uploaded = st.file_uploader(
        "Upload screenshot (optional)",
        type=["png", "jpg", "jpeg"],
        key=upload_key,
        help="Accepted formats: PNG, JPG, JPEG. Screenshots are optional.",
    )
    allow_replace = st.checkbox(
        "Confirm replacement if a raw response or screenshot already exists for this task",
        key=replace_key,
    )

    if st.button("Analyze response", type="primary", width="stretch"):
        if not response.strip():
            st.error("Paste a non-empty AI response before analyzing.")
        else:
            try:
                raw_path = preserve_raw_response(
                    task, response, settings.raw_responses_dir, allow_replace=allow_replace
                )
                mentioned = detect_company_mention(response, settings.all_company_aliases)
                domains = extract_domains(response)
                response_hash = hashlib.sha256(response.encode("utf-8")).hexdigest()
                st.session_state["analysis"] = {
                    "task_key": task.key,
                    "response": response,
                    "response_hash": response_hash,
                    "raw_path": str(raw_path),
                }
                keys = _review_keys(task)
                st.session_state[keys["mentioned"]] = mentioned
                st.session_state[keys["position"]] = (
                    "Mention only" if mentioned == "Yes" else "N/A"
                )
                st.session_state[keys["citations"]] = "\n".join(domains)
                st.session_state.setdefault(keys["competitors"], "")
                existing_notes = next(
                    status.existing_notes for status in statuses if status.task.key == task.key
                )
                st.session_state.setdefault(keys["notes"], existing_notes)
                LOGGER.info("Response analyzed: %s", task.key)
                st.rerun()
            except ArtifactError as exc:
                LOGGER.exception("Raw response preservation error for %s", task.key)
                st.error(str(exc))

    analysis = st.session_state.get("analysis")
    if analysis and analysis.get("task_key") == task.key:
        st.divider()
        st.subheader("Review before save")
        if analysis["response"] != response:
            st.warning("The pasted response changed after analysis. Analyze it again before saving.")

        keys = _review_keys(task)
        mentioned = st.radio(
            "Company mentioned", options=["Yes", "No"], horizontal=True, key=keys["mentioned"]
        )
        position = st.selectbox(
            "Company position", options=POSITION_OPTIONS, key=keys["position"]
        )
        competitors = st.text_area(
            "Competitors",
            key=keys["competitors"],
            placeholder="One company per line or separated by semicolons",
        )
        apply_normalization = st.checkbox(
            "Apply configured competitor aliases on save",
            value=True,
            disabled=normalizer.mapping_count == 0,
            key=keys["apply_normalization"],
        )
        normalized_competitors = normalizer.normalize_many(competitors)
        if apply_normalization and normalized_competitors.changed:
            st.info(f"Competitors will be saved as: {normalized_competitors.excel_value}")
        if normalizer.mapping_count and normalized_competitors.unmapped_names:
            st.caption(
                "Unmapped names will be preserved unchanged: "
                + "; ".join(normalized_competitors.unmapped_names)
            )

        citations = st.text_area(
            "Citations / Domains",
            key=keys["citations"],
            placeholder="One domain per line or separated by semicolons",
        )
        notes = st.text_area("Notes", key=keys["notes"])

        if uploaded is None:
            st.caption("No screenshot is selected. Saving without a screenshot is allowed.")

        if st.button("Save & Next", type="primary", width="stretch"):
            if analysis["response"] != response:
                st.error("Analyze the changed response before saving.")
            else:
                try:
                    preserve_raw_response(
                        task,
                        response,
                        settings.raw_responses_dir,
                        allow_replace=allow_replace,
                    )
                    screenshot_value = ""
                    if uploaded is not None:
                        screenshot_path = store_screenshot(
                            task,
                            uploaded.name,
                            uploaded.getvalue(),
                            settings.screenshots_dir,
                            allow_replace=allow_replace,
                        )
                        screenshot_value = project_relative_path(
                            screenshot_path, settings.base_dir
                        )
                        LOGGER.info("Screenshot stored: %s", screenshot_value)

                    if not st.session_state.get("workbook_backup"):
                        backup_path = manager.create_backup(
                            settings.backups_dir, retention=settings.backup_retention
                        )
                        st.session_state["workbook_backup"] = str(backup_path)
                        LOGGER.info("Session workbook backup created: %s", backup_path)

                    competitor_value = (
                        normalized_competitors.excel_value
                        if apply_normalization
                        else normalize_semicolon_list(competitors)
                    )
                    manager.update_task(
                        task,
                        ResultUpdate(
                            company_mentioned=mentioned,
                            position=position,
                            competitors=competitor_value,
                            citations=normalize_semicolon_list(citations),
                            full_answer=response,
                            screenshot=screenshot_value,
                            notes=notes,
                            collection_date=date.today(),
                        ),
                        expected_fingerprint=st.session_state.get("opened_fingerprint"),
                    )
                    _clear_analysis_for(task)
                    skipped_tasks.discard(task.key)
                    st.session_state.pop("manual_task_key", None)
                    st.session_state["flash_message"] = (
                        f"Saved {task.key}. The next incomplete task is ready."
                    )
                    st.rerun()
                except (ArtifactError, WorkbookError) as exc:
                    LOGGER.exception("Save error for %s", task.key)
                    st.error(str(exc))

    st.divider()
    navigation, problem = st.columns(2)
    with navigation:
        st.markdown("**Not ready for this task?**")
        if st.button("Skip", width="stretch"):
            skipped_tasks.add(task.key)
            st.session_state.pop("manual_task_key", None)
            _clear_analysis_for(task)
            st.rerun()
    with problem:
        issue_key = f"problem_{task.key}"
        issue = st.text_input("Problem note", key=issue_key)
        if st.button("Mark Problem", width="stretch"):
            try:
                append_problem(settings.logs_dir, task, issue)
                LOGGER.warning("Problem marked for %s: %s", task.key, issue.strip())
                skipped_tasks.add(task.key)
                st.session_state.pop("manual_task_key", None)
                _clear_analysis_for(task)
                st.session_state["flash_message"] = (
                    f"Problem logged for {task.key}; the response remains incomplete."
                )
                st.rerun()
            except (ArtifactError, ValueError) as exc:
                st.error(str(exc))


def main() -> None:
    st.set_page_config(page_title="GEO Data Collector", page_icon="📋", layout="wide")
    settings = load_settings()
    try:
        configure_logging(settings.logs_dir)
    except OSError as exc:
        st.error(f"Logging could not be initialized: {exc}")
        st.stop()

    if not st.session_state.get("startup_logged"):
        LOGGER.info("Application startup")
        st.session_state["startup_logged"] = True

    st.title("GEO Data Collector")
    st.caption("Manual consumer-UI benchmarking for ChatGPT, DeepSeek, and Perplexity")

    if not settings.all_company_aliases:
        st.warning(
            "No target company is configured. Company detection will return No. "
            "Set TARGET_COMPANY and COMPANY_ALIASES in .env before collecting real data."
        )

    manager = ExcelManager(settings.workbook_path)
    try:
        statuses = manager.load_task_statuses()
    except WorkbookError as exc:
        LOGGER.exception("Workbook validation error")
        st.error(str(exc))
        st.info(
            "Expected file: data/GEO_Project_Working_Template.xlsx. You can instead "
            "set GEO_WORKBOOK_PATH in .env to the existing workbook location."
        )
        st.stop()

    st.sidebar.caption(f"Workbook: {settings.workbook_path.name}")
    st.sidebar.caption(
        f"Backups: {settings.backups_dir} (keep newest {settings.backup_retention})"
    )
    view = st.sidebar.radio("View", ["Collector", "Data quality", "API benchmark"])
    if view == "API benchmark":
        _show_api_benchmark()
        return

    _show_progress(calculate_progress(statuses))
    if view == "Data quality":
        _show_data_quality(manager, settings)
        return

    normalizer = _load_normalizer(settings)
    _show_collector(manager, settings, statuses, normalizer)


if __name__ == "__main__":
    main()
