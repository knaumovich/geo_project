"""Deterministic, user-configured competitor name normalization."""

from __future__ import annotations

import csv
import unicodedata
from dataclasses import dataclass
from pathlib import Path


class NormalizationError(RuntimeError):
    pass


def _comparison_key(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def split_competitors(value: str) -> list[str]:
    """Split newline/semicolon input, preserving first-seen spelling and order."""
    result: list[str] = []
    seen: set[str] = set()
    normalized = value.replace("\r\n", "\n").replace(";", "\n")
    for raw_name in normalized.split("\n"):
        name = " ".join(unicodedata.normalize("NFKC", raw_name).split())
        key = _comparison_key(name)
        if name and key not in seen:
            seen.add(key)
            result.append(name)
    return result


@dataclass(frozen=True)
class NormalizationResult:
    names: tuple[str, ...]
    changed: bool
    unmapped_names: tuple[str, ...]

    @property
    def excel_value(self) -> str:
        return "; ".join(self.names)


class CompetitorNormalizer:
    def __init__(self, aliases: dict[str, str] | None = None):
        self._aliases = aliases or {}

    @classmethod
    def from_csv(cls, path: Path) -> "CompetitorNormalizer":
        path = Path(path)
        if not path.exists():
            return cls()
        try:
            with path.open("r", encoding="utf-8-sig", newline="") as handle:
                reader = csv.DictReader(handle)
                required = {"canonical_name", "alias"}
                if not reader.fieldnames or not required.issubset(reader.fieldnames):
                    raise NormalizationError(
                        f"{path} must contain canonical_name and alias columns."
                    )
                aliases: dict[str, str] = {}
                for row_number, row in enumerate(reader, start=2):
                    canonical = " ".join(
                        unicodedata.normalize("NFKC", row.get("canonical_name", "")).split()
                    )
                    alias = " ".join(
                        unicodedata.normalize("NFKC", row.get("alias", "")).split()
                    )
                    if not canonical and not alias:
                        continue
                    if not canonical or not alias:
                        raise NormalizationError(
                            f"{path} row {row_number} must contain both values."
                        )
                    key = _comparison_key(alias)
                    existing = aliases.get(key)
                    if existing is not None and existing != canonical:
                        raise NormalizationError(
                            f"Alias {alias!r} maps to both {existing!r} and {canonical!r}."
                        )
                    aliases[key] = canonical
                return cls(aliases)
        except UnicodeError as exc:
            raise NormalizationError(f"Could not decode {path} as UTF-8: {exc}") from exc
        except OSError as exc:
            raise NormalizationError(f"Could not read {path}: {exc}") from exc

    @property
    def mapping_count(self) -> int:
        return len(self._aliases)

    @property
    def alias_mappings(self) -> tuple[tuple[str, str], ...]:
        """Return normalized alias/canonical pairs for deterministic scanning.

        The normalizer remains the single source of truth for the configured
        competitor vocabulary.  Callers must treat these values as exact
        configured aliases; they are not suggestions inferred from an answer.
        """
        return tuple(self._aliases.items())

    def normalize(self, name: str) -> tuple[str, bool]:
        cleaned = " ".join(unicodedata.normalize("NFKC", name).split())
        canonical = self._aliases.get(_comparison_key(cleaned), cleaned)
        return canonical, canonical != cleaned

    def normalize_many(self, value: str | list[str]) -> NormalizationResult:
        source_names = split_competitors(value) if isinstance(value, str) else value
        names: list[str] = []
        seen: set[str] = set()
        unmapped: list[str] = []
        changed = False
        for source_name in source_names:
            normalized, name_changed = self.normalize(source_name)
            key = _comparison_key(normalized)
            if key in seen:
                changed = True
                continue
            seen.add(key)
            names.append(normalized)
            changed = changed or name_changed
            if _comparison_key(source_name) not in self._aliases:
                unmapped.append(source_name)
        return NormalizationResult(tuple(names), changed, tuple(unmapped))
