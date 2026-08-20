"""Detached worker that records the exit status of an approved CLI command."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

from .ui_jobs import UiJobError, load_ui_job, update_ui_job, utc_text


def _validated_command(raw: str) -> list[str]:
    try:
        command = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise UiJobError(f"Worker command is malformed: {exc}") from exc
    if not isinstance(command, list) or not all(
        isinstance(item, str) for item in command
    ):
        raise UiJobError("Worker command must be a JSON string list.")
    if (
        len(command) < 6
        or Path(command[0]).resolve() != Path(sys.executable).resolve()
        or command[1:3] != ["-m", "api_benchmark.cli"]
        or command[3] != "--config"
        or command[5]
        not in {"preflight", "run", "resume", "clone-failed", "review-auto"}
    ):
        raise UiJobError("Worker accepts only the API benchmark CLI module.")
    return command


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", required=True)
    parser.add_argument("--log", required=True)
    parser.add_argument("--cwd", required=True)
    parser.add_argument("--command-json", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    state_path = Path(args.state)
    log_path = Path(args.log)
    command = _validated_command(args.command_json)
    # The parent records our PID immediately after spawning. Waiting avoids a
    # fast preflight process finishing before that initial state update.
    for _ in range(250):
        job = load_ui_job(state_path)
        if job is not None and job.pid > 0:
            break
        time.sleep(0.02)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    exit_code = 1
    message = ""
    try:
        with log_path.open("a", encoding="utf-8") as log:
            log.write(f"[UI worker] Started at {utc_text()}\n")
            log.flush()
            completed = subprocess.run(
                command,
                cwd=args.cwd,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                check=False,
            )
            exit_code = int(completed.returncode)
            log.write(
                f"\n[UI worker] Finished at {utc_text()} with exit code {exit_code}\n"
            )
    except OSError as exc:
        message = str(exc)
    try:
        update_ui_job(
            state_path,
            status="completed" if exit_code == 0 else "failed",
            exit_code=exit_code,
            finished_at_utc=utc_text(),
            message=message,
        )
    except UiJobError:
        return 1
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
