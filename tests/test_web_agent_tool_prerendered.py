"""Tests for the OLX `window.__PRERENDERED_STATE__` search parser and the degraded-fallback warning.

Fixtures are trimmed real OLX HTML pages (see tests/fixtures/):
  - olx_search_state.html      : embedded prerendered state (4 real ads) + SSR anchor cards
  - olx_search_links_only.html : anchors only, no prerendered state
"""

from __future__ import annotations

import json
import random
import re
import statistics
import sys
import urllib.parse
from pathlib import Path

import pytest

import web_agent_tool as wat

FIXTURES = Path(__file__).resolve().parent / "fixtures"
BASE_URL = "https://www.olx.ua/uk/list/q-rtx-3090/"
STATE_SOURCE = "html_prerendered_state"
# Keys `_parse_olx_item` emits (the OLX API path row shape).
API_ROW_KEYS = {"id", "t", "p", "cur", "c", "cat_id", "cond", "promo", "biz", "d", "u", "code", "search_url"}


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _state_html(state, *, anchors: str = "", semicolon: bool = True) -> str:
    """Wrap a state object (or raw JSON text) into the real `window.__PRERENDERED_STATE__ = "<escaped>";` shape."""
    text = state if isinstance(state, str) else json.dumps(state, ensure_ascii=False)
    literal = json.dumps(text, ensure_ascii=False)
    return (
        "<html><body>"
        f"{anchors}"
        f"<script>window.__PRERENDERED_STATE__= {literal}{';' if semicolon else ''}</script>"
        "</body></html>"
    )


def _ad(
    oid=1,
    title="Ad",
    price=1000,
    currency="UAH",
    city="Київ",
    region="Київська область",
    cond="Вживане",
    promo=False,
    biz=False,
    cat=458,
    url=None,
    desc="Desc",
    created="2026-12-20T10:00:00+02:00",
    refresh="2026-12-21T11:00:00+02:00",
    price_obj=None,
    params=None,
) -> dict:
    ad = {
        "id": oid,
        "title": title,
        "description": desc,
        "url": url if url is not None else f"https://www.olx.ua/d/uk/obyavlenie/ad-{oid}-ID{oid}.html",
        "isPromoted": promo,
        "isBusiness": biz,
        "category": {"id": cat, "type": "electronics"},
        "price": price_obj
        if price_obj is not None
        else {
            "budget": False,
            "free": False,
            "exchange": False,
            "displayValue": f"{price} грн.",
            "regularPrice": {"value": price, "currencyCode": currency, "currencySymbol": "грн."},
        },
        "location": {"cityName": city, "regionName": region, "districtName": None},
        "params": params if params is not None else [{"key": "state", "name": "Стан", "value": cond}],
        "createdTime": created,
        "lastRefreshTime": refresh,
        "externalUrl": None,
    }
    return ad


def _state(ads) -> dict:
    return {"listing": {"listing": {"ads": list(ads)}}}


def _fetch_resp(body: str, url: str) -> wat.FetchResponse:
    return wat.FetchResponse(
        url=url,
        final_url=url,
        status=200,
        content_type="text/html",
        body=body.encode("utf-8"),
        elapsed_ms=1.0,
    )


def _mock_fetch(monkeypatch, html: str) -> list[str]:
    """API -> HTTP 403, search HTML -> `html`. Returns the list of URLs fetched."""
    calls: list[str] = []

    def fake(url, **kwargs):
        calls.append(url)
        if "/api/v1/offers/" in url:
            raise wat.ToolError("HTTP_403", "denied", wat.EXIT_ERROR, status=403)
        return _fetch_resp(html, url)

    monkeypatch.setattr(wat, "fetch_url", fake)
    return calls


def _run_cli(monkeypatch, capsys, argv):
    monkeypatch.setattr(sys, "argv", ["web_agent_tool", *argv])
    try:
        rc = wat.main()
    except SystemExit as exc:
        rc = exc.code if isinstance(exc.code, int) else 1
    out, err = capsys.readouterr()
    return rc, out, err


def _warning_payload(err: str) -> dict:
    lines = [ln for ln in err.splitlines() if ln.strip()]
    assert len(lines) == 1, f"expected exactly one warning line on stderr, got: {err!r}"
    return json.loads(lines[0])


# ---------------------------------------------------------------------------
# 1. Parser on the real-state fixture
# ---------------------------------------------------------------------------

def test_state_fixture_keeps_real_shape_and_stays_small():
    html = _fixture("olx_search_state.html")
    assert (FIXTURES / "olx_search_state.html").stat().st_size < 60 * 1024
    assert 'window.__PRERENDERED_STATE__= "' in html
    assert '\\"listing\\"' in html  # double-escaped JS string literal, like the live page
    assert 'href="/d/uk/obyavlenie/' in html  # SSR anchor cards are present too


def test_state_fixture_rows_all_fields():
    rows = wat.parse_olx_html_search(_fixture("olx_search_state.html"), base_url=BASE_URL)
    assert [r["id"] for r in rows] == [941734562, 944163580, 903467024, 942401821]
    assert [r["p"] for r in rows] == [14500, 192000, 76900, 79999]
    assert all(r["cur"] == "UAH" for r in rows)
    assert [r["c"] for r in rows] == ["Житомир", "Золочів", "Київ", "Київ"]
    assert [r["cond"] for r in rows] == ["Вживане", "Нове", "Вживане", "Вживане"]
    assert [r["promo"] for r in rows] == [False, True, True, True]
    assert [r["biz"] for r in rows] == [False, True, False, False]
    assert [r["cat_id"] for r in rows] == [458, 458, 458, 78]
    assert [r["d"] for r in rows] == ["2026-12-20", "2026-12-22", "2026-12-23", "2026-12-22"]
    assert [r["code"] for r in rows] == ["ID11Jqb8", "ID11TC4Q", "IDZ8R2M", "ID11MdLn"]
    assert all(r["source"] == STATE_SOURCE for r in rows)
    first = rows[0]
    assert first["t"] == "KFA2 Rtx 3090 не робоча"
    # `/d/<locale>/` prefix is stripped exactly like the API path does
    assert first["u"] == "https://www.olx.ua/uk/obyavlenie/kfa2-rtx-3090-ne-robocha-ID11Jqb8.html"
    assert first["search_url"] == "https://www.olx.ua/uk/list/q-ID11Jqb8/"
    assert first["desc"].startswith("Продам Rtx 3090 24gb")


def test_state_row_shape_matches_api_path_rows():
    html = _fixture("olx_search_state.html")
    rows = wat.parse_olx_html_search(html, base_url=BASE_URL)
    assert set(rows[0]) == API_ROW_KEYS | {"desc", "source"}
    no_desc = wat.parse_olx_html_search(html, base_url=BASE_URL, include_desc=False)
    assert set(no_desc[0]) == API_ROW_KEYS | {"source"}
    assert isinstance(rows[0]["p"], int) and isinstance(rows[0]["cat_id"], int)


def test_state_prices_filter_like_numbers():
    rows = wat.parse_olx_html_search(_fixture("olx_search_state.html"), base_url=BASE_URL)
    assert [r["id"] for r in rows if r["p"] <= 20000] == [941734562]
    assert [r["id"] for r in rows if 50000 <= r["p"] <= 100000] == [903467024, 942401821]


