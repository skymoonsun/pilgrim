"""Fields with ``children`` (repeated rows), against real Scrapling selectors."""

from typing import Any

import pytest
from pydantic import ValidationError
from scrapling.parser import Selector

from app.crawlers.extraction import extract_data, extract_data_with_metadata
from app.schemas.crawl_config import CrawlConfigCreate

_PAGE = """
<html><body><h1>Reviews</h1>
<article class="review" data-id="r1"><b class="author">Ada</b>
  <a class="permalink" href="/r/1">link</a>
  <i class="tag">fun</i><i class="tag">short</i></article>
<article class="review" data-id="r2"><a class="permalink" href="/r/2">l</a></article>
<article class="review" data-id="r3"><b class="author">Linus</b></article>
</body></html>
"""

_CHILDREN: dict[str, Any] = {
    "id": {"selector": "./@data-id", "type": "xpath"},
    "author": {"selector": ".author"},
    "url": {"selector": "a.permalink::attr(href)"},
    "tags": {"selector": ".tag", "multiple": True},
}


def _spec(**overrides: Any) -> dict[str, Any]:
    field = {
        "selector": "article.review",
        "multiple": True,
        "children": _CHILDREN,
        **overrides,
    }
    return {"fields": {"title": {"selector": "h1"}, "reviews": field}}


def _page() -> Any:
    return Selector(content=_PAGE)


def test_rows_keep_their_own_values_when_a_child_is_missing() -> None:
    data = extract_data(_page(), _spec())

    assert data["title"] == "Reviews"
    assert [(r["id"], r["author"], r["url"]) for r in data["reviews"]] == [
        ("r1", "Ada", "/r/1"),
        ("r2", None, "/r/2"),
        ("r3", "Linus", None),
    ]
    assert [r["tags"] for r in data["reviews"]] == [["fun", "short"], [], []]


def test_xpath_rows_and_limit() -> None:
    data = extract_data(_page(), _spec(selector="//article", type="xpath", limit=2))
    assert [r["id"] for r in data["reviews"]] == ["r1", "r2"]


def test_a_single_row_is_a_dict_or_none() -> None:
    assert extract_data(_page(), _spec(multiple=False))["reviews"]["id"] == "r1"
    missing = _spec(multiple=False, selector=".x")
    assert extract_data(_page(), missing)["reviews"] is None


def test_no_matching_rows_is_an_empty_list() -> None:
    assert extract_data(_page(), _spec(selector=".x"))["reviews"] == []


def test_metadata_counts_the_rows() -> None:
    results = {r.field_name: r for r in extract_data_with_metadata(_page(), _spec())}
    assert results["title"].value == "Reviews"
    assert results["reviews"].match_count == 3
    assert "Ada" in (results["reviews"].sample or "")
    nothing = extract_data_with_metadata(_page(), _spec(selector=".x"))[1]
    assert (nothing.matched, nothing.match_count) == (False, 0)


def test_a_valid_spec_is_accepted() -> None:
    config = CrawlConfigCreate(name="x", extraction_spec=_spec(limit=5))
    assert config.extraction_spec == _spec(limit=5)


@pytest.mark.parametrize(
    "overrides",
    [
        {"selector": " "},
        {"selector": None},
        {"type": "json_path"},
        {"children": {}},
        {"children": {"a": {"type": "json_path"}}},
        {"children": {"a": {"selector": "a", "children": {"b": {}}}}},
        {"limit": 0},
        {"limit": True},
    ],
)
def test_a_malformed_spec_is_rejected(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        CrawlConfigCreate(name="x", extraction_spec=_spec(**overrides))
