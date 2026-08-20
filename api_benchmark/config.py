"""TOML and environment configuration for API benchmark runs."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


PROJECT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_DIR / "config" / "api_benchmark.toml"


class BenchmarkConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    enabled: bool
    model: str
    api_key_env: str
    base_url: str
    search_mode: str
    timeout_seconds: float
    max_attempts: int
    extra: dict[str, object]

    def api_key(self) -> str:
        return os.getenv(self.api_key_env, "").strip()

    @property
    def max_requests_per_run(self) -> int:
        return int(self.extra.get("max_requests_per_run", 60))


@dataclass(frozen=True)
class BenchmarkConfig:
    config_path: Path
    profile: str
    source_workbook: Path
    output_workbook: Path
    raw_dir: Path
    log_dir: Path
    providers: tuple[ProviderConfig, ...]
    languages: tuple[str, ...]
    replicates: int
    max_requests: int
    retry_base_seconds: float
    retry_max_seconds: float
    circuit_breaker_failures: int
    all_providers: tuple[ProviderConfig, ...] = ()

    def provider(self, name: str) -> ProviderConfig:
        for provider in self.providers:
            if provider.name == name:
                return provider
        raise BenchmarkConfigError(f"Provider is not configured: {name}")


def _project_path(value: object, default: Path) -> Path:
    if value is None or not str(value).strip():
        return default
    path = Path(str(value).strip()).expanduser()
    return path if path.is_absolute() else PROJECT_DIR / path


def _default_source_workbook() -> Path:
    preferred = PROJECT_DIR / "data" / "GEO_Project_Working_Template.xlsx"
    root_copy = PROJECT_DIR / "GEO_Project_Working_Template.xlsx"
    return preferred if preferred.exists() else root_copy


def provider_config_key(name: object) -> str:
    """Convert a display name such as ``Zhipu AI`` to its TOML table key."""
    return re.sub(r"[^a-z0-9]+", "_", str(name).casefold()).strip("_")


def load_benchmark_config(path: Path | None = None) -> BenchmarkConfig:
    load_dotenv(PROJECT_DIR / ".env", override=False)
    config_path = Path(path or DEFAULT_CONFIG_PATH)
    if not config_path.exists():
        raise BenchmarkConfigError(
            f"API benchmark configuration not found: {config_path}"
        )
    try:
        with config_path.open("rb") as handle:
            document = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise BenchmarkConfigError(f"Could not read {config_path}: {exc}") from exc

    run = document.get("run", {})
    paths = document.get("paths", {})
    configured_providers = document.get("providers", {})
    if not isinstance(run, dict) or not isinstance(paths, dict):
        raise BenchmarkConfigError("[run] and [paths] must be TOML tables.")

    provider_order = tuple(run.get("providers", ("Groq", "Gemini", "Zhipu AI")))
    provider_configs: list[ProviderConfig] = []
    for name in provider_order:
        key = provider_config_key(name)
        values = configured_providers.get(key)
        if not isinstance(values, dict):
            raise BenchmarkConfigError(f"Missing [providers.{key}] configuration.")
        known = {
            "enabled", "model", "api_key_env", "base_url", "search_mode",
            "timeout_seconds", "max_attempts",
        }
        provider_configs.append(
            ProviderConfig(
                name=str(name),
                enabled=bool(values.get("enabled", True)),
                model=str(values.get("model", "")).strip(),
                api_key_env=str(values.get("api_key_env", "")).strip(),
                base_url=str(values.get("base_url", "")).strip(),
                search_mode=str(values.get("search_mode", "none")).strip(),
                timeout_seconds=float(values.get("timeout_seconds", 120)),
                max_attempts=int(values.get("max_attempts", 3)),
                extra={k: v for k, v in values.items() if k not in known},
            )
        )

    languages = tuple(str(value).upper() for value in run.get("languages", ("EN", "ZH")))
    if not languages or any(value not in {"EN", "ZH"} for value in languages):
        raise BenchmarkConfigError("run.languages must contain EN and/or ZH.")
    replicates = int(run.get("replicates", 1))
    if replicates < 1:
        raise BenchmarkConfigError("run.replicates must be at least 1.")
    active = tuple(provider for provider in provider_configs if provider.enabled)
    if not active:
        raise BenchmarkConfigError("At least one API provider must be enabled.")
    for provider in active:
        if not provider.model or not provider.api_key_env:
            raise BenchmarkConfigError(
                f"{provider.name} requires model and api_key_env values."
            )
        if provider.search_mode not in {"none", "native"}:
            raise BenchmarkConfigError(
                f"{provider.name} search_mode must be 'none' or 'native'."
            )
        if provider.max_requests_per_run < 1:
            raise BenchmarkConfigError(
                f"{provider.name} max_requests_per_run must be at least 1."
            )

    return BenchmarkConfig(
        config_path=config_path,
        profile=str(run.get("profile", "free-tier")),
        source_workbook=_project_path(paths.get("source_workbook"), _default_source_workbook()),
        output_workbook=_project_path(
            paths.get("output_workbook"), PROJECT_DIR / "data" / "GEO_API_Benchmark.xlsx"
        ),
        raw_dir=_project_path(paths.get("raw_dir"), PROJECT_DIR / "raw_api_responses"),
        log_dir=_project_path(paths.get("log_dir"), PROJECT_DIR / "logs" / "api_runs"),
        providers=active,
        languages=languages,
        replicates=replicates,
        max_requests=int(run.get("max_requests", 180)),
        retry_base_seconds=float(run.get("retry_base_seconds", 2)),
        retry_max_seconds=float(run.get("retry_max_seconds", 30)),
        circuit_breaker_failures=int(run.get("circuit_breaker_failures", 5)),
        all_providers=tuple(provider_configs),
    )
