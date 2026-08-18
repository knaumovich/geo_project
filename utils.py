"""Artifact persistence, formatting helpers, logging, and problem tracking."""

from __future__ import annotations

import csv
import logging
import os
import tempfile
from datetime import datetime
from pathlib import Path

from task_manager import GeoTask


LOGGER = logging.getLogger("geo_monitor")
SUPPORTED_SCREENSHOT_EXTENSIONS = {".png", ".jpg", ".jpeg"}


class ArtifactError(RuntimeError):
    pass


class DuplicateArtifactError(ArtifactError):
    pass


class UnsupportedScreenshotError(ArtifactError):
    pass


def configure_logging(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("geo_monitor")
    logger.setLevel(logging.INFO)
    target = (log_dir / "geo_monitor.log").resolve()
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


def _atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except OSError as exc:
        temp_path.unlink(missing_ok=True)
        raise ArtifactError(f"Could not write {path}: {exc}") from exc


def preserve_raw_response(
    task: GeoTask, response: str, raw_dir: Path, allow_replace: bool = False
) -> Path:
    path = raw_dir / f"{task.artifact_stem}.txt"
    content = response.encode("utf-8")
    if path.exists():
        try:
            existing = path.read_bytes()
        except OSError as exc:
            raise ArtifactError(f"Could not read existing raw response {path}: {exc}") from exc
        if existing == content:
            return path
        if not allow_replace:
            raise DuplicateArtifactError(
                f"Raw response already exists at {path}. Confirm replacement to continue."
            )
    _atomic_write(path, content)
    return path


def load_raw_response(task: GeoTask, raw_dir: Path) -> str | None:
    path = raw_dir / f"{task.artifact_stem}.txt"
    if not path.exists():
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ArtifactError(f"Could not read preserved raw response {path}: {exc}") from exc


def store_screenshot(
    task: GeoTask,
    original_name: str,
    content: bytes,
    screenshots_dir: Path,
    allow_replace: bool = False,
) -> Path:
    extension = Path(original_name).suffix.lower()
    if extension not in SUPPORTED_SCREENSHOT_EXTENSIONS:
        raise UnsupportedScreenshotError(
            "Screenshot must be a PNG, JPG, or JPEG file."
        )
    if not content:
        raise ArtifactError("The uploaded screenshot is empty.")
    path = screenshots_dir / task.platform / f"{task.artifact_stem}{extension}"
    if path.exists():
        try:
            existing = path.read_bytes()
        except OSError as exc:
            raise ArtifactError(f"Could not read existing screenshot {path}: {exc}") from exc
        if existing == content:
            return path
        if not allow_replace:
            raise DuplicateArtifactError(
                f"Screenshot already exists at {path}. Confirm replacement to continue."
            )
    _atomic_write(path, content)
    return path


def project_relative_path(path: Path, base_dir: Path) -> str:
    try:
        return path.resolve().relative_to(base_dir.resolve()).as_posix()
    except ValueError:
        return path.name


def normalize_semicolon_list(value: str) -> str:
    parts: list[str] = []
    seen: set[str] = set()
    for raw_part in value.replace("\r\n", "\n").replace(";", "\n").split("\n"):
        part = raw_part.strip()
        key = part.casefold()
        if part and key not in seen:
            seen.add(key)
            parts.append(part)
    return "; ".join(parts)


def append_problem(
    log_dir: Path, task: GeoTask, issue: str, status: str = "open"
) -> Path:
    cleaned_issue = issue.strip()
    if not cleaned_issue:
        raise ValueError("Enter a problem description before marking the task.")
    path = log_dir / "problems.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not path.exists() or path.stat().st_size == 0
    try:
        with path.open("a", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            if write_header:
                writer.writerow(
                    [
                        "timestamp",
                        "test_id",
                        "query_id",
                        "platform",
                        "language",
                        "issue",
                        "status",
                    ]
                )
            writer.writerow(
                [
                    datetime.now().astimezone().isoformat(timespec="seconds"),
                    task.test_id,
                    task.query_id,
                    task.platform,
                    task.language,
                    cleaned_issue,
                    status,
                ]
            )
    except OSError as exc:
        raise ArtifactError(f"Could not append to problem log {path}: {exc}") from exc
    return path


def load_problem_rows(log_dir: Path) -> list[dict[str, str]]:
    path = log_dir / "problems.csv"
    if not path.exists():
        return []
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle))
    except (OSError, UnicodeError, csv.Error) as exc:
        raise ArtifactError(f"Could not read problem log {path}: {exc}") from exc
