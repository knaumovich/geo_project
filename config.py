"""Application configuration loaded from environment variables or ``.env``."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent


@dataclass(frozen=True)
class Settings:
    base_dir: Path
    workbook_path: Path
    target_company: str
    company_aliases: tuple[str, ...]
    raw_responses_dir: Path
    screenshots_dir: Path
    logs_dir: Path
    backups_dir: Path
    backup_retention: int
    competitor_aliases_path: Path

    @property
    def all_company_aliases(self) -> tuple[str, ...]:
        """Return the configured name and aliases, de-duplicated in order."""
        values = (self.target_company, *self.company_aliases)
        seen: set[str] = set()
        result: list[str] = []
        for value in values:
            cleaned = value.strip()
            key = cleaned.casefold()
            if cleaned and key not in seen:
                seen.add(key)
                result.append(cleaned)
        return tuple(result)


def _resolve_project_path(value: str, default: Path) -> Path:
    if not value.strip():
        return default
    candidate = Path(value.strip()).expanduser()
    return candidate if candidate.is_absolute() else BASE_DIR / candidate


def _default_workbook_path() -> Path:
    preferred = BASE_DIR / "data" / "GEO_Project_Working_Template.xlsx"
    existing_root_copy = BASE_DIR / "GEO_Project_Working_Template.xlsx"
    if preferred.exists():
        return preferred
    if existing_root_copy.exists():
        return existing_root_copy
    return preferred


def _parse_aliases(value: str) -> tuple[str, ...]:
    # Newlines and semicolons are unambiguous and allow commas in company names.
    normalized = value.replace("\r\n", "\n").replace(";", "\n")
    return tuple(part.strip() for part in normalized.split("\n") if part.strip())


def _positive_int(value: str, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def load_settings(env_file: Path | None = None) -> Settings:
    load_dotenv(dotenv_path=env_file or BASE_DIR / ".env", override=False)
    return Settings(
        base_dir=BASE_DIR,
        workbook_path=_resolve_project_path(
            os.getenv("GEO_WORKBOOK_PATH", ""), _default_workbook_path()
        ),
        target_company=os.getenv("TARGET_COMPANY", "").strip(),
        company_aliases=_parse_aliases(os.getenv("COMPANY_ALIASES", "")),
        raw_responses_dir=_resolve_project_path(
            os.getenv("RAW_RESPONSES_DIR", ""), BASE_DIR / "raw_responses"
        ),
        screenshots_dir=_resolve_project_path(
            os.getenv("SCREENSHOTS_DIR", ""), BASE_DIR / "screenshots"
        ),
        logs_dir=_resolve_project_path(os.getenv("LOGS_DIR", ""), BASE_DIR / "logs"),
        backups_dir=_resolve_project_path(
            os.getenv("BACKUPS_DIR", ""), BASE_DIR / "backups"
        ),
        backup_retention=_positive_int(os.getenv("BACKUP_RETENTION", "10"), 10),
        competitor_aliases_path=_resolve_project_path(
            os.getenv("COMPETITOR_ALIASES_PATH", ""),
            BASE_DIR / "config" / "competitor_aliases.csv",
        ),
    )
