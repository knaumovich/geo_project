"""Safe background-job control for the local Streamlit API interface."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .config import BenchmarkConfig, PROJECT_DIR
from .models import RunPlan
from .planner import create_run_id


ALLOWED_ACTIONS = {
    "connectivity": "preflight",
    "run": "run",
    "resume": "resume",
    "clone": "clone-failed",
    "review": "review-auto",
}
TERMINAL_STATUSES = {"completed", "failed", "interrupted", "failed_to_start"}
_THREAD_LAUNCH_LOCK = threading.Lock()


class UiJobError(RuntimeError):
    pass


@dataclass(frozen=True)
class UiJob:
    job_id: str
    action: str
    run_id: str
    pid: int
    status: str
    started_at_utc: str
    command: tuple[str, ...]
    log_path: str
    finished_at_utc: str = ""
    exit_code: int | None = None
    message: str = ""

    @property
    def active(self) -> bool:
        return self.status in {"starting", "running"}


def utc_text() -> str:
    return datetime.now(timezone.utc).isoformat()


def job_state_path(config: BenchmarkConfig) -> Path:
    return config.log_dir / "ui_job.json"


@contextmanager
def _launch_guard(config: BenchmarkConfig):
    """Serialize launch checks across Streamlit sessions and local processes."""
    config.log_dir.mkdir(parents=True, exist_ok=True)
    lock_path = config.log_dir / "ui_job.lock"
    with _THREAD_LAUNCH_LOCK, lock_path.open("a+", encoding="utf-8") as handle:
        if os.name != "nt":
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name != "nt":
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _atomic_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except Exception as exc:
        temp_path.unlink(missing_ok=True)
        raise UiJobError(f"Could not update API UI job state: {exc}") from exc


def write_ui_job(path: Path, job: UiJob) -> None:
    payload = asdict(job)
    payload["command"] = list(job.command)
    _atomic_write(path, payload)


def load_ui_job(config_or_path: BenchmarkConfig | Path) -> UiJob | None:
    path = (
        job_state_path(config_or_path)
        if isinstance(config_or_path, BenchmarkConfig)
        else Path(config_or_path)
    )
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        command = payload.get("command", ())
        if not isinstance(command, list) or not all(
            isinstance(item, str) for item in command
        ):
            raise ValueError("command must be a string list")
        return UiJob(
            job_id=str(payload["job_id"]),
            action=str(payload["action"]),
            run_id=str(payload.get("run_id") or ""),
            pid=int(payload.get("pid") or 0),
            status=str(payload["status"]),
            started_at_utc=str(payload["started_at_utc"]),
            command=tuple(command),
            log_path=str(payload["log_path"]),
            finished_at_utc=str(payload.get("finished_at_utc") or ""),
            exit_code=(
                int(payload["exit_code"])
                if payload.get("exit_code") is not None
                else None
            ),
            message=str(payload.get("message") or ""),
        )
    except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise UiJobError(f"API UI job state is malformed: {path}: {exc}") from exc


def update_ui_job(path: Path, **updates: object) -> UiJob:
    current = load_ui_job(path)
    if current is None:
        raise UiJobError(f"API UI job state does not exist: {path}")
    allowed = set(UiJob.__dataclass_fields__)
    unknown = set(updates) - allowed
    if unknown:
        raise UiJobError("Unknown API UI job fields: " + ", ".join(sorted(unknown)))
    updated = replace(current, **updates)
    write_ui_job(path, updated)
    return updated


def _pid_alive(job: UiJob) -> bool:
    if job.pid <= 0:
        return False
    try:
        os.kill(job.pid, 0)
    except (OSError, ProcessLookupError):
        return False
    proc_dir = Path("/proc") / str(job.pid)
    if proc_dir.exists():
        try:
            stat_parts = (proc_dir / "stat").read_text(encoding="utf-8").split()
            if len(stat_parts) > 2 and stat_parts[2] == "Z":
                return False
            command = (proc_dir / "cmdline").read_bytes().replace(b"\0", b" ")
            if b"api_benchmark.ui_worker" not in command:
                return False
        except OSError:
            return False
    return True


def refresh_ui_job(config: BenchmarkConfig) -> UiJob | None:
    path = job_state_path(config)
    job = load_ui_job(path)
    if job is None or not job.active or _pid_alive(job):
        return job
    return update_ui_job(
        path,
        status="interrupted",
        finished_at_utc=utc_text(),
        message="The background worker ended without recording an exit status.",
    )


def tail_job_log(job: UiJob, max_lines: int = 80) -> str:
    path = Path(job.log_path)
    if not path.exists():
        return ""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        raise UiJobError(f"Could not read API UI job log: {exc}") from exc
    return "\n".join(lines[-max(1, max_lines) :])


def unique_run_id(config: BenchmarkConfig, existing_run_ids: Iterable[str]) -> str:
    base = create_run_id(config.profile)
    existing = set(existing_run_ids)
    if base not in existing:
        return base
    suffix = 2
    while f"{base}-{suffix}" in existing:
        suffix += 1
    return f"{base}-{suffix}"


def provider_limit_violations(
    config: BenchmarkConfig, plan: RunPlan
) -> tuple[str, ...]:
    counts: dict[str, int] = {}
    for task in plan.tasks:
        counts[task.provider] = counts.get(task.provider, 0) + 1
    return tuple(
        f"{provider}: {count} planned, limit {config.provider(provider).max_requests_per_run}"
        for provider, count in counts.items()
        if count > config.provider(provider).max_requests_per_run
    )


def run_arguments(
    run_id: str,
    queries: Iterable[str],
    providers: Iterable[str],
    languages: Iterable[str],
    *,
    allow_over_limit: bool = False,
) -> tuple[str, ...]:
    arguments = [
        "run", "--confirm", "--run-id", run_id,
        "--queries", ",".join(queries),
        "--providers", ",".join(providers),
        "--languages", ",".join(languages),
    ]
    if allow_over_limit:
        arguments.append("--allow-over-limit")
    return tuple(arguments)


def connectivity_arguments(
    queries: Iterable[str], providers: Iterable[str], languages: Iterable[str]
) -> tuple[str, ...]:
    return (
        "preflight", "--check-connectivity",
        "--queries", ",".join(queries),
        "--providers", ",".join(providers),
        "--languages", ",".join(languages),
    )


def resume_arguments(
    run_id: str,
    *,
    retry_uncertain: bool = False,
    allow_over_limit: bool = False,
) -> tuple[str, ...]:
    arguments = ["resume", "--run-id", run_id, "--confirm"]
    if retry_uncertain:
        arguments.append("--retry-uncertain")
    if allow_over_limit:
        arguments.append("--allow-over-limit")
    return tuple(arguments)


def clone_arguments(
    source_run_id: str,
    new_run_id: str,
    *,
    include_uncertain: bool = False,
    allow_over_limit: bool = False,
) -> tuple[str, ...]:
    arguments = [
        "clone-failed", "--from-run", source_run_id,
        "--new-run-id", new_run_id, "--confirm",
    ]
    if include_uncertain:
        arguments.append("--include-uncertain")
    if allow_over_limit:
        arguments.append("--allow-over-limit")
    return tuple(arguments)


def review_arguments(run_id: str) -> tuple[str, ...]:
    return ("review-auto", "--run-id", run_id)


def start_ui_job(
    config: BenchmarkConfig,
    *,
    action: str,
    run_id: str,
    cli_arguments: tuple[str, ...],
) -> UiJob:
    expected_subcommand = ALLOWED_ACTIONS.get(action)
    if expected_subcommand is None:
        raise UiJobError(f"Unsupported API UI action: {action}")
    if not cli_arguments or cli_arguments[0] != expected_subcommand:
        raise UiJobError(
            f"API UI action {action} requires the {expected_subcommand} command."
        )
    with _launch_guard(config):
        current = refresh_ui_job(config)
        if current is not None and current.active:
            raise UiJobError(
                f"Another API job is already running: {current.action} "
                f"({current.run_id or current.job_id})."
            )

        state_path = job_state_path(config)
        safe_label = re.sub(r"[^A-Za-z0-9_.-]+", "-", run_id or action).strip("-")
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        job_id = f"{timestamp}-{action}-{safe_label or 'job'}"
        log_path = config.log_dir / f"{job_id}.log"
        cli_command = (
            sys.executable,
            "-m",
            "api_benchmark.cli",
            "--config",
            str(config.config_path),
            *cli_arguments,
        )
        job = UiJob(
            job_id=job_id,
            action=action,
            run_id=run_id,
            pid=0,
            status="starting",
            started_at_utc=utc_text(),
            command=cli_command,
            log_path=str(log_path),
        )
        write_ui_job(state_path, job)
        worker_command = [
            sys.executable,
            "-m",
            "api_benchmark.ui_worker",
            "--state",
            str(state_path),
            "--log",
            str(log_path),
            "--cwd",
            str(PROJECT_DIR),
            "--command-json",
            json.dumps(cli_command),
        ]
        popen_kwargs: dict[str, object] = {
            "cwd": str(PROJECT_DIR),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "DETACHED_PROCESS", 0)
            )
        else:
            popen_kwargs["start_new_session"] = True
        try:
            process = subprocess.Popen(worker_command, **popen_kwargs)
        except OSError as exc:
            failed = replace(
                job,
                status="failed_to_start",
                finished_at_utc=utc_text(),
                message=str(exc),
            )
            write_ui_job(state_path, failed)
            raise UiJobError(
                f"Could not start the API background worker: {exc}"
            ) from exc
        running = replace(job, pid=process.pid, status="running")
        write_ui_job(state_path, running)
        return running
