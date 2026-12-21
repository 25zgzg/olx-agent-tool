"""Contract tests for olx_agent_tool.py.

Run from the project directory:
    python -m pip install pytest coverage
    python -m pytest -q --cov=olx_agent_tool --cov-branch --cov-report=term-missing

Expected public interface in olx_agent_tool.py:
    clean_html(html) -> str
    parse_offer(raw_offer) -> dict
    matches_filters(offer, query=None, min_price=None, max_price=None,
                    category=None, regex=None, skip_promoted=False) -> bool
    is_gpu_candidate(offer) -> bool
    format_tsv(offers) -> str
    fetch_json(url, params=None, timeout=10, retries=2) -> object
    OfferCache(db_path).filter_new(offers) -> list[dict]
    main(argv=None) -> int | None

The tests deliberately use mocked HTTP responses and temporary SQLite files;
they never make requests to OLX and never touch the real user database.
"""

from __future__ import annotations

import io
import json
import re
import urllib.error
from unittest.mock import Mock

import pytest

import olx_agent_tool as app


@pytest.fixture
def offer() -> dict:
    return {
        "id": "10001",
        "title": "NVIDIA Tesla P40 24GB",
        "price": 12500,
        "currency": "UAH",
        "url": "https://www.olx.ua/d/uk/obyavlenie/10001",
        "location": "Львів",
        "category": "Відеокарти",
        "description": "Справна відеокарта, 24 GB.",
        "is_promoted": False,
    }


@pytest.fixture
def raw_offer() -> dict:
    """Representative, deliberately small API payload."""
    return {
        "id": 10001,
        "title": "NVIDIA Tesla P40 24GB",
        "url": "https://www.olx.ua/d/uk/obyavlenie/10001",
        "price": {"value": 12500, "currency": "UAH"},
        "location": {"city": {"name": "Львів"}},
        "category": {"name": "Відеокарти"},
        "description": "Справна відеокарта, 24 GB.",
        "promotion": {"highlighted": False},
    }


def _response(payload: object, status: int = 200) -> Mock:
    response = Mock()
    response.status = status
    response.read.return_value = json.dumps(payload).encode("utf-8")
    response.__enter__ = lambda self: self
    response.__exit__ = lambda *args: None
    return response


# ---------------------------------------------------------------------------
# HTML cleanup and offer parsing
# ---------------------------------------------------------------------------


def test_clean_html_removes_tags_and_decodes_entities():
    result = app.clean_html("<p>Tesla&nbsp;P40 &amp; 24GB</p>")
    assert result == "Tesla P40 & 24GB"
    assert "<p>" not in result


def test_clean_html_removes_script_and_style_contents():
    html = "<div>Visible</div><script>alert('x')</script><style>.x{}</style>"
    result = app.clean_html(html)
    assert "Visible" in result
    assert "alert" not in result
    assert ".x" not in result


def test_clean_html_normalizes_whitespace_and_empty_input():
    assert app.clean_html("  <p>A</p>\n  <p>B</p>  ") == "A B"
    assert app.clean_html("") == ""
    assert app.clean_html(None) == ""


def test_parse_offer_extracts_normalized_fields(raw_offer):
    parsed = app.parse_offer(raw_offer)
    assert str(parsed["id"]) == "10001"
    assert parsed["title"] == "NVIDIA Tesla P40 24GB"
    assert parsed["price"] == 12500
    assert parsed["currency"] == "UAH"
    assert parsed["url"].endswith("10001")
    assert parsed["location"] == "Львів"
    assert parsed["category"] == "Відеокарти"
    assert parsed["is_promoted"] is False


def test_parse_offer_handles_missing_optional_fields():
    parsed = app.parse_offer({"id": 7, "title": "Без ціни"})
    assert str(parsed["id"]) == "7"
    assert parsed["title"] == "Без ціни"
    assert parsed.get("price") in (None, 0)
    assert parsed.get("url", "") == ""


def test_parse_offer_rejects_payload_without_id_or_title():
    with pytest.raises((ValueError, KeyError)):
        app.parse_offer({"price": 100})


# ---------------------------------------------------------------------------
# Search filters
# ---------------------------------------------------------------------------


def test_matches_filters_query_is_case_insensitive(offer):
    assert app.matches_filters(offer, query="tesla p40")
    assert app.matches_filters(offer, query="NVIDIA")
    assert not app.matches_filters(offer, query="Radeon MI50")


def test_matches_filters_price_boundaries_are_inclusive(offer):
    assert app.matches_filters(offer, min_price=12500)
    assert app.matches_filters(offer, max_price=12500)
    assert app.matches_filters(offer, min_price=12000, max_price=13000)
    assert not app.matches_filters(offer, min_price=12501)
    assert not app.matches_filters(offer, max_price=12499)


def test_matches_filters_category(offer):
    assert app.matches_filters(offer, category="Відеокарти")
    assert not app.matches_filters(offer, category="Ноутбуки")


