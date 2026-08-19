"""Streamlit entry point for the local GEO response collection workflow."""

from __future__ import annotations

import csv
import hashlib
import io
import logging
from datetime import date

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
from api_benchmark.planner import PlanningError, build_run_plan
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


def _show_api_benchmark() -> None:
    st.subheader("Automated API benchmark")
    st.caption(
        "Plan and inspect the separate API experiment. Live calls run from the CLI so "
        "they remain resumable if the Streamlit page refreshes."
    )
    try:
        config = load_benchmark_config()
    except BenchmarkConfigError as exc:
        st.error(str(exc))
        return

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
    for provider in config.providers:
        if provider.name not in selected_providers:
            continue
        configured = bool(provider.api_key())
        provider_rows.append(
            {
                "Provider": provider.name,
                "Model": provider.model,
                "Search mode": provider.search_mode,
                "API key": "Configured" if configured else "Missing",
            }
        )
        if not configured:
            missing_keys.append(provider.api_key_env)
    st.dataframe(provider_rows, hide_index=True, width="stretch")
    if missing_keys:
        st.warning(
            "Add these variables to .env before a live run: " + ", ".join(missing_keys)
        )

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

    query_arg = ",".join(selected_queries)
    provider_arg = ",".join(selected_providers)
    language_arg = ",".join(selected_languages)
    st.markdown("**Commands**")
    st.code(
        "python -m api_benchmark.cli plan "
        f'--queries {query_arg} --providers "{provider_arg}" --languages {language_arg}',
        language="bash",
    )
    st.code(
        "python -m api_benchmark.cli run --confirm "
        f'--queries {query_arg} --providers "{provider_arg}" --languages {language_arg}',
        language="bash",
    )
    st.caption(
        "The run command uses provider quota and can incur charges if free limits are exceeded. "
        "The plan command never sends a request "
        "or creates the API workbook."
    )

    ledger = ApiWorkbook(config.output_workbook)
    try:
        run_ids = ledger.list_runs()
        if run_ids:
            st.divider()
            st.markdown("**Existing runs**")
            selected_run = st.selectbox("Run ID", list(reversed(run_ids)))
            st.json(ledger.status(selected_run))
            st.code(
                f"python -m api_benchmark.cli resume --run-id {selected_run} --confirm",
                language="bash",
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