def test_state_skip_promoted():
    rows = wat.parse_olx_html_search(_fixture("olx_search_state.html"), base_url=BASE_URL, skip_promoted=True)
    assert [r["id"] for r in rows] == [941734562]
    assert all(not r["promo"] for r in rows)


def test_state_promotion_block_flags_are_honoured():
    # An ad marked top_ad/urgent in the `promotion` block is promo even when isPromoted is False.
    ad = _ad(oid=555, promo=False)
    ad["promotion"] = {"highlighted": False, "top_ad": True, "urgent": False}
    html = _state_html(_state([ad]))
    rows = wat.parse_olx_html_search(html, base_url=BASE_URL)
    assert [r["id"] for r in rows] == [555]
    assert rows[0]["promo"] is True
    assert wat.parse_olx_html_search(html, base_url=BASE_URL, skip_promoted=True) == []


def test_state_relative_url_is_resolved_against_search_page():
    ad = _ad(oid=777, url="/d/uk/obyavlenie/relative-ad-IDrel777.html")
    rows = wat.parse_olx_html_search(_state_html(_state([ad])), base_url=BASE_URL)
    assert len(rows) == 1
    assert rows[0]["u"] == "https://www.olx.ua/uk/obyavlenie/relative-ad-IDrel777.html"
    assert rows[0]["code"] == "IDrel777"


def test_state_condition_accepts_dict_value():
    ad = _ad(oid=888, params=[{"key": "state", "name": "Стан", "value": {"label": "Нове"}}])
    rows = wat.parse_olx_html_search(_state_html(_state([ad])), base_url=BASE_URL)
    assert [r["id"] for r in rows] == [888]
    assert rows[0]["cond"] == "Нове"


def test_state_external_non_http_url_is_skipped():
    ad = _ad(oid=999, url="javascript:alert(1)")
    assert wat.parse_olx_html_search(_state_html(_state([ad])), base_url=BASE_URL) == []


def test_state_include_desc_and_max_desc_chars():
    html = _fixture("olx_search_state.html")
    rows = wat.parse_olx_html_search(html, base_url=BASE_URL, max_desc_chars=40)
    assert all(len(r["desc"]) <= 40 for r in rows)
    assert all(r["desc"] for r in rows)
    unlimited = wat.parse_olx_html_search(html, base_url=BASE_URL)
    assert len(unlimited[1]["desc"]) > 40


def test_state_preferred_over_jsonld_and_anchors():
    # Page carries both the prerendered state and link cards -> state wins, anchors are not parsed.
    html = _fixture("olx_search_state.html")
    assert "obyavlenie" in html and "__PRERENDERED_STATE__" in html
    rows = wat.parse_olx_html_search(html, base_url=BASE_URL)
    assert len(rows) == 4
    assert all(r["source"] == STATE_SOURCE for r in rows)
    assert all(r["p"] is not None for r in rows)


def test_state_duplicate_ids_are_dropped():
    ad = _ad(7, title="Dup")
    html = _state_html(_state([ad, dict(ad), _ad(8, title="Other")]))
    rows = wat.parse_olx_html_search(html, base_url=BASE_URL)
    assert [r["id"] for r in rows] == [7, 8]


def test_state_skips_ads_without_usable_id_or_url():
    ads = [
        {"title": "No id"},
        _ad(11, title="No url", url=""),
        _ad(12, title="Good"),
        _ad(13, title="External", url="", ),
    ]
    ads[3]["externalUrl"] = "https://www.olx.ua/d/uk/obyavlenie/ext-ID13.html"
    html = _state_html(_state(ads))
    rows = wat.parse_olx_html_search(html, base_url=BASE_URL)
    assert [r["id"] for r in rows] == [12, 13]
    assert rows[1]["u"] == "https://www.olx.ua/uk/obyavlenie/ext-ID13.html"


def test_state_price_edge_cases():
    ads = [
        _ad(1, price_obj={}),  # free/budget -> no regularPrice
        _ad(2, price_obj={"regularPrice": {"value": None, "currencyCode": "UAH"}}),
        _ad(3, price_obj={"regularPrice": {"value": True, "currencyCode": "UAH"}}),
        _ad(4, price_obj={"regularPrice": {"value": "14500", "currencyCode": "UAH"}}),
        _ad(5, price_obj={"regularPrice": {"value": 900, "currencyCode": "USD"}}),
        _ad(6, price_obj={"regularPrice": {"value": 1500}}),
    ]
    rows = wat.parse_olx_html_search(_state_html(_state(ads)), base_url=BASE_URL)
    by_id = {r["id"]: r for r in rows}
    assert by_id[1]["p"] is None and by_id[1]["cur"] == "UAH"
    assert by_id[2]["p"] is None
    assert by_id[3]["p"] is None
    assert by_id[4]["p"] == 14500
    assert by_id[5]["p"] == 900 and by_id[5]["cur"] == "USD"
    assert by_id[6]["p"] == 1500 and by_id[6]["cur"] == "UAH"


def test_state_condition_city_and_date_fallbacks():
    ad = _ad(21, city="", region="Львівська область", cond="", params=[{"key": "state", "value": ""}], refresh="")
    ad["location"] = {"regionName": "Львівська область"}
    rows = wat.parse_olx_html_search(_state_html(_state([ad])), base_url=BASE_URL)
    assert rows[0]["c"] == "Львівська область"  # falls back to region like the API path
    assert rows[0]["cond"] == ""
    assert rows[0]["d"] == "2026-12-20"  # falls back to createdTime


# ---------------------------------------------------------------------------
# 2. Missing / corrupt state -> anchor links
# ---------------------------------------------------------------------------

def test_links_only_fixture_falls_back_to_anchors():
    rows = wat.parse_olx_html_search(_fixture("olx_search_links_only.html"), base_url=BASE_URL)
    assert len(rows) == 2
    assert all(r["source"] == "html_links_fallback" for r in rows)
    assert all(r["p"] is None for r in rows)
    assert [r["code"] for r in rows] == ["ID11Jqb8", "IDZ8R2M"]
    assert rows[0]["promo"] is False and rows[1]["promo"] is True


ANCHORS = '<a href="/d/uk/obyavlenie/card-ABC.html">Card Title</a>'


@pytest.mark.parametrize(
    "state",
    [
        {},
        {"listing": {}},
        {"listing": {"listing": {}}},
        {"listing": {"listing": {"ads": []}}},
        {"listing": {"listing": {"ads": "oops"}}},
        {"listing": {"listing": {"ads": {"a": 1}}}},
        {"listing": {"listing": {"ads": [None, "x", 5]}}},
        {"listing": []},
        [],
        "[]",
        "not json at all",
        "",
    ],
)
def test_empty_or_broken_state_falls_back_to_anchors(state):
    rows = wat.parse_olx_html_search(_state_html(state, anchors=ANCHORS), base_url=BASE_URL)
    assert len(rows) == 1
    assert rows[0]["source"] == "html_links_fallback"
    assert rows[0]["p"] is None
    assert rows[0]["t"] == "Card Title"


