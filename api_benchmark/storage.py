"""Write-once, atomic storage for requests, responses, and answer text."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from .models import BenchmarkTask


class ArtifactStoreError(RuntimeError):
    pass


class ArtifactExistsError(ArtifactStoreError):
    pass


SECRET_KEYS = {
    "api_key", "apikey", "authorization", "x-api-key", "access_token",
    "client_secret", "secret",
}


def redact_secrets(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(key): "[REDACTED]" if str(key).casefold() in SECRET_KEYS else redact_secrets(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_secrets(item) for item in value]
    if isinstance(value, tuple):
        return [redact_secrets(item) for item in value]
    return value


class ArtifactStore:
    def __init__(self, root: Path):
        self.root = Path(root)

    def run_dir(self, task: BenchmarkTask) -> Path:
        return self.root / task.run_id / task.provider

    def path_for(self, task: BenchmarkTask, kind: str, attempt: int) -> Path:
        suffix = "txt" if kind == "answer" else "json"
        return self.run_dir(task) / f"{task.artifact_stem}-attempt-{attempt:02d}-{kind}.{suffix}"

    @staticmethod
    def _atomic_create(path: Path, content: bytes) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            raise ArtifactExistsError(f"Artifact already exists and was not overwritten: {path}")
        descriptor, temp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
        )
        temp_path = Path(temp_name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            if path.exists():
                raise ArtifactExistsError(
                    f"Artifact appeared during save and was not overwritten: {path}"
                )
            os.link(temp_path, path)
            temp_path.unlink()
            return path
        except Exception as exc:
            temp_path.unlink(missing_ok=True)
            if isinstance(exc, ArtifactStoreError):
                raise
            raise ArtifactStoreError(f"Could not store {path}: {exc}") from exc

    def write_json(
        self, task: BenchmarkTask, kind: str, attempt: int, payload: dict[str, Any]
    ) -> Path:
        path = self.path_for(task, kind, attempt)
        content = json.dumps(
            redact_secrets(payload), ensure_ascii=False, indent=2, sort_keys=True, default=str
        ).encode("utf-8")
        return self._atomic_create(path, content)

    def write_answer(self, task: BenchmarkTask, attempt: int, answer: str) -> Path:
        return self._atomic_create(
            self.path_for(task, "answer", attempt), answer.encode("utf-8")
        )
