"""Deterministic citation extraction from provider metadata and visible URLs."""

from __future__ import annotations

from typing import Any, Iterable
from urllib.parse import urlsplit

from response_parser import URL_PATTERN, TRAILING_URL_PUNCTUATION


def _walk_urls(value: Any, parent_key: str = "") -> Iterable[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            key_text = str(key).casefold()
            if key_text in {"url", "source_url", "link"} and isinstance(item, str):
                yield item
            else:
                # Provider payloads nest annotations under output/content and
                # search results under provider-specific wrapper objects.
                yield from _walk_urls(item, key_text)
    elif isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, str) and item.startswith(("http://", "https://")):
                yield item
            else:
                yield from _walk_urls(item, parent_key)


def _visible_urls(answer: str) -> Iterable[str]:
    for match in URL_PATTERN.finditer(answer):
        yield match.group(0).rstrip(TRAILING_URL_PUNCTUATION)


def extract_citation_urls(raw_response: dict[str, Any], answer: str) -> list[str]:
    """Return unique URLs, preferring structured metadata before answer text."""
    result: list[str] = []
    seen: set[str] = set()
    for candidate in (*_walk_urls(raw_response), *_visible_urls(answer)):
        cleaned = candidate.strip().rstrip(TRAILING_URL_PUNCTUATION)
        try:
            parsed = urlsplit(cleaned)
        except ValueError:
            continue
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def domains_from_urls(urls: Iterable[str]) -> list[str]:
    domains: list[str] = []
    seen: set[str] = set()
    for url in urls:
        try:
            domain = (urlsplit(url).hostname or "").lower().rstrip(".")
        except ValueError:
            continue
        if domain.startswith("www."):
            domain = domain[4:]
        if domain and domain not in seen:
            seen.add(domain)
            domains.append(domain)
    return domains