@pytest.mark.parametrize(
    "script",
    [
        'window.__PRERENDERED_STATE__ = "{truncated',
        'window.__PRERENDERED_STATE__ = "{\\"listing\\":}";',
        'window.__PRERENDERED_STATE__ = "\\"just a string\\"";',
        'window.__PRERENDERED_STATE__ = "12345";',
        'window.__PRERENDERED_STATE__ = "";',
        "window.__PRERENDERED_STATE__ = ;",
        "window.__PRERENDERED_STATE__ = null;",
        'window.__PRERENDERED_STATE__ = "\u0000\u0001";',
    ],
)
def test_garbage_state_script_never_raises(script):
    html = f"<html><body>{ANCHORS}<script>{script}</script></body></html>"
    rows = wat.parse_olx_html_search(html, base_url=BASE_URL)
    assert [r["source"] for r in rows] == ["html_links_fallback"]
    assert wat.parse_olx_prerendered_state(html, BASE_URL) == []


def test_state_without_semicolon_and_with_spaces():
    ad = _ad(31, title="No semicolon")
    html = _state_html(_state([ad]), semicolon=False)
    rows = wat.parse_olx_html_search(html, base_url=BASE_URL)
    assert [r["id"] for r in rows] == [31]
    literal = json.dumps(json.dumps(_state([ad]), ensure_ascii=False), ensure_ascii=False)
    spaced = f"<html><body><script>window.__PRERENDERED_STATE__  =\n  {literal} ;</script></body></html>"
    assert [r["id"] for r in wat.parse_olx_html_search(spaced, base_url=BASE_URL)] == [31]


def test_unicode_escapes_and_non_ascii_decode():
    ad = _ad(41, title="Відеокарта КFA2 ❄", city="Житомир", desc="Стан: Вживане — 14500 грн.")
    # ensure_ascii=True turns the inner JSON into \uXXXX escapes, so the JS literal carries \\uXXXX.
    text = json.dumps(_state([ad]), ensure_ascii=True)
    assert "\\u0412" in text
    html = _state_html(text)
    assert '\\\\u0412' in html
    rows = wat.parse_olx_html_search(html, base_url=BASE_URL)
    assert len(rows) == 1
    assert rows[0]["t"] == "Відеокарта КFA2 ❄"
    assert rows[0]["c"] == "Житомир"
    assert rows[0]["desc"] == "Стан: Вживане — 14500 грн."
    # Raw non-ASCII in the JSON text (what the live page actually serves) must decode the same way.
    raw_html = _state_html(_state([ad]))
    assert wat.parse_olx_html_search(raw_html, base_url=BASE_URL)[0]["t"] == "Відеокарта КFA2 ❄"


def test_truncated_state_fixture_never_raises():
    html = _fixture("olx_search_state.html")
    rng = random.Random(7)
    for _ in range(60):
        cut = rng.randrange(1, len(html))
        try:
            wat.parse_olx_html_search(html[:cut], base_url=BASE_URL)
        except Exception as e:  # noqa: BLE001
            pytest.fail(f"parse_olx_html_search raised {type(e).__name__}: {e!r} for cut={cut}")
    # Corrupt one random character inside the state script: still no exception.
    i = html.index("window.__PRERENDERED_STATE__")
    for _ in range(30):
        pos = i + rng.randrange(0, len(html) - i)
        mutated = html[:pos] + rng.choice('"\\{}[]:,\x00z') + html[pos + 1 :]
        try:
            wat.parse_olx_html_search(mutated, base_url=BASE_URL)
        except Exception as e:  # noqa: BLE001
            pytest.fail(f"parse_olx_html_search raised {type(e).__name__}: {e!r} at pos={pos}")


def test_state_does_not_break_jsonld_parsing_when_absent():
    # Regression guard: JSON-LD path stays intact when there is no prerendered state.
    obj = {"@type": "ItemList", "itemListElement": [{"item": {"name": "Ld", "sku": "5", "url": "https://www.olx.ua/d/uk/obyavlenie/x-ID5.html", "offers": {"price": 500}}}]}
    html = f'<script type="application/ld+json">{json.dumps(obj)}</script>'
    rows = wat.parse_olx_html_search(html, base_url=BASE_URL)
    assert [r["source"] for r in rows] == ["html_jsonld_fallback"]
    assert rows[0]["p"] == 500


# ---------------------------------------------------------------------------
# 3. CLI: real prices, no warning; links-only -> one warning line
# ---------------------------------------------------------------------------

def test_cli_state_fixture_max_price_tsv(monkeypatch, capsys):
    calls = _mock_fetch(monkeypatch, _fixture("olx_search_state.html"))
    rc, out, err = _run_cli(monkeypatch, capsys, ["search-olx", "rtx 3090", "--max-price", "20000", "--format", "tsv"])
    assert rc == 0
    lines = out.strip().splitlines()
    header = lines[0].split("\t")
    assert header == ["id", "price", "cat", "st", "city", "title", "url", "code", "desc"]
    assert len(lines) == 2  # only the 14 500 UAH offer survives --max-price 20000
    cells = dict(zip(header, lines[1].split("\t")))
    assert cells["id"] == "941734562"
    assert cells["price"] == "14500UAH"
    assert cells["city"] == "Житомир"
    assert cells["cat"] == "458"
    assert err == ""  # real prices -> no warning
    assert calls[0].startswith(wat.OLX_API_BASE)


def test_cli_state_fixture_json_sources(monkeypatch, capsys):
    _mock_fetch(monkeypatch, _fixture("olx_search_state.html"))
    rc, out, err = _run_cli(monkeypatch, capsys, ["search-olx", "rtx 3090", "--format", "json", "--skip-promoted"])
    assert rc == 0 and err == ""
    rows = json.loads(out)
    assert [r["id"] for r in rows] == [941734562]
    assert rows[0]["source"] == STATE_SOURCE
    assert rows[0]["p"] == 14500


def test_cli_links_only_warns_and_stdout_stays_tsv(monkeypatch, capsys):
    _mock_fetch(monkeypatch, _fixture("olx_search_links_only.html"))
    rc, out, err = _run_cli(monkeypatch, capsys, ["search-olx", "rtx 3090", "--format", "tsv"])
    assert rc == 0
    lines = out.strip().splitlines()
    header = lines[0].split("\t")
    assert header[:3] == ["id", "price", "cat"]
    assert len(lines) == 3
    assert dict(zip(header, lines[1].split("\t")))["price"] == ""  # empty cell, not "n/a"
    payload = _warning_payload(err)
    assert list(payload) == ["warnings"]
    assert len(payload["warnings"]) == 1
    assert "anchor links" in payload["warnings"][0]
    assert "detail-olx" in payload["warnings"][0]


def test_cli_links_only_warns_in_json_mode(monkeypatch, capsys):
    _mock_fetch(monkeypatch, _fixture("olx_search_links_only.html"))
    rc, out, err = _run_cli(monkeypatch, capsys, ["search-olx", "rtx 3090", "--format", "json"])
    assert rc == 0
    rows = json.loads(out)  # stdout stays pure JSON
    assert len(rows) == 2 and all(r["p"] is None for r in rows)
    assert _warning_payload(err)["warnings"][0] == wat._LINKS_FALLBACK_WARNING


def test_cli_links_only_stats_only_warns_with_priced_zero(monkeypatch, capsys):
    _mock_fetch(monkeypatch, _fixture("olx_search_links_only.html"))
    rc, out, err = _run_cli(monkeypatch, capsys, ["search-olx", "rtx 3090", "--stats-only", "--format", "tsv"])
    assert rc == 0
    assert "count=2 priced=0" in out
    assert _warning_payload(err)["warnings"][0] == wat._LINKS_FALLBACK_WARNING


