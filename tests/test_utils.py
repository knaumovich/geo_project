from __future__ import annotations

import pytest

from task_manager import GeoTask
from utils import (
    DuplicateArtifactError,
    UnsupportedScreenshotError,
    normalize_semicolon_list,
    load_raw_response,
    preserve_raw_response,
    store_screenshot,
)


@pytest.fixture
def task():
    return GeoTask(
        test_id="GEO-Q01-CGPT",
        query_id="Q01",
        topic="Topic",
        platform="ChatGPT",
        language="EN",
        prompt="Prompt",
        excel_row=2,
    )


def test_raw_response_is_exact_and_requires_confirmation_to_replace(tmp_path, task):
    path = preserve_raw_response(task, "  Exact\nresponse  ", tmp_path)
    assert path.read_text(encoding="utf-8") == "  Exact\nresponse  "
    assert preserve_raw_response(task, "  Exact\nresponse  ", tmp_path) == path
    with pytest.raises(DuplicateArtifactError):
        preserve_raw_response(task, "Changed", tmp_path)
    preserve_raw_response(task, "Changed", tmp_path, allow_replace=True)
    assert path.read_text(encoding="utf-8") == "Changed"
    assert load_raw_response(task, tmp_path) == "Changed"


def test_load_raw_response_returns_none_when_not_staged(tmp_path, task):
    assert load_raw_response(task, tmp_path) is None


def test_screenshot_naming_and_validation(tmp_path, task):
    path = store_screenshot(task, "capture.JPEG", b"image-bytes", tmp_path)
    assert path.name == "GEO-Q01-CGPT-EN.jpeg"
    assert path.parent.name == "ChatGPT"
    with pytest.raises(UnsupportedScreenshotError):
        store_screenshot(task, "capture.gif", b"gif", tmp_path)


def test_semicolon_list_normalization():
    assert normalize_semicolon_list("Deloitte\nMcKinsey; Deloitte") == "Deloitte; McKinsey"
