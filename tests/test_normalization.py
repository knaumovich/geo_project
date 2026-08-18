from __future__ import annotations

import pytest

from normalization import CompetitorNormalizer, NormalizationError, split_competitors


def test_split_competitors_normalizes_spacing_and_duplicates():
    assert split_competitors(" Deloitte \nMcKinsey;deloitte") == ["Deloitte", "McKinsey"]


def test_aliases_are_case_insensitive_and_unknown_names_are_preserved(tmp_path):
    path = tmp_path / "aliases.csv"
    path.write_text(
        "canonical_name,alias\n"
        "Boston Consulting Group,BCG\n"
        "Boston Consulting Group,boston consulting group\n"
        "波士顿咨询公司,波士顿咨询\n",
        encoding="utf-8",
    )
    normalizer = CompetitorNormalizer.from_csv(path)
    result = normalizer.normalize_many("bcg\n波士顿咨询\nUnknown Firm")
    assert result.names == (
        "Boston Consulting Group",
        "波士顿咨询公司",
        "Unknown Firm",
    )
    assert result.changed is True
    assert result.unmapped_names == ("Unknown Firm",)


def test_aliases_that_collapse_to_same_company_are_deduplicated(tmp_path):
    path = tmp_path / "aliases.csv"
    path.write_text(
        "canonical_name,alias\nBoston Consulting Group,BCG\n"
        "Boston Consulting Group,Boston Consulting Group\n",
        encoding="utf-8",
    )
    result = CompetitorNormalizer.from_csv(path).normalize_many(
        "BCG; Boston Consulting Group"
    )
    assert result.excel_value == "Boston Consulting Group"
    assert result.changed is True


def test_conflicting_alias_mapping_is_rejected(tmp_path):
    path = tmp_path / "aliases.csv"
    path.write_text(
        "canonical_name,alias\nCompany A,Shared\nCompany B,shared\n",
        encoding="utf-8",
    )
    with pytest.raises(NormalizationError, match="maps to both"):
        CompetitorNormalizer.from_csv(path)


def test_missing_alias_file_is_valid_empty_configuration(tmp_path):
    normalizer = CompetitorNormalizer.from_csv(tmp_path / "missing.csv")
    assert normalizer.mapping_count == 0
    assert normalizer.normalize_many("Unchanged").excel_value == "Unchanged"