def test_cli_warnings_and_errors_share_one_stderr_json_line(monkeypatch, capsys):
    def fake(url, **kwargs):
        if "/api/v1/offers/" in url:
            if "query=bad" in url:
                raise wat.ToolError("HTTP_500", "boom", wat.EXIT_ERROR, status=500)
            raise wat.ToolError("HTTP_403", "denied", wat.EXIT_ERROR, status=403)
        return _fetch_resp(_fixture("olx_search_links_only.html"), url)

    monkeypatch.setattr(wat, "fetch_url", fake)
    rc, out, err = _run_cli(
        monkeypatch, capsys, ["search-olx", "good", "bad", "--format", "json", "--concurrency", "1"]
    )
    assert rc == 0
    payload = json.loads(out)  # stdout stays pure JSON
    assert len(payload["results"]) == 2
    assert payload["errors"][0]["query"] == "bad"
    diag = _warning_payload(err)  # exactly ONE parseable JSON line on stderr
    assert list(diag) == ["warnings", "errors"]
    assert diag["warnings"] == [wat._LINKS_FALLBACK_WARNING]
    assert diag["errors"][0]["error_code"] == "HTTP_500"


def test_cli_errors_only_stderr_has_no_warnings_key(monkeypatch, capsys):
    def fake(url, **kwargs):
        raise wat.ToolError("HTTP_500", "boom", wat.EXIT_ERROR, status=500)

    monkeypatch.setattr(wat, "fetch_url", fake)
    rc, out, err = _run_cli(monkeypatch, capsys, ["search-olx", "q", "--format", "json"])
    assert rc == 1
    assert json.loads(out) == []
    assert list(json.loads(err)) == ["errors"]


def test_cli_warnings_only_stderr_has_no_errors_key(monkeypatch, capsys):
    _mock_fetch(monkeypatch, _fixture("olx_search_links_only.html"))
    rc, _, err = _run_cli(monkeypatch, capsys, ["search-olx", "rtx 3090", "--format", "json"])
    assert rc == 0
    assert list(_warning_payload(err)) == ["warnings"]


def test_cli_api_rows_emit_no_warning(monkeypatch, capsys):
    item = {
        "id": 1,
        "title": "Api Offer",
        "url": "https://www.olx.ua/d/uk/obyavlenie/api-ID1.html",
        "params": [{"key": "price", "value": {"value": 1000, "currency": "UAH"}}],
    }
    monkeypatch.setattr(wat, "fetch_url", lambda url, **kw: wat.FetchResponse(
        url=url, final_url=url, status=200, content_type="application/json",
        body=json.dumps({"data": [item]}).encode("utf-8"), elapsed_ms=1.0,
    ))
    rc, out, err = _run_cli(monkeypatch, capsys, ["search-olx", "q", "--format", "json"])
    assert rc == 0 and err == ""
    assert json.loads(out)[0]["p"] == 1000


# ---------------------------------------------------------------------------
# 4. Stats / summary use the real prices
# ---------------------------------------------------------------------------

def test_stats_only_and_summary_reflect_state_prices(monkeypatch, capsys):
    _mock_fetch(monkeypatch, _fixture("olx_search_state.html"))
    rc, out, err = _run_cli(monkeypatch, capsys, ["search-olx", "rtx 3090", "--stats-only", "--format", "json"])
    assert rc == 0 and err == ""
    stats = json.loads(out)
    assert stats["count"] == 4 and stats["priced"] == 4
    assert stats["min"] == 14500 and stats["max"] == 192000
    assert stats["cur"] == "UAH"
    assert stats["cats"] == {"458": 3, "78": 1}  # JSON object keys are strings

    rc, out, err = _run_cli(
        monkeypatch, capsys, ["search-olx", "rtx 3090", "--summary", "--summary-top", "2", "--format", "json"]
    )
    assert rc == 0 and err == ""
    summary = json.loads(out)
    assert [t["id"] for t in summary["top"]] == [941734562, 903467024]
    assert [t["p"] for t in summary["top"]] == [14500, 76900]
    assert summary["top"][0]["c"] == "Житомир"

    rc, out, err = _run_cli(monkeypatch, capsys, ["search-olx", "rtx 3090", "--summary", "--format", "tsv"])
    assert rc == 0 and err == ""
    assert "count=4 priced=4" in out
    assert "min=14500 max=192000" in out
    assert "941734562:14500:" in out


def test_compute_price_stats_on_prerendered_rows():
    rows = wat.parse_olx_html_search(_fixture("olx_search_state.html"), base_url=BASE_URL)
    stats = wat.compute_price_stats(rows)
    assert stats["count"] == 4 and stats["priced"] == 4
    assert stats["median"] == round(statistics.median([14500, 76900, 79999, 192000]))
    assert stats["min"] == 14500 and stats["max"] == 192000


# ---------------------------------------------------------------------------
# 5. Help text documents the fallback chain
# ---------------------------------------------------------------------------

def test_search_olx_help_documents_fallback_chain(monkeypatch, capsys):
    rc, out, err = _run_cli(monkeypatch, capsys, ["search-olx", "--help"])
    assert rc == 0 and err == ""
    flat = re.sub(r"\s+", " ", out)
    assert "window.__PRERENDERED_STATE__" in flat
    assert "anchor links" in flat
    assert "source" in flat


# ---------------------------------------------------------------------------
# 6. Multi-page pagination (--pages/--max-pages) + total listing metadata
# ---------------------------------------------------------------------------

PAGINATION_KEYS = {"total_available", "fetched", "pages_fetched"}


def _paged_state(ads, *, page_number=0, total_elements=None, total_pages=None) -> dict:
    """`_state()` with the pagination counters OLX ships next to the ads."""
    listing = {"ads": list(ads), "pageNumber": page_number}
    if total_elements is not None:
        listing["totalElements"] = total_elements
    if total_pages is not None:
        listing["totalPages"] = total_pages
    return {"listing": {"listing": listing}}


def _api_item(oid, *, title=None, price=1000, currency="UAH") -> dict:
    return {
        "id": oid,
        "title": title or f"Offer {oid}",
        "url": f"https://www.olx.ua/d/uk/obyavlenie/offer-{oid}-ID{oid}.html",
        "params": [
            {"key": "price", "value": {"value": price, "currency": currency}},
            {"key": "state", "value": {"label": "Вживане"}},
        ],
        "location": {"city": {"name": "Київ"}, "region": {"name": "Київська область"}},
        "category": {"id": 458},
        "promotion": {},
        "business": False,
    }


def _query_params(url: str) -> dict[str, list[str]]:
    return urllib.parse.parse_qs(urllib.parse.urlparse(url).query)


def _html_calls(calls: list[str]) -> list[str]:
    return [u for u in calls if "/api/v1/offers/" not in u]


def _mock_api_pages(monkeypatch, pages: dict[int, list[dict]], *, total_elements=None) -> list[str]:
    """API-only fake: `pages[offset]` items bundled with a `metadata.total_elements` block. Returns the fetched URLs."""
    calls: list[str] = []

    def fake(url, **kwargs):
        calls.append(url)
        offset = int(_query_params(url).get("offset", ["0"])[0])
        payload: dict = {"data": pages.get(offset, [])}
        if total_elements is not None:
            payload["metadata"] = {"total_elements": total_elements}
        return _fetch_resp(json.dumps(payload), url)

    monkeypatch.setattr(wat, "fetch_url", fake)
    return calls


