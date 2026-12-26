"""Tests for ft search — HTML parsing and cache behavior."""
from pathlib import Path

import pytest

from ft_reader.search import get_search, _parse_results

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def search_html():
    path = FIXTURES / "search_anthropic_china.html"
    if not path.exists():
        pytest.fail("Search HTML fixture not found")
    return path.read_text()


def test_parse_results_finds_uuids(search_html):
    results = _parse_results(search_html)
    assert len(results) >= 5
    for r in results:
        assert r["uuid"]
        assert r["url"].startswith("https://www.ft.com/content/")


def test_parse_results_structure(search_html):
    for r in _parse_results(search_html):
        assert "uuid" in r
        assert "url" in r
        assert "title" in r
        assert "published" in r
        assert "standfirst" in r
        assert "author" in r


def test_parse_results_no_duplicates(search_html):
    results = _parse_results(search_html)
    uuids = [r["uuid"] for r in results]
    assert len(uuids) == len(set(uuids))


def _make_mock_client(html_text):
    from unittest.mock import MagicMock

    client = MagicMock()
    client._build_cookie_header.return_value = "FTSession_s=fake"
    client.user_agent = "Mozilla/5.0"
    response = MagicMock()
    response.text = html_text
    # Force the HTML-scrape fallback: newssearch JSON raises, scrape parses html_text.
    response.json.side_effect = ValueError("no json in tests")
    client._request.return_value = response
    return client


def test_get_search_returns_structured_payload(tmp_path, search_html):
    from ft_reader.cache import Cache

    client = _make_mock_client(search_html)
    cache = Cache(tmp_path / "cache")

    out = get_search("Anthropic China loopholes", limit=5, client=client, cache=cache)

    assert out["schema_version"] == 1
    assert out["query"] == "Anthropic China loopholes"
    assert "results" in out
    for result in out["results"]:
        assert "uuid" in result
    assert len(out["results"]) <= 5


def test_get_search_cache_hit(tmp_path, search_html):
    from ft_reader.cache import Cache

    client = _make_mock_client(search_html)
    cache = Cache(tmp_path / "cache")

    first = get_search("q", client=client, cache=cache)
    # Poison the mock so a second network hit would fail loudly.
    client._request.side_effect = RuntimeError("network used during cache hit")
    cached_payload = get_search("q", client=client, cache=cache)

    assert cached_payload == first


def test_get_search_no_cache_bypasses(tmp_path, search_html):
    from ft_reader.cache import Cache
    from ft_reader.search import _cache_key

    cache = Cache(tmp_path / "cache")
    poisoned = {"schema_version": 1, "query": "poisoned", "results": []}
    cache.set_json("GET", _cache_key("q", None, None), poisoned)

    client = _make_mock_client(search_html)
    second = get_search("q", client=client, cache=cache, no_cache=True)

    assert second != poisoned
    assert second["query"] == "q"
    assert second["results"]


def test_get_search_limit_applied(search_html):
    client = _make_mock_client(search_html)

    out = get_search("Anthropic China", limit=3, client=client, cache=None)

    assert len(out["results"]) <= 3


def test_live_search(pytestconfig):
    import os

    if not os.environ.get("PRTOC_LIVE_TESTS"):
        pytest.skip("Set PRTOC_LIVE_TESTS=1 to run live tests")

    from ft_reader.search import get_search as gs

    out = gs("Anthropic China loopholes", limit=5, no_cache=True)

    assert out["schema_version"] == 1
    assert len(out["results"]) >= 1
    for r in out["results"]:
        assert r["uuid"]
        assert "ft.com/content/" in r["url"]