def test_matches_filters_regex_matches_title_or_description(offer):
    assert app.matches_filters(offer, regex=r"P40\s+24GB")
    assert app.matches_filters(offer, regex=r"справна")
    assert not app.matches_filters(offer, regex=r"RTX\s*3090")


def test_matches_filters_can_skip_promoted(offer):
    offer["is_promoted"] = True
    assert app.matches_filters(offer, skip_promoted=False)
    assert not app.matches_filters(offer, skip_promoted=True)


def test_matches_filters_rejects_invalid_regex(offer):
    with pytest.raises(re.error):
        app.matches_filters(offer, regex="[")


def test_matches_filters_handles_missing_price_and_text_fields():
    minimal = {"id": "1", "title": "GPU"}
    assert app.matches_filters(minimal, query="gpu")
    assert not app.matches_filters(minimal, min_price=1)
    assert app.matches_filters(minimal, max_price=0)


# ---------------------------------------------------------------------------
# GPU watch allowlist / denylist
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    [
        "AMD Vega Frontier Edition 16GB HBM2",
        "Radeon Pro WX 9100 16GB",
        "AMD Instinct MI25 16GB",
        "NVIDIA Tesla P40 24GB",
        "NVIDIA Tesla P100 16GB HBM2",
        "AMD Instinct MI50 32GB",
        "GeForce RTX 3060 12GB",
        "Radeon RX 6800 XT 16GB",
        "GeForce RTX 4060 Ti 16GB",
        "GeForce RTX 3090 24GB",
    ],
)
def test_gpu_watch_accepts_supported_models(title):
    assert app.is_gpu_candidate({"title": title, "description": title})


@pytest.mark.parametrize(
    "title",
    [
        "Tesla K80 24GB",
        "NVIDIA Tesla M10",
        "NVIDIA Tesla M40",
        "NVIDIA Tesla M60",
        "NVIDIA GRID K1",
        "NVIDIA GRID K2",
        "RTX 3060 8GB mining",
        "RTX 4060 Ti 8GB",
        "RTX 5060 Ti 8GB",
        "CMP  minería card",
        "RTX 3090 broken, not working",
        "GPU cooler only, no graphics card",
    ],
)
def test_gpu_watch_rejects_blacklisted_or_unsuitable_listings(title):
    assert not app.is_gpu_candidate({"title": title, "description": title})


def test_gpu_watch_does_not_accept_unrelated_product():
    assert not app.is_gpu_candidate(
        {"title": "Gaming PC with RTX 2060 Super 8GB", "description": "Complete computer"}
    )


# ---------------------------------------------------------------------------
# Compact output
# ---------------------------------------------------------------------------


def test_format_tsv_has_header_and_one_row_per_offer(offer):
    result = app.format_tsv([offer])
    lines = result.rstrip("\n").splitlines()
    assert len(lines) == 2
    assert "id" in lines[0].lower()
    assert "title" in lines[0].lower()
    assert "10001" in lines[1]
    assert "Tesla P40" in lines[1]


def test_format_tsv_sanitizes_tabs_and_newlines(offer):
    offer["title"] = "Tesla\tP40\n24GB"
    result = app.format_tsv([offer])
    # A single offer must remain a single physical TSV row.
    assert len(result.rstrip("\n").splitlines()) == 2


def test_format_tsv_empty_list_is_valid():
    result = app.format_tsv([])
    assert isinstance(result, str)
    assert result.strip()  # at minimum, the column header is present


def test_format_tsv_does_not_emit_raw_html(offer):
    offer["description"] = "<b>New</b><script>bad()</script>"
    result = app.format_tsv([offer])
    assert "<b>" not in result
    assert "<script>" not in result


# ---------------------------------------------------------------------------
# HTTP / API layer (all network activity is mocked)
# ---------------------------------------------------------------------------


def test_fetch_json_returns_decoded_json(monkeypatch):
    monkeypatch.setattr(app.urllib.request, "urlopen", lambda *a, **k: _response({"data": []}))
    assert app.fetch_json("https://www.olx.ua/api/v1/offers/") == {"data": []}


def test_fetch_json_passes_timeout(monkeypatch):
    seen = {}

    def fake_urlopen(request, timeout=None):
        seen["timeout"] = timeout
        return _response({"ok": True})

    monkeypatch.setattr(app.urllib.request, "urlopen", fake_urlopen)
    app.fetch_json("https://www.olx.ua/api/v1/offers/", timeout=17)
    assert seen["timeout"] == 17