def _mock_html_pages(monkeypatch, html_by_page: dict[int, str]) -> list[str]:
    """API -> HTTP 403, search HTML -> `html_by_page[page]` (1-based `?page=`). Returns the fetched URLs."""
    calls: list[str] = []

    def fake(url, **kwargs):
        calls.append(url)
        if "/api/v1/offers/" in url:
            raise wat.ToolError("HTTP_403", "denied", wat.EXIT_ERROR, status=403)
        page = int(_query_params(url).get("page", ["1"])[0])
        return _fetch_resp(html_by_page.get(page, ""), url)

    monkeypatch.setattr(wat, "fetch_url", fake)
    return calls


def test_pagination_api_three_pages_offsets_and_no_fourth_request(monkeypatch, capsys):
    pages = {0: [_api_item(1), _api_item(2)], 2: [_api_item(3), _api_item(4)], 4: [_api_item(5), _api_item(6)]}
    calls = _mock_api_pages(monkeypatch, pages, total_elements=6)
    rc, out, err = _run_cli(monkeypatch, capsys, ["search-olx", "q", "--pages", "3", "--limit", "2", "--format", "json"])
    assert rc == 0
    assert [r["id"] for r in json.loads(out)] == [1, 2, 3, 4, 5, 6]
    assert [int(_query_params(u)["offset"][0]) for u in calls] == [0, 2, 4]
    assert [int(_query_params(u)["limit"][0]) for u in calls] == [2, 2, 2]
    assert len(calls) == 3  # total_elements reached on page 3 -> no 4th request
    assert _warning_payload(err)["pagination"] == {"total_available": 6, "fetched": 6, "pages_fetched": 3}


def test_pagination_html_state_three_pages_and_page_params(monkeypatch, capsys):
    html = {
        1: _state_html(_paged_state([_ad(1), _ad(2)], page_number=0, total_elements=6, total_pages=3)),
        2: _state_html(_paged_state([_ad(3), _ad(4)], page_number=1, total_elements=6, total_pages=3)),
        3: _state_html(_paged_state([_ad(5), _ad(6)], page_number=2, total_elements=6, total_pages=3)),
    }
    calls = _mock_html_pages(monkeypatch, html)
    rc, out, err = _run_cli(monkeypatch, capsys, ["search-olx", "q", "--pages", "3", "--limit", "2", "--format", "json"])
    assert rc == 0
    assert [r["id"] for r in json.loads(out)] == [1, 2, 3, 4, 5, 6]
    html_calls = _html_calls(calls)
    assert len(html_calls) == 3
    assert "page=" not in html_calls[0]  # page 1 keeps today's exact URL
    assert "page=2" in html_calls[1] and "page=3" in html_calls[2]
    assert _warning_payload(err)["pagination"] == {"total_available": 6, "fetched": 6, "pages_fetched": 3}


def test_pagination_html_promoted_duplicate_across_pages_kept_once(monkeypatch, capsys):
    page1 = _state_html(_paged_state([_ad(1, title="First"), _ad(2, title="Original")], total_pages=2))
    page2 = _state_html(
        _paged_state([_ad(2, title="Promoted repeat", promo=True), _ad(3, title="Third")], page_number=1, total_pages=2)
    )
    _mock_html_pages(monkeypatch, {1: page1, 2: page2})
    rc, out, _ = _run_cli(monkeypatch, capsys, ["search-olx", "q", "--pages", "2", "--limit", "5", "--format", "json"])
    assert rc == 0
    rows = json.loads(out)
    assert [r["id"] for r in rows] == [1, 2, 3]
    assert rows[1]["t"] == "Original" and rows[1]["promo"] is False  # first (page 1) copy wins


def test_pagination_stops_on_empty_page(monkeypatch, capsys):
    html = {
        1: _state_html(_paged_state([_ad(1), _ad(2)], total_pages=3)),
        2: _state_html(_paged_state([], page_number=1, total_pages=3)),
        3: _state_html(_paged_state([_ad(5)], page_number=2, total_pages=3)),
    }
    calls = _mock_html_pages(monkeypatch, html)
    rc, out, err = _run_cli(
        monkeypatch, capsys, ["search-olx", "q", "--pages", "3", "--limit", "5", "--stats-only", "--format", "json"]
    )
    assert rc == 0 and err == ""
    stats = json.loads(out)
    assert stats["count"] == 2  # page 1 only
    assert stats["fetched"] == 2 and stats["pages_fetched"] == 2  # the empty page 2 was still requested
    assert stats["total_available"] is None
    assert len(_html_calls(calls)) == 2  # page 3 was never requested


def test_pagination_stops_when_a_page_adds_no_new_ids(monkeypatch, capsys):
    html = {
        1: _state_html(_paged_state([_ad(1), _ad(2)], total_pages=5)),
        2: _state_html(_paged_state([_ad(1), _ad(2)], page_number=1, total_pages=5)),
        3: _state_html(_paged_state([_ad(9)], page_number=2, total_pages=5)),
    }
    calls = _mock_html_pages(monkeypatch, html)
    rc, out, err = _run_cli(
        monkeypatch, capsys, ["search-olx", "q", "--pages", "4", "--limit", "5", "--stats-only", "--format", "json"]
    )
    assert rc == 0 and err == ""
    stats = json.loads(out)
    assert stats["count"] == 2 and stats["fetched"] == 2 and stats["pages_fetched"] == 2
    html_calls = _html_calls(calls)
    assert len(html_calls) == 2
    assert not any("page=3" in u for u in html_calls)


def test_pagination_html_limit_caps_total_rows(monkeypatch, capsys):
    # The HTML fallback caps total rows at --limit * --pages instead of slicing every page.
    html = {
        1: _state_html(_paged_state([_ad(1), _ad(2), _ad(3), _ad(4)], total_pages=3)),
        2: _state_html(_paged_state([_ad(5), _ad(6), _ad(7), _ad(8)], page_number=1, total_pages=3)),
    }
    calls = _mock_html_pages(monkeypatch, html)
    rc, out, err = _run_cli(monkeypatch, capsys, ["search-olx", "q", "--pages", "3", "--limit", "1", "--format", "json"])
    assert rc == 0
    assert [r["id"] for r in json.loads(out)] == [1, 2, 3]  # cap of 1 * 3, not one row per page
    assert len(_html_calls(calls)) == 1  # page 1 alone filled the cap
    assert _warning_payload(err)["pagination"] == {"total_available": None, "fetched": 3, "pages_fetched": 1}

    # 2 ads per page against a cap of 2 * 2 rows -> the second page is needed.
    two_page = {
        1: _state_html(_paged_state([_ad(1), _ad(2)])),
        2: _state_html(_paged_state([_ad(3), _ad(4)], page_number=1)),
    }
    calls = _mock_html_pages(monkeypatch, two_page)
    rc, out, err = _run_cli(monkeypatch, capsys, ["search-olx", "q", "--pages", "2", "--limit", "2", "--format", "json"])
    assert rc == 0
    assert [r["id"] for r in json.loads(out)] == [1, 2, 3, 4]
    assert len(_html_calls(calls)) == 2
    assert _warning_payload(err)["pagination"] == {"total_available": None, "fetched": 4, "pages_fetched": 2}


