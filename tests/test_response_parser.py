from response_parser import detect_company_mention, extract_domains


def test_detects_english_exact_name():
    assert detect_company_mention("Example Consulting can help.", ["Example Consulting"]) == "Yes"


def test_detects_english_alias_case_insensitively():
    assert detect_company_mention("EXAMPLE GROUP is listed.", ["Example Group"]) == "Yes"


def test_detects_chinese_alias():
    assert detect_company_mention("推荐示例咨询帮助企业。", ["示例咨询"]) == "Yes"


def test_returns_no_when_company_absent():
    assert detect_company_mention("No named consulting firm appears.", ["Example Consulting"]) == "No"


def test_empty_aliases_are_safe():
    assert detect_company_mention("Any response", []) == "No"
    assert detect_company_mention("Any response", ["", "   "]) == "No"


def test_extracts_expected_domains():
    response = "See https://www.mckinsey.com/test and https://deloitte.com/example"
    assert extract_domains(response) == ["mckinsey.com", "deloitte.com"]


def test_domain_extraction_removes_duplicates():
    response = "https://www.example.com/a then https://example.com/b"
    assert extract_domains(response) == ["example.com"]


def test_domain_extraction_returns_empty_without_urls():
    assert extract_domains("McKinsey and Deloitte are mentioned without links.") == []


def test_domain_extraction_ignores_trailing_punctuation():
    response = "Read (https://www.example.com/path), and https://sub.example.org/x。"
    assert extract_domains(response) == ["example.com", "sub.example.org"]