def test_fetch_json_retries_429_then_succeeds(monkeypatch):
    calls = {"count": 0}

    def fake_urlopen(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise urllib.error.HTTPError("https://www.olx.ua", 429, "Too Many Requests", {}, io.BytesIO())
        return _response({"ok": True})

    sleeps = []
    monkeypatch.setattr(app.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(app.time, "sleep", lambda seconds: sleeps.append(seconds))
    assert app.fetch_json("https://www.olx.ua/api/v1/offers/", retries=1) == {"ok": True}
    assert calls["count"] == 2
    assert len(sleeps) == 1


def test_fetch_json_does_not_retry_403(monkeypatch):
    calls = {"count": 0}

    def fake_urlopen(*args, **kwargs):
        calls["count"] += 1
        raise urllib.error.HTTPError("https://www.olx.ua", 403, "Forbidden", {}, io.BytesIO())

    monkeypatch.setattr(app.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises((urllib.error.HTTPError, RuntimeError, PermissionError)):
        app.fetch_json("https://www.olx.ua/api/v1/offers/", retries=3)
    assert calls["count"] == 1


def test_fetch_json_fails_after_retry_limit(monkeypatch):
    calls = {"count": 0}

    def fake_urlopen(*args, **kwargs):
        calls["count"] += 1
        raise urllib.error.HTTPError("https://www.olx.ua", 429, "Too Many Requests", {}, io.BytesIO())

    monkeypatch.setattr(app.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(app.time, "sleep", lambda *_: None)
    with pytest.raises((urllib.error.HTTPError, RuntimeError)):
        app.fetch_json("https://www.olx.ua/api/v1/offers/", retries=2)
    assert calls["count"] == 3


def test_fetch_json_reports_invalid_json(monkeypatch):
    response = _response({})
    response.read.return_value = b"not-json"
    monkeypatch.setattr(app.urllib.request, "urlopen", lambda *a, **k: response)
    with pytest.raises((ValueError, json.JSONDecodeError)):
        app.fetch_json("https://www.olx.ua/api/v1/offers/")


# ---------------------------------------------------------------------------
# SQLite cache / deduplication
# ---------------------------------------------------------------------------


def test_cache_returns_new_listing_once(tmp_path, offer):
    cache = app.OfferCache(tmp_path / "olx-test.db")
    first = cache.filter_new([offer.copy()])
    second = cache.filter_new([offer.copy()])
    assert len(first) == 1
    assert len(second) == 0


def test_cache_detects_price_drop(tmp_path, offer):
    cache = app.OfferCache(tmp_path / "olx-test.db")
    cache.filter_new([offer.copy()])
    cheaper = offer.copy()
    cheaper["price"] = 9800
    changed = cache.filter_new([cheaper])
    assert len(changed) == 1
    assert changed[0]["price"] == 9800
    assert changed[0].get("change") in ("drop", "price_drop", "updated")


def test_cache_ignores_same_price_update(tmp_path, offer):
    cache = app.OfferCache(tmp_path / "olx-test.db")
    cache.filter_new([offer.copy()])
    updated = offer.copy()
    updated["title"] = "Updated title, same price"
    assert cache.filter_new([updated]) == []


def test_cache_handles_empty_input(tmp_path):
    cache = app.OfferCache(tmp_path / "olx-test.db")
    assert cache.filter_new([]) == []


def test_cache_persists_between_instances(tmp_path, offer):
    db_path = tmp_path / "olx-test.db"
    app.OfferCache(db_path).filter_new([offer.copy()])
    assert app.OfferCache(db_path).filter_new([offer.copy()]) == []


def test_cache_handles_multiple_distinct_ids(tmp_path, offer):
    cache = app.OfferCache(tmp_path / "olx-test.db")
    second = offer.copy()
    second["id"] = "10002"
    second["title"] = "AMD MI50 32GB"
    results = cache.filter_new([offer.copy(), second])
    assert {str(item["id"]) for item in results} == {"10001", "10002"}


# ---------------------------------------------------------------------------
# CLI argument handling
# ---------------------------------------------------------------------------


def test_main_rejects_unknown_command():
    with pytest.raises(SystemExit):
        app.main(["not-a-command"])


def test_main_requires_offer_id_for_detail():
    with pytest.raises(SystemExit):
        app.main(["detail"])


def test_main_accepts_search_command(monkeypatch, capsys):
    captured = {}

    def fake_search(query, **kwargs):
        captured["query"] = query
        captured["kwargs"] = kwargs
        return []

    monkeypatch.setattr(app, "search_offers", fake_search)
    app.main(["search", "Tesla P40", "--max-price", "18000"])
    assert captured["query"] == "Tesla P40"
    assert captured["kwargs"].get("max_price") == 18000
    capsys.readouterr()


def test_main_accepts_gpu_watch_command(monkeypatch, capsys, tmp_path):
    captured = {}

    def fake_watch(**kwargs):
        captured.update(kwargs)
        return []

    monkeypatch.setattr(app, "gpu_watch", fake_watch)
    app.main(["gpu-watch", "--only-new", "--db", str(tmp_path / "watch.db")])
    assert captured.get("only_new") is True
    assert str(captured.get("db")) == str(tmp_path / "watch.db")
    capsys.readouterr()