def test_pagination_stats_only_json_reports_metadata(monkeypatch, capsys):
    _mock_api_pages(monkeypatch, {0: [_api_item(1), _api_item(2)], 2: [_api_item(3), _api_item(4)]}, total_elements=7)
    rc, out, err = _run_cli(
        monkeypatch, capsys, ["search-olx", "q", "--pages", "2", "--limit", "2", "--stats-only", "--format", "json"]
    )
    assert rc == 0 and err == ""
    stats = json.loads(out)
    assert stats["count"] == 4
    assert stats["total_available"] == 7 and stats["fetched"] == 4 and stats["pages_fetched"] == 2


def test_pagination_summary_tsv_inserts_metadata_before_top(monkeypatch, capsys):
    _mock_api_pages(
        monkeypatch,
        {
            0: [_api_item(1, price=500), _api_item(2, price=100)],
            2: [_api_item(3, price=300), _api_item(4, price=900)],
        },
        total_elements=7,
    )
    rc, out, err = _run_cli(
        monkeypatch, capsys, ["search-olx", "q", "--pages", "2", "--limit", "2", "--summary", "--format", "tsv"]
    )
    assert rc == 0 and err == ""
    line = out.strip()
    assert " total_available=7 fetched=4 pages_fetched=2" in line
    assert line.index(" cats={") < line.index(" total_available=") < line.index(" top=")


def test_pagination_listing_mode_keeps_stdout_shape_and_adds_diag_key(monkeypatch, capsys):
    _mock_api_pages(monkeypatch, {0: [_api_item(1), _api_item(2)], 2: [_api_item(3), _api_item(4)]}, total_elements=7)
    rc, out, err = _run_cli(monkeypatch, capsys, ["search-olx", "q", "--pages", "2", "--limit", "2", "--format", "json"])
    assert rc == 0
    rows = json.loads(out)  # still a plain list of offer rows
    assert [r["id"] for r in rows] == [1, 2, 3, 4]
    assert set(rows[0]) == API_ROW_KEYS | {"desc", "query"}
    assert not any(PAGINATION_KEYS & set(r) for r in rows)
    diag = _warning_payload(err)
    assert list(diag) == ["pagination"]
    assert diag["pagination"] == {"total_available": 7, "fetched": 4, "pages_fetched": 2}


@pytest.mark.parametrize("flag", ["--pages", "--max-pages"])
@pytest.mark.parametrize("bad", ["0", "-1", "abc"])
def test_pagination_bad_page_counts_are_invalid_input(monkeypatch, capsys, flag, bad):
    rc, out, err = _run_cli(monkeypatch, capsys, ["search-olx", "q", flag, bad])
    assert rc == wat.EXIT_BLOCKED_INPUT
    assert out == ""
    payload = json.loads(err)
    assert payload["error_code"] == "INVALID_INPUT"
    assert flag in payload["message"]


def test_pagination_pages_clamped_by_max_pages(monkeypatch, capsys):
    calls = _mock_api_pages(monkeypatch, {0: [_api_item(1), _api_item(2)], 2: [_api_item(3)], 4: [_api_item(4)]})
    rc, out, err = _run_cli(
        monkeypatch, capsys, ["search-olx", "q", "--pages", "5", "--max-pages", "2", "--limit", "2", "--format", "json"]
    )
    assert rc == 0
    assert [int(_query_params(u)["offset"][0]) for u in calls] == [0, 2]
    assert [r["id"] for r in json.loads(out)] == [1, 2, 3]
    diag = _warning_payload(err)
    assert any("clamped to --max-pages 2" in w for w in diag["warnings"])
    assert diag["pagination"]["pages_fetched"] == 2


def test_pagination_html_url_carries_sort_and_currency_only_when_non_default(monkeypatch, capsys):
    html = _state_html(_paged_state([_ad(1, price=1000)]))
    calls = _mock_html_pages(monkeypatch, {1: html})
    rc, out, _ = _run_cli(
        monkeypatch, capsys, ["search-olx", "q", "--sort", "price:asc", "--currency", "USD", "--format", "json"]
    )
    assert rc == 0 and json.loads(out)
    url = _html_calls(calls)[0]
    assert "search%5Border%5D=price%3Aasc" in url
    assert "currency=USD" in url

    calls = _mock_html_pages(monkeypatch, {1: html})
    rc, out, _ = _run_cli(monkeypatch, capsys, ["search-olx", "q", "--format", "json"])
    assert rc == 0 and json.loads(out)
    default_url = _html_calls(calls)[0]
    assert default_url == wat.OLX_HTML_SEARCH_BASE + "/q-q/"
    assert "search%5Border%5D" not in default_url
    assert "currency=" not in default_url
    assert "page=" not in default_url


def test_pagination_html_category_filter_is_local_and_never_in_url(monkeypatch, capsys):
    ads = [_ad(1, cat=458), _ad(2, cat=458), _ad(3, cat=78)]
    calls = _mock_html_pages(monkeypatch, {1: _state_html(_paged_state(ads))})
    rc, out, _ = _run_cli(
        monkeypatch, capsys, ["search-olx", "q", "--category-id", "458", "--pages", "1", "--format", "json"]
    )
    assert rc == 0
    assert [r["id"] for r in json.loads(out)] == [1, 2]
    assert all("category_id" not in u for u in _html_calls(calls))


def test_pagination_delay_is_slept_between_pages_only(monkeypatch, capsys):
    sleeps: list[float] = []
    monkeypatch.setattr(wat.time, "sleep", lambda s: sleeps.append(s))

    _mock_api_pages(monkeypatch, {0: [_api_item(1)], 1: [_api_item(2)], 2: [_api_item(3)]})
    rc, out, _ = _run_cli(
        monkeypatch, capsys, ["search-olx", "q", "--pages", "3", "--limit", "1", "--delay", "0.5", "--format", "json"]
    )
    assert rc == 0 and [r["id"] for r in json.loads(out)] == [1, 2, 3]
    assert sleeps == [0.5, 0.5]  # never before page 1, never after the last page

    sleeps.clear()
    _mock_api_pages(monkeypatch, {0: [_api_item(1)], 1: [_api_item(2)]})
    rc, _, _ = _run_cli(
        monkeypatch, capsys, ["search-olx", "q", "--pages", "2", "--limit", "1", "--delay", "0", "--format", "json"]
    )
    assert rc == 0 and sleeps == []

    sleeps.clear()
    html = {
        1: _state_html(_paged_state([_ad(1)], total_pages=2)),
        2: _state_html(_paged_state([_ad(2)], page_number=1, total_pages=2)),
    }
    _mock_html_pages(monkeypatch, html)
    rc, _, _ = _run_cli(
        monkeypatch, capsys, ["search-olx", "q", "--pages", "2", "--limit", "1", "--delay", "0.25", "--format", "json"]
    )
    assert rc == 0 and sleeps == [0.25]


def test_pagination_html_total_is_reported_at_any_page_count(monkeypatch, capsys):
    # The real fixture ships totalElements=131: --stats-only must surface it even at the default --pages 1.
    _mock_fetch(monkeypatch, _fixture("olx_search_state.html"))
    rc, out, err = _run_cli(
        monkeypatch, capsys, ["search-olx", "rtx 3090", "--pages", "1", "--stats-only", "--format", "json"]
    )
    assert rc == 0 and err == ""
    single = json.loads(out)
    assert single["total_available"] == 131 and single["fetched"] == 4 and single["pages_fetched"] == 1
    assert single["count"] == 4

    page1 = _state_html(_paged_state([_ad(1), _ad(2)], total_elements=6, total_pages=3))
    _mock_html_pages(
        monkeypatch, {1: page1, 2: _state_html(_paged_state([_ad(3)], page_number=1, total_elements=6, total_pages=3))}
    )
    rc, out, err = _run_cli(monkeypatch, capsys, ["search-olx", "q", "--pages", "2", "--stats-only", "--format", "json"])
    assert rc == 0 and err == ""
    paged = json.loads(out)
    assert paged["total_available"] == 6 and paged["fetched"] == 3 and paged["pages_fetched"] == 2


