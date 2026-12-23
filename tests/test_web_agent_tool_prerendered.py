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
