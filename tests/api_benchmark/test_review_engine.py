from __future__ import annotations

from normalization import CompetitorNormalizer

from api_benchmark.review import AutomatedReviewEngine


def normalizer(tmp_path, rows: str) -> CompetitorNormalizer:
    path = tmp_path / "competitors.csv"
    path.write_text("canonical_name,alias\n" + rows, encoding="utf-8")
    return CompetitorNormalizer.from_csv(path)


def test_exact_english_aliases_and_clear_rank_are_auto_reviewed(tmp_path):
    engine = AutomatedReviewEngine(
        ("EC International", "ECI"),
        normalizer(
            tmp_path,
            "McKinsey & Company,McKinsey\n"
            "Boston Consulting Group,BCG\n",
        ),
    )

    review = engine.analyze(
        "1. McKinsey\n2. EC INTERNATIONAL\n3. BCG",
        ["https://www.mckinsey.com/test", "https://mckinsey.com/test"],
    )

    assert review.company_mentioned == "Yes"
    assert review.position_value == "2"
    assert review.competitor_names == (
        "McKinsey & Company",
        "Boston Consulting Group",
    )
    assert review.citation_domains == ("mckinsey.com",)
    assert review.overall_confidence == "high"
    assert review.review_status == "auto_reviewed"
    assert review.company.evidence[0].matched_text == "EC INTERNATIONAL"


def test_chinese_alias_and_competitor_are_detected(tmp_path):
    engine = AutomatedReviewEngine(
        ("怡安翰威特",),
        normalizer(tmp_path, "麦肯锡公司,麦肯锡\n"),
    )

    review = engine.analyze("1、麦肯锡\n2、怡安翰威特")

    assert review.company_mentioned == "Yes"
    assert review.position_value == "2"
    assert review.competitor_names == ("麦肯锡公司",)
    assert review.review_status == "auto_reviewed"


def test_latin_word_boundaries_avoid_partial_false_positive(tmp_path):
    engine = AutomatedReviewEngine(
        ("EC",), normalizer(tmp_path, "Boston Consulting Group,BCG\n")
    )

    review = engine.analyze("ECI and BCGx are different strings.")

    assert review.company_mentioned == "No"
    assert review.competitor_names == ()


def test_overlapping_aliases_keep_longest_evidence(tmp_path):
    engine = AutomatedReviewEngine(
        ("EC", "EC International"),
        normalizer(tmp_path, "McKinsey & Company,McKinsey\n"),
    )

    review = engine.analyze("EC International works with McKinsey.")

    assert len(review.company.evidence) == 1
    assert review.company.evidence[0].alias == "EC International"


def test_absent_company_has_na_position(tmp_path):
    engine = AutomatedReviewEngine(
        ("EC International",),
        normalizer(tmp_path, "McKinsey & Company,McKinsey\n"),
    )

    review = engine.analyze("McKinsey is mentioned.")

    assert review.company_mentioned == "No"
    assert review.position_value == "N/A"
    assert review.review_status == "auto_reviewed"


def test_empty_competitor_catalog_requires_human_review():
    review = AutomatedReviewEngine(("EC International",)).analyze(
        "EC International is mentioned."
    )

    assert review.company_mentioned == "Yes"
    assert review.competitor_names == ()
    assert review.competitors.confidence == "low"
    assert review.review_status == "needs_review"


def test_unknown_numbered_candidate_is_not_saved_as_competitor(tmp_path):
    engine = AutomatedReviewEngine(
        ("EC International",),
        normalizer(tmp_path, "McKinsey & Company,McKinsey\n"),
    )

    review = engine.analyze(
        "1. McKinsey\n2. Unconfigured Advisory Group\n3. EC International"
    )

    assert review.competitor_names == ("McKinsey & Company",)
    assert review.unknown_candidates == ("Unconfigured Advisory Group",)
    assert review.review_status == "needs_review"


def test_restarting_numbered_lists_make_position_ambiguous(tmp_path):
    engine = AutomatedReviewEngine(
        ("EC International",),
        normalizer(tmp_path, "McKinsey & Company,McKinsey\n"),
    )

    review = engine.analyze(
        "1. McKinsey\n2. EC International\nAnother list:\n1. EC International"
    )

    assert review.position_value == "Mention only"
    assert review.position.confidence == "low"
    assert review.review_status == "needs_review"


def test_unnumbered_list_does_not_invent_position(tmp_path):
    engine = AutomatedReviewEngine(
        ("EC International",),
        normalizer(tmp_path, "McKinsey & Company,McKinsey\n"),
    )

    review = engine.analyze("- McKinsey\n- EC International")

    assert review.position_value == "Mention only"
    assert review.position.confidence == "medium"
    assert review.review_status == "needs_review"


def test_invalid_and_duplicate_citations_are_dropped(tmp_path):
    engine = AutomatedReviewEngine(
        ("EC International",),
        normalizer(tmp_path, "McKinsey & Company,McKinsey\n"),
    )

    review = engine.analyze(
        "EC International and McKinsey.",
        ["https://example.com/a", "https://example.com/a", "not-a-url"],
    )

    assert review.citation_urls == ("https://example.com/a",)
    assert review.citation_domains == ("example.com",)