def test_pagination_multi_query_stats_metadata_keys_match(monkeypatch, capsys):
    table = {
        "alpha": {0: [_api_item(1), _api_item(2)], 2: [_api_item(3)]},
        "beta": {0: [_api_item(4)]},
    }

    def fake(url, **kwargs):
        qs = _query_params(url)
        name = qs["query"][0]
        offset = int(qs.get("offset", ["0"])[0])
        payload = {"data": table.get(name, {}).get(offset, []), "metadata": {"total_elements": 3}}
        return _fetch_resp(json.dumps(payload), url)

    monkeypatch.setattr(wat, "fetch_url", fake)
    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        ["search-olx", "alpha", "beta", "--pages", "2", "--limit", "2", "--stats-only", "--format", "json", "--concurrency", "2"],
    )
    assert rc == 0 and err == ""
    payload = json.loads(out)
    total = payload["total"]
    assert set(payload["by_query"]["alpha"]) == set(total) == set(payload["by_query"]["beta"])
    assert total["total_available"] == 6 and total["fetched"] == 4 and total["pages_fetched"] == 4
    assert payload["by_query"]["alpha"]["total_available"] == 3
    assert payload["by_query"]["alpha"]["fetched"] == 3 and payload["by_query"]["alpha"]["pages_fetched"] == 2
    # beta's page 2 came back empty -> the query stops there, but that page was still requested
    assert payload["by_query"]["beta"]["fetched"] == 1 and payload["by_query"]["beta"]["pages_fetched"] == 2


def test_pagination_default_flags_on_real_fixture_stay_single_page(monkeypatch, capsys):
    calls = _mock_fetch(monkeypatch, _fixture("olx_search_state.html"))
    rc, out, err = _run_cli(monkeypatch, capsys, ["search-olx", "rtx 3090", "--format", "json"])
    assert rc == 0 and err == ""
    rows = json.loads(out)
    assert [r["id"] for r in rows] == [941734562, 944163580, 903467024, 942401821]
    assert not any(PAGINATION_KEYS & set(r) for r in rows)
    assert calls[1] == f"{wat.OLX_HTML_SEARCH_BASE}/q-rtx-3090/"  # no ?page= on the first page
    assert len(calls) == 2


def test_pagination_api_later_page_error_keeps_earlier_rows(monkeypatch, capsys):
    def fake(url, **kwargs):
        if _query_params(url).get("offset", ["0"])[0] != "0":
            raise wat.ToolError("HTTP_500", "boom", wat.EXIT_ERROR, status=500)
        return _fetch_resp(json.dumps({"data": [_api_item(1), _api_item(2)]}), url)

    monkeypatch.setattr(wat, "fetch_url", fake)
    rc, out, err = _run_cli(
        monkeypatch, capsys, ["search-olx", "q", "--pages", "2", "--limit", "2", "--stats-only", "--format", "json"]
    )
    assert rc == 0
    stats = json.loads(out)
    assert stats["count"] == 2  # page 1 survives a page-2 failure
    assert stats["fetched"] == 2 and stats["pages_fetched"] == 1
    assert stats["total_available"] is None
    diag = _warning_payload(err)
    assert any("pagination stopped at page 2" in w and "HTTP_500" in w for w in diag["warnings"])


def test_pagination_api_later_page_403_does_not_fall_back_to_html(monkeypatch, capsys):
    calls: list[str] = []

    def fake(url, **kwargs):
        calls.append(url)
        if _query_params(url).get("offset", ["0"])[0] != "0":
            raise wat.ToolError("HTTP_403", "denied", wat.EXIT_ERROR, status=403)
        return _fetch_resp(json.dumps({"data": [_api_item(1), _api_item(2)]}), url)

    monkeypatch.setattr(wat, "fetch_url", fake)
    rc, out, err = _run_cli(
        monkeypatch, capsys, ["search-olx", "q", "--pages", "2", "--limit", "2", "--format", "json"]
    )
    assert rc == 0
    assert [r["id"] for r in json.loads(out)] == [1, 2]
    assert not any(wat.OLX_HTML_SEARCH_BASE in u for u in calls)  # page-2 403 stops, it does not re-enter fallback
    diag = _warning_payload(err)
    assert any("pagination stopped at page 2" in w and "HTTP_403" in w for w in diag["warnings"])
    assert diag["pagination"]["pages_fetched"] == 1


def test_pagination_html_later_page_error_keeps_earlier_rows(monkeypatch, capsys):
    def fake(url, **kwargs):
        if "/api/v1/offers/" in url:
            raise wat.ToolError("HTTP_403", "denied", wat.EXIT_ERROR, status=403)
        if "page=2" in url:
            raise wat.ToolError("HTTP_404", "nope", wat.EXIT_ERROR, status=404)
        return _fetch_resp(_state_html(_paged_state([_ad(1), _ad(2)])), url)  # totalPages unknown

    monkeypatch.setattr(wat, "fetch_url", fake)
    rc, out, err = _run_cli(
        monkeypatch, capsys, ["search-olx", "q", "--pages", "2", "--limit", "4", "--stats-only", "--format", "json"]
    )
    assert rc == 0
    stats = json.loads(out)
    assert stats["count"] == 2  # page 1 survives a page-2 failure
    assert stats["fetched"] == 2 and stats["pages_fetched"] == 1
    diag = _warning_payload(err)
    assert any("pagination stopped at page 2" in w and "HTTP_404" in w for w in diag["warnings"])


def test_pagination_html_category_filter_counts_fetched_after_filtering(monkeypatch, capsys):
    ads = [_ad(1, cat=458), _ad(2, cat=458), _ad(3, cat=78)]
    _mock_html_pages(monkeypatch, {1: _state_html(_paged_state(ads, total_elements=3))})
    rc, out, err = _run_cli(
        monkeypatch, capsys, ["search-olx", "q", "--category-id", "458", "--stats-only", "--format", "json"]
    )
    assert rc == 0 and err == ""
    stats = json.loads(out)
    assert stats["count"] == 2 and stats["fetched"] == 2 and stats["pages_fetched"] == 1
    assert stats["total_available"] == 3  # unfiltered totalElements, not the filtered row count


def test_pagination_html_category_filter_keeps_rows_without_cat_id(monkeypatch, capsys):
    obj = {
        "@type": "ItemList",
        "itemListElement": [
            {"@type": "ListItem", "item": {"name": "A", "sku": "1", "url": "https://www.olx.ua/d/uk/obyavlenie/a-ID1.html", "offers": {"price": "1200", "priceCurrency": "UAH"}}},
            {"@type": "ListItem", "item": {"name": "B", "sku": "2", "url": "https://www.olx.ua/d/uk/obyavlenie/b-ID2.html", "offers": {"price": "1800", "priceCurrency": "UAH"}}},
        ],
    }
    html = f'<script type="application/ld+json">{json.dumps(obj)}</script>'
    _mock_html_pages(monkeypatch, {1: html})
    rc, out, _ = _run_cli(
        monkeypatch, capsys, ["search-olx", "q", "--category-id", "458", "--format", "json"]
    )
    assert rc == 0
    rows = json.loads(out)
    assert [r["id"] for r in rows] == [1, 2]  # JSON-LD rows carry no category -> kept
    assert all(r["cat_id"] is None for r in rows)


