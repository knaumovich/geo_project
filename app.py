"""Streamlit entry point for the local GEO response collection workflow."""

from __future__ import annotations

import hashlib
import logging
from datetime import date

import streamlit as st

from config import load_settings
from excel_manager import ExcelManager, ResultUpdate, WorkbookError
from response_parser import detect_company_mention, extract_domains
from task_manager import GeoTask, calculate_progress, next_incomplete_task
from utils import (
    ArtifactError,
    append_problem,
    configure_logging,
    normalize_semicolon_list,
    preserve_raw_response,
    project_relative_path,
    store_screenshot,
)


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


def _clear_analysis_for(task: GeoTask) -> None:
    analysis = st.session_state.get("analysis")
    if analysis and analysis.get("task_key") == task.key:
        del st.session_state["analysis"]


def _review_keys(task: GeoTask) -> dict[str, str]:
    prefix = f"review_{task.key}"
    return {
        "mentioned": f"{prefix}_mentioned",
        "position": f"{prefix}_position",
        "competitors": f"{prefix}_competitors",
        "citations": f"{prefix}_citations",
        "notes": f"{prefix}_notes",
    }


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

    _show_progress(calculate_progress(statuses))

    if "skipped_tasks" not in st.session_state:
        st.session_state["skipped_tasks"] = set()
    skipped_tasks: set[str] = st.session_state["skipped_tasks"]
    task = next_incomplete_task(statuses, skipped_tasks)

    if task is None:
        remaining = [status for status in statuses if not status.completed]
        if not remaining:
            st.success("All 180 GEO responses are complete.")
            return
        st.info(
            f"All {len(remaining)} remaining task(s) were skipped in this app session. "
            "They are still incomplete in Excel."
        )
        if st.button("Return to skipped tasks", type="primary"):
            skipped_tasks.clear()
            st.rerun()
        return

    if st.session_state.get("opened_task") != task.key:
        LOGGER.info("Task opened: %s", task.key)
        st.session_state["opened_task"] = task.key

    if flash := st.session_state.pop("flash_message", None):
        st.success(flash)

    _show_task(task)
    response_key = f"response_{task.key}"
    upload_key = f"screenshot_{task.key}"
    replace_key = f"replace_{task.key}"
    response = st.text_area(
        "Paste AI response",
        height=300,
        key=response_key,
        placeholder="Paste the first response returned by the specified platform.",
    )
    uploaded = st.file_uploader(
        "Upload screenshot",
        type=["png", "jpg", "jpeg"],
        key=upload_key,
        help="Accepted formats: PNG, JPG, JPEG.",
    )
    allow_replace = st.checkbox(
        "Confirm replacement if a raw response or screenshot already exists for this task",
        key=replace_key,
    )

    if st.button("Analyze response", type="primary", use_container_width=True):
        if not response.strip():
            st.error("Paste a non-empty AI response before analyzing.")
        else:
            try:
                # Preserve the exact response before deterministic parsing.
                raw_path = preserve_raw_response(
                    task, response, settings.raw_responses_dir, allow_replace=allow_replace
                )
                mentioned = detect_company_mention(
                    response, settings.all_company_aliases
                )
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
                    status.existing_notes
                    for status in statuses
                    if status.task.key == task.key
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
            st.warning(
                "The pasted response changed after analysis. Analyze it again before saving."
            )

        keys = _review_keys(task)
        mentioned = st.radio(
            "Company mentioned",
            options=["Yes", "No"],
            horizontal=True,
            key=keys["mentioned"],
        )
        position = st.selectbox(
            "Company position", options=POSITION_OPTIONS, key=keys["position"]
        )
        competitors = st.text_area(
            "Competitors",
            key=keys["competitors"],
            placeholder="One company per line or separated by semicolons",
        )
        citations = st.text_area(
            "Citations / Domains",
            key=keys["citations"],
            placeholder="One domain per line or separated by semicolons",
        )
        notes = st.text_area("Notes", key=keys["notes"])

        if uploaded is None:
            st.caption("No screenshot is selected. Saving without a screenshot is allowed.")

        if st.button("Save & Next", type="primary", use_container_width=True):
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
                        backup_path = manager.create_backup(settings.backups_dir)
                        st.session_state["workbook_backup"] = str(backup_path)
                        LOGGER.info("Session workbook backup created: %s", backup_path)

                    manager.update_task(
                        task,
                        ResultUpdate(
                            company_mentioned=mentioned,
                            position=position,
                            competitors=normalize_semicolon_list(competitors),
                            citations=normalize_semicolon_list(citations),
                            full_answer=response,
                            screenshot=screenshot_value,
                            notes=notes,
                            collection_date=date.today(),
                        ),
                    )
                    _clear_analysis_for(task)
                    skipped_tasks.discard(task.key)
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
        if st.button("Skip", use_container_width=True):
            skipped_tasks.add(task.key)
            _clear_analysis_for(task)
            st.rerun()
    with problem:
        issue_key = f"problem_{task.key}"
        issue = st.text_input("Problem note", key=issue_key)
        if st.button("Mark Problem", use_container_width=True):
            try:
                append_problem(settings.logs_dir, task, issue)
                LOGGER.warning("Problem marked for %s: %s", task.key, issue.strip())
                skipped_tasks.add(task.key)
                _clear_analysis_for(task)
                st.session_state["flash_message"] = (
                    f"Problem logged for {task.key}; the response remains incomplete."
                )
                st.rerun()
            except (ArtifactError, ValueError) as exc:
                st.error(str(exc))


if __name__ == "__main__":
    main()
