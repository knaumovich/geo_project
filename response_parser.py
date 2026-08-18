"""Deterministic response parsing for the version 0.1 workflow."""

from __future__ import annotations

import re
import unicodedata
from typing import Protocol
from urllib.parse import urlsplit


URL_PATTERN = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
TRAILING_URL_PUNCTUATION = ".,;:!?)]}>，。；：！？】）》」』"


def _normalize_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def detect_company_mention(response: str, aliases: list[str] | tuple[str, ...]) -> str:
    """Return ``Yes`` when any non-empty configured alias appears in the response."""
    normalized_response = _normalize_text(response)
    for alias in aliases:
        normalized_alias = _normalize_text(alias)
        if not normalized_alias:
            continue
        if normalized_alias in normalized_response:
            return "Yes"
    return "No"


def extract_domains(response: str) -> list[str]:
    """Extract unique URL hostnames in first-seen order without guessing."""
    domains: list[str] = []
    seen: set[str] = set()
    for match in URL_PATTERN.finditer(response):
        url = match.group(0).rstrip(TRAILING_URL_PUNCTUATION)
        try:
            hostname = (urlsplit(url).hostname or "").rstrip(".").lower()
        except ValueError:
            continue
        if hostname.startswith("www."):
            hostname = hostname[4:]
        if hostname and hostname not in seen:
            seen.add(hostname)
            domains.append(hostname)
    return domains


class CompetitorParser(Protocol):
    """Extension point for a future competitor extraction implementation."""

    def extract(self, response: str) -> list[str]:
        ...