def test_pagination_tsv_stats_prints_zero_total_available(monkeypatch, capsys):
    monkeypatch.setattr(
        wat, "fetch_url", lambda url, **kw: _fetch_resp(json.dumps({"data": [], "metadata": {"total_elements": 0}}), url)
    )
    rc, out, err = _run_cli(monkeypatch, capsys, ["search-olx", "q", "--stats-only", "--format", "tsv"])
    assert rc == 0 and err == ""
    assert out.startswith("count=0 priced=0")
    assert " total_available=0 fetched=0 pages_fetched=1" in out


def test_pagination_promoted_row_is_replaced_by_later_organic_copy(monkeypatch, capsys):
    page1 = _state_html(_paged_state([_ad(1, title="First"), _ad(2, title="Promoted first", promo=True)], total_pages=2))
    page2 = _state_html(
        _paged_state([_ad(2, title="Organic copy"), _ad(3, title="Third")], page_number=1, total_pages=2)
    )
    _mock_html_pages(monkeypatch, {1: page1, 2: page2})
    rc, out, _ = _run_cli(monkeypatch, capsys, ["search-olx", "q", "--pages", "2", "--limit", "5", "--format", "json"])
    assert rc == 0
    rows = json.loads(out)
    assert [r["id"] for r in rows] == [1, 2, 3]  # first-seen position kept
    assert rows[1]["t"] == "Organic copy" and rows[1]["promo"] is False


def test_pagination_offset_steps_from_requested_offset(monkeypatch, capsys):
    calls = _mock_api_pages(monkeypatch, {5: [_api_item(1), _api_item(2)], 7: [_api_item(3), _api_item(4)]})
    rc, out, _ = _run_cli(
        monkeypatch, capsys, ["search-olx", "q", "--offset", "5", "--pages", "2", "--limit", "2", "--format", "json"]
    )
    assert rc == 0
    assert [int(_query_params(u)["offset"][0]) for u in calls] == [5, 7]
    assert [r["id"] for r in json.loads(out)] == [1, 2, 3, 4]


def test_pagination_html_single_total_pages_stops_after_first_page(monkeypatch, capsys):
    html = _state_html(_paged_state([_ad(1), _ad(2)], total_elements=2, total_pages=1))
    calls = _mock_html_pages(monkeypatch, {1: html})
    rc, out, err = _run_cli(
        monkeypatch, capsys, ["search-olx", "q", "--pages", "3", "--limit", "2", "--stats-only", "--format", "json"]
    )
    assert rc == 0 and err == ""
    stats = json.loads(out)
    assert stats["count"] == 2 and stats["fetched"] == 2 and stats["pages_fetched"] == 1
    assert stats["total_available"] == 2
    assert len(_html_calls(calls)) == 1


def test_pagination_skip_promoted_drops_promoted_copy_but_keeps_organic_later(monkeypatch, capsys):
    page1 = _state_html(
        _paged_state([_ad(1, title="First"), _ad(2, title="Promoted copy", promo=True), _ad(4, title="Fourth")], total_pages=2)
    )
    page2 = _state_html(
        _paged_state([_ad(2, title="Organic copy"), _ad(3, title="Third")], page_number=1, total_pages=2)
    )
    _mock_html_pages(monkeypatch, {1: page1, 2: page2})
    rc, out, _ = _run_cli(
        monkeypatch, capsys, ["search-olx", "q", "--pages", "2", "--limit", "5", "--skip-promoted", "--format", "json"]
    )
    assert rc == 0
    rows = json.loads(out)
    assert [r["id"] for r in rows] == [1, 4, 2, 3]
    id2 = [r for r in rows if r["id"] == 2]
    assert len(id2) == 1 and id2[0]["promo"] is False and id2[0]["t"] == "Organic copy"
    assert all(r["t"] != "Promoted copy" for r in rows)


def test_pagination_api_page_scoped_total_is_ignored(monkeypatch, capsys):
    pages = {0: [_api_item(1), _api_item(2)], 2: [_api_item(3), _api_item(4)]}
    calls: list[str] = []

    def fake(url, **kwargs):
        calls.append(url)
        offset = int(_query_params(url).get("offset", ["0"])[0])
        # `total` is the size of this page only -> must not end pagination or become total_available.
        return _fetch_resp(json.dumps({"data": pages.get(offset, []), "metadata": {"total": 2}}), url)

    monkeypatch.setattr(wat, "fetch_url", fake)
    rc, out, err = _run_cli(
        monkeypatch, capsys, ["search-olx", "q", "--pages", "2", "--limit", "2", "--stats-only", "--format", "json"]
    )
    assert rc == 0 and err == ""
    assert [int(_query_params(u)["offset"][0]) for u in calls] == [0, 2]
    stats = json.loads(out)
    assert stats["total_available"] is None
    assert stats["fetched"] == 4 and stats["pages_fetched"] == 2 and stats["count"] == 4


def test_pagination_html_meta_is_refreshed_from_a_later_page(monkeypatch, capsys):
    # Page 1 carries no counters; page 2 does -> totals are filled from page 2 and kept.
    html = {
        1: _state_html(_paged_state([_ad(1), _ad(2)])),
        2: _state_html(_paged_state([_ad(3), _ad(4)], page_number=1, total_elements=9, total_pages=5)),
        3: _state_html(_paged_state([_ad(5)], page_number=2, total_elements=9, total_pages=5)),
    }
    calls = _mock_html_pages(monkeypatch, html)
    rc, out, err = _run_cli(
        monkeypatch, capsys, ["search-olx", "q", "--pages", "2", "--limit", "2", "--stats-only", "--format", "json"]
    )
    assert rc == 0 and err == ""
    stats = json.loads(out)
    assert stats["total_available"] == 9 and stats["fetched"] == 4 and stats["pages_fetched"] == 2
    assert len(_html_calls(calls)) == 2


def test_pagination_multi_query_listing_diag_aggregates(monkeypatch, capsys):
    table = {
        "alpha": {0: [_api_item(1), _api_item(2)], 2: [_api_item(3)]},
        "beta": {0: [_api_item(4), _api_item(5)], 2: [_api_item(6)]},
    }

    def fake(url, **kwargs):
        qs = _query_params(url)
        name = qs["query"][0]
        offset = int(qs.get("offset", ["0"])[0])
        payload = {"data": table.get(name, {}).get(offset, []), "metadata": {"total_elements": 3}}
        return _fetch_resp(json.dumps(payload), url)

    monkeypatch.setattr(wat, "fetch_url", fake)
    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        ["search-olx", "alpha", "beta", "--pages", "2", "--limit", "2", "--format", "json", "--concurrency", "2"],
    )
    assert rc == 0
    assert sorted(r["id"] for r in json.loads(out)) == [1, 2, 3, 4, 5, 6]
    diag = _warning_payload(err)
    assert list(diag) == ["pagination"]
    assert diag["pagination"] == {"total_available": 6, "fetched": 6, "pages_fetched": 4}
