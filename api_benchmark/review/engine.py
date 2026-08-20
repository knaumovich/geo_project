"""Deterministic review engine with conservative confidence thresholds."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable
from urllib.parse import urlsplit

from normalization import CompetitorNormalizer

from ..citations import domains_from_urls
from .models import AutomatedReview, EvidenceSpan, FieldAssessment


_NUMBERED_ITEM = re.compile(
    r"^\s*(?:#{1,6}\s*)?(\d{1,2})\s*[\.\)\]:、．-]\s*(.+?)\s*$"
)
_BULLET_ITEM = re.compile(r"^\s*[-*•]\s+(.+?)\s*$")
_URL = re.compile(r"https?://\S+", re.IGNORECASE)


@dataclass(frozen=True)
class _AliasMatch:
    alias: str
    canonical_name: str
    start: int
    end: int
    matched_text: str
    context: str

    def evidence(self) -> EvidenceSpan:
        return EvidenceSpan(
            matched_text=self.matched_text,
            context=self.context,
            start=self.start,
            end=self.end,
            alias=self.alias,
            canonical_name=self.canonical_name,
        )


def _normalized(value: str) -> str:
    return unicodedata.normalize("NFKC", value)


def _has_word_char(value: str) -> bool:
    return any(character.isalnum() for character in value)


def _alias_pattern(alias: str) -> re.Pattern[str]:
    pieces = [re.escape(piece) for piece in alias.split()]
    body = r"\s+".join(pieces)
    if _has_word_char(alias) and all(ord(character) < 128 for character in alias):
        body = rf"(?<!\w){body}(?!\w)"
    return re.compile(body, re.IGNORECASE)


def _find_alias_matches(
    text: str, aliases: Iterable[tuple[str, str]]
) -> tuple[_AliasMatch, ...]:
    normalized_text = _normalized(text)
    candidates: list[_AliasMatch] = []
    for raw_alias, canonical_name in aliases:
        alias = _normalized(raw_alias).strip()
        if not alias:
            continue
        for match in _alias_pattern(alias).finditer(normalized_text):
            start, end = match.span()
            candidates.append(
                _AliasMatch(
                    alias=alias,
                    canonical_name=canonical_name,
                    start=start,
                    end=end,
                    matched_text=match.group(0),
                    context=normalized_text[max(0, start - 60) : min(len(normalized_text), end + 60)],
                )
            )

    # Prefer the longest alias when configured aliases overlap at one location.
    candidates.sort(key=lambda item: (item.start, -(item.end - item.start), item.canonical_name))
    accepted: list[_AliasMatch] = []
    for candidate in candidates:
        if any(candidate.start < item.end and candidate.end > item.start for item in accepted):
            continue
        accepted.append(candidate)
    return tuple(accepted)


def _valid_unique_urls(urls: Iterable[str]) -> tuple[str, ...]:
    result: list[str] = []
    seen: set[str] = set()
    for value in urls:
        cleaned = str(value).strip().rstrip(".,;:!?)]}\"'")
        try:
            parsed = urlsplit(cleaned)
        except ValueError:
            continue
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return tuple(result)


def _line_ranges(text: str) -> list[tuple[int, int, str]]:
    ranges: list[tuple[int, int, str]] = []
    offset = 0
    for line in _normalized(text).splitlines(keepends=True):
        content = line.rstrip("\r\n")
        ranges.append((offset, offset + len(content), content))
        offset += len(line)
    if not ranges and text:
        ranges.append((0, len(text), _normalized(text)))
    return ranges


def _match_in_range(match: _AliasMatch, start: int, end: int) -> bool:
    return match.start >= start and match.end <= end


def _unknown_candidate(content: str) -> str:
    cleaned = _URL.sub("", content).strip()
    cleaned = re.split(r"\s(?:[-–—]|:|：)\s", cleaned, maxsplit=1)[0].strip()
    cleaned = cleaned[:120].strip(" \t.,;:()[]{}")
    if len(cleaned) < 2 or not any(character.isalpha() for character in cleaned):
        return ""
    return cleaned


class AutomatedReviewEngine:
    """Review only facts supported by configured aliases or provider citations."""

    def __init__(
        self,
        company_aliases: Iterable[str],
        competitor_normalizer: CompetitorNormalizer | None = None,
    ):
        company_entries: list[tuple[str, str]] = []
        seen: set[str] = set()
        for value in company_aliases:
            alias = _normalized(str(value)).strip()
            key = alias.casefold()
            if alias and key not in seen:
                seen.add(key)
                company_entries.append((alias, alias))
        self.company_aliases = tuple(company_entries)
        self.competitor_normalizer = competitor_normalizer or CompetitorNormalizer()

    def analyze(
        self, answer: str, citation_urls: Iterable[str] = ()
    ) -> AutomatedReview:
        company_matches = _find_alias_matches(answer, self.company_aliases)
        if not self.company_aliases:
            company = FieldAssessment(
                "No", "low", "No target-company aliases are configured."
            )
        elif company_matches:
            company = FieldAssessment(
                "Yes",
                "high",
                "A configured target-company alias appears in the answer.",
                tuple(match.evidence() for match in company_matches),
            )
        else:
            company = FieldAssessment(
                "No", "high", "No configured target-company alias appears in the answer."
            )

        competitor_matches = _find_alias_matches(
            answer, self.competitor_normalizer.alias_mappings
        )
        competitor_names: list[str] = []
        seen_competitors: set[str] = set()
        for match in competitor_matches:
            key = match.canonical_name.casefold()
            if key not in seen_competitors:
                seen_competitors.add(key)
                competitor_names.append(match.canonical_name)

        numbered: list[tuple[int, int, int, str]] = []
        bullets: list[tuple[int, int, str]] = []
        unknown: list[str] = []
        for start, end, line in _line_ranges(answer):
            numbered_match = _NUMBERED_ITEM.match(line)
            bullet_match = _BULLET_ITEM.match(line)
            content = ""
            if numbered_match:
                rank = int(numbered_match.group(1))
                content = numbered_match.group(2)
                numbered.append((rank, start, end, content))
            elif bullet_match:
                content = bullet_match.group(1)
                bullets.append((start, end, content))
            if content:
                has_known = any(
                    _match_in_range(match, start, end)
                    for match in (*company_matches, *competitor_matches)
                )
                if not has_known:
                    candidate = _unknown_candidate(content)
                    if candidate and candidate.casefold() not in {
                        value.casefold() for value in unknown
                    }:
                        unknown.append(candidate)

        if self.competitor_normalizer.mapping_count == 0:
            competitors = FieldAssessment(
                tuple(competitor_names),
                "low",
                "No competitor alias catalog is configured; competitor extraction cannot be verified.",
                tuple(match.evidence() for match in competitor_matches),
            )
        elif unknown:
            competitors = FieldAssessment(
                tuple(competitor_names),
                "low",
                "Some list items do not match a configured company or competitor alias.",
                tuple(match.evidence() for match in competitor_matches),
            )
        elif competitor_names:
            competitors = FieldAssessment(
                tuple(competitor_names),
                "high",
                "Configured competitor aliases were matched exactly.",
                tuple(match.evidence() for match in competitor_matches),
            )
        else:
            competitors = FieldAssessment(
                (),
                "medium",
                "No configured competitor alias was found, but unknown prose organizations cannot be ruled out.",
            )

        position = self._position(company, company_matches, numbered, bullets)
        urls = _valid_unique_urls(citation_urls)
        citations = FieldAssessment(
            urls,
            "high",
            "URLs were copied only from provider metadata or visible answer URLs.",
            tuple(
                EvidenceSpan(
                    url,
                    url,
                    -1,
                    -1,
                    canonical_name=(domains_from_urls((url,)) or [""])[0],
                )
                for url in urls
            ),
        )
        domains = tuple(domains_from_urls(urls))

        assessments = (company, position, competitors, citations)
        if any(item.confidence == "low" for item in assessments):
            overall = "low"
        elif any(item.confidence == "medium" for item in assessments):
            overall = "medium"
        else:
            overall = "high"
        reasons = tuple(
            item.reason for item in assessments if item.confidence != "high"
        )
        if unknown:
            reasons += ("Unrecognized list candidates require human review.",)
        status = "auto_reviewed" if overall == "high" else "needs_review"
        return AutomatedReview(
            company=company,
            position=position,
            competitors=competitors,
            citations=citations,
            citation_domains=domains,
            unknown_candidates=tuple(unknown),
            overall_confidence=overall,
            review_status=status,
            review_reasons=reasons,
        )

    @staticmethod
    def _position(
        company: FieldAssessment,
        company_matches: tuple[_AliasMatch, ...],
        numbered: list[tuple[int, int, int, str]],
        bullets: list[tuple[int, int, str]],
    ) -> FieldAssessment:
        if company.value == "No":
            confidence = "high" if company.confidence == "high" else "low"
            return FieldAssessment(
                "N/A", confidence, "Position is N/A because the target company was not detected."
            )

        target_items = [
            (rank, start, end)
            for rank, start, end, _ in numbered
            if any(_match_in_range(match, start, end) for match in company_matches)
        ]
        ranks = [item[0] for item in numbered]
        sequence_restarts = any(current <= previous for previous, current in zip(ranks, ranks[1:]))
        duplicate_ranks = len(ranks) != len(set(ranks))
        if len(target_items) == 1 and not sequence_restarts and not duplicate_ranks:
            rank, start, end = target_items[0]
            evidence = tuple(
                match.evidence()
                for match in company_matches
                if _match_in_range(match, start, end)
            )
            if 1 <= rank <= 10:
                return FieldAssessment(
                    str(rank), "high", "The target company appears once in a clear numbered list.", evidence
                )
            return FieldAssessment(
                "Mention only", "low", "The detected list rank is outside the supported 1-10 range.", evidence
            )
        if target_items:
            return FieldAssessment(
                "Mention only",
                "low",
                "Multiple or restarting numbered lists make the target-company position ambiguous.",
                tuple(match.evidence() for match in company_matches),
            )
        if numbered or bullets:
            return FieldAssessment(
                "Mention only",
                "medium",
                "The target company is mentioned, but not in a clear numbered item.",
                tuple(match.evidence() for match in company_matches),
            )
        return FieldAssessment(
            "Mention only",
            "high",
            "The target company is present and the answer contains no explicit ranked list.",
            tuple(match.evidence() for match in company_matches),
        )
