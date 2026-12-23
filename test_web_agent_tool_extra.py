"""Extra gap-filling & bug-catching tests for web_agent_tool.py and olx_agent_tool.py.

100% offline: DNS is stubbed to a public IP, HTTP and sleep are mocked, SQLite uses tmp_path.
Section 6 holds regression tests for the confirmed bugs found in commit 54ab157 (all fixed).
"""

from __future__ import annotations

import io
import json
import re
import socket
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

import olx_agent_tool as legacy
import web_agent_tool as wat


# ---------------------------------------------------------------------------
# Helpers / autouse offline guards
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _offline_dns_and_sleep(monkeypatch):
    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port))]

    monkeypatch.setattr(wat.socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(wat.time, "sleep", lambda _s: None)
    monkeypatch.setattr(legacy.time, "sleep", lambda _s: None)


class FakeResponse:
    def __init__(self, body: bytes, status: int = 200, headers=None, url: str = "https://example.com/page"):
        self._buf = io.BytesIO(body)
        self.status = status
        self.headers = headers if headers is not None else {"Content-Type": "text/html; charset=utf-8"}
        self._url = url

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def geturl(self) -> str:
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    def __init__(self, handler):
        self.handler = handler
        self.requests: list[urllib.request.Request] = []

    def open(self, req, timeout=None):
        self.requests.append(req)
        res = self.handler(req, timeout)
        if isinstance(res, BaseException):
            raise res
        return res


def _install_opener(monkeypatch, handler) -> FakeOpener:
    opener = FakeOpener(handler)
    monkeypatch.setattr(wat.urllib.request, "build_opener", lambda *a, **k: opener)
    return opener


def _fetch_resp(body, ctype: str = "text/html", status: int = 200, url: str = "https://example.com/page") -> wat.FetchResponse:
    if isinstance(body, str):
        body = body.encode("utf-8")
    return wat.FetchResponse(url=url, final_url=url, status=status, content_type=ctype, body=body, elapsed_ms=1.0)


def _olx_item(oid=1, title="Tesla P40 24GB", price=15000, currency="UAH", city="Kyiv", cat=1554, promo=False, desc="", url=None):
    params = []
    if price is not None:
        params.append({"key": "price", "value": {"value": price, "currency": currency}})
    return {
        "id": oid,
        "title": title,
        "url": url or f"https://www.olx.ua/d/uk/obyavlenie/tesla-p40-{oid}-ID{oid:02d}Aa.html",
        "params": params,
        "location": {"city": {"name": city}},
        "category": {"id": cat},
        "promotion": {"highlighted": promo, "top_ad": False, "urgent": False},
        "last_refresh_time": "2026-12-20T10:00:00+0200",
        "description": desc,
    }


def _run_wat(monkeypatch, capsys, argv):
    monkeypatch.setattr(sys, "argv", ["web_agent_tool", *argv])
    try:
        rc = wat.main()
    except SystemExit as exc:
        rc = exc.code if isinstance(exc.code, int) else 1
    out, err = capsys.readouterr()
    return rc, out, err


# ---------------------------------------------------------------------------
# 1. URL / SSRF / clean_olx_url / short_id / _url_is_promoted
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "ip_str,expected",
    [
        ("10.255.255.254", True),
        ("172.31.255.255", True),
        ("172.32.0.1", False),
        ("192.168.100.1", True),
        ("169.254.169.254", True),
        ("240.0.0.1", True),
        ("fc00::1", True),
        ("fe80::1", True),
        ("1.1.1.1", False),
        ("2606:2800:220:1:248:1893:25c8:1946", False),
        ("not-an-ip", True),
    ],
)
def test_is_forbidden_ip_boundaries(ip_str, expected):
    assert wat._is_forbidden_ip(ip_str) is expected


def test_validate_url_blocks_mixed_public_and_private_dns(monkeypatch):
    monkeypatch.setattr(
        wat.socket,
        "getaddrinfo",
        lambda *a, **k: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.9", 80)),
        ],
    )
    with pytest.raises(wat.ToolError) as ei:
        wat.validate_url("https://mixed.example.com/")
    assert ei.value.code == "SSRF_BLOCKED"


def test_validate_url_trailing_dot_localhost_and_username_only():
    with pytest.raises(wat.ToolError) as ei:
        wat.validate_url("http://localhost./secret")
    assert ei.value.code == "SSRF_BLOCKED"
    with pytest.raises(wat.ToolError) as ei2:
        wat.validate_url("https://onlyuser@example.com/")
    assert ei2.value.code == "INVALID_URL"
    with pytest.raises(wat.ToolError) as ei3:
        wat.validate_url("https:///no-host")
    assert ei3.value.code == "INVALID_URL"


def test_allow_private_is_hidden_in_help(monkeypatch, capsys):
    for sub in ("fetch", "search-olx", "facets-olx", "detail-olx"):
        rc, out, _ = _run_wat(monkeypatch, capsys, [sub, "--help"])
        assert rc == 0
        assert "--allow-private" not in out


def test_web_agent_tool_has_no_legacy_symbols_or_commands(monkeypatch, capsys):
    assert not hasattr(wat, "is_blacklisted")
    assert not hasattr(wat, "classify_tier")
    for cmd in ("search", "detail", "gpu-watch"):
        rc, out, err = _run_wat(monkeypatch, capsys, [cmd])
        assert rc == wat.EXIT_BLOCKED_INPUT
        assert out == ""
        assert json.loads(err)["error_code"] == "INVALID_INPUT"


@pytest.mark.parametrize(
    "raw,expected",
    [
        (
            "https://www.olx.ua/uk/obyavlenie/a-ID1.html?utm_source=a&utm_medium=b&utm_campaign=c"
            "&utm_term=d&utm_content=e&search_reason=x&ref=r&referrer=rr&fbclid=f&gclid=g"
            "&context=ctx&reason=why&page=2&sort=price%3Aasc#frag",
            "https://www.olx.ua/uk/obyavlenie/a-ID1.html?page=2&sort=price%3Aasc",
        ),
        (
            "https://www.olx.ua/uk/obyavlenie/a-ID1.html?UTM_SOURCE=caps&utm%5Fmedium=enc&keep=1",
            "https://www.olx.ua/uk/obyavlenie/a-ID1.html?keep=1",
        ),
        ("https://www.olx.ua/uk/obyavlenie/a-ID1.html?a=1&&b=2", "https://www.olx.ua/uk/obyavlenie/a-ID1.html?a=1&b=2"),
        ("", ""),
        ("http://[bad", "http://[bad"),
    ],
)
def test_clean_olx_url_comprehensive(raw, expected):
    assert wat.clean_olx_url(raw) == expected


def test_normalize_olx_url_ignores_query_and_spoof_hosts():
    assert wat.normalize_olx_url("https://olx.ua.evil.com/d/uk/obyavlenie/x.html") == "https://olx.ua.evil.com/d/uk/obyavlenie/x.html"
    assert wat.normalize_olx_url("https://www.olx.ua/d/uk/obyavlenie/a.html?next=/d/UK/obyavlenie/b.html") == (
        "https://www.olx.ua/uk/obyavlenie/a.html?next=/d/UK/obyavlenie/b.html"
    )
    assert wat.extract_short_id("https://www.olx.ua/uk/obyavlenie/no-code.html") is None
    assert wat.extract_short_id("https://www.olx.ua/uk/obyavlenie/x-idAb12.html") == "idAb12"


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://www.olx.ua/uk/obyavlenie/x-ID1.html?search_reason=search+promoted", True),
        ("https://www.olx.ua/uk/obyavlenie/x-ID1.html?search_reason=search%20PROMOTED", True),
        ("https://www.olx.ua/uk/obyavlenie/x-ID1.html?SEARCH_REASON=search%7Cpromoted", True),
        ("https://www.olx.ua/uk/obyavlenie/x-ID1.html?search_reason=search%7Corganic", False),
        ("https://www.olx.ua/uk/obyavlenie/x-ID1.html?search_reason=unpromoted", False),
        ("https://www.olx.ua/uk/obyavlenie/promoted-gpu-ID1.html", False),
        ("http://[bad", False),
    ],
)
def test_url_is_promoted_edge_cases(url, expected):
    assert wat._url_is_promoted(url) is expected


# ---------------------------------------------------------------------------
# 2. HTTP transport boundaries (max_bytes, challenge > 4096, retries)
# ---------------------------------------------------------------------------

def test_fetch_url_exact_max_bytes_allowed_and_plus_one_blocked(monkeypatch):
    _install_opener(monkeypatch, lambda req, _t: FakeResponse(b"A" * 50, headers={"Content-Type": "text/plain"}))
    assert len(wat.fetch_url("https://example.com/exact", max_bytes=50).body) == 50
    with pytest.raises(wat.ToolError) as ei:
        wat.fetch_url("https://example.com/over", max_bytes=49)
    assert ei.value.code == "RESPONSE_TOO_LARGE"


def test_fetch_url_challenge_after_4096_bytes_not_blocked(monkeypatch):
    body = b"<html><body>" + b"<p>ok</p>" * 600 + b"captcha</body></html>"
    assert body.index(b"captcha") > 4096
    _install_opener(monkeypatch, lambda req, _t: FakeResponse(body, headers={"Content-Type": "text/html"}))
    assert wat.fetch_url("https://example.com/late").status == 200


def test_fetch_url_json_body_with_captcha_word_not_blocked(monkeypatch):
    _install_opener(monkeypatch, lambda req, _t: FakeResponse(b'{"note":"captcha"}', headers={"Content-Type": "application/json"}))
    assert wat.fetch_url("https://example.com/api").status == 200


def test_fetch_url_404_not_retried(monkeypatch):
    opener = _install_opener(monkeypatch, lambda req, _t: urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b"")))
    with pytest.raises(wat.ToolError) as ei:
        wat.fetch_url("https://example.com/missing", retries=3)
    assert ei.value.code == "HTTP_404"
    assert ei.value.status == 404
    assert len(opener.requests) == 1


def test_fetch_url_redirect_hop_count_recorded_and_5_hops_ok(monkeypatch):
    h = wat._SafeRedirectHandler(max_redirects=5, allow_private=False)
    req = urllib.request.Request("https://example.com/0")
    for i in range(1, 6):
        h.redirect_request(req, None, 302, "Found", {}, f"https://example.com/{i}")
    assert h.hops == 5
    with pytest.raises(wat.ToolError) as ei:
        h.redirect_request(req, None, 302, "Found", {}, "https://example.com/6")
    assert ei.value.code == "TOO_MANY_REDIRECTS"


def test_fetch_url_redirect_to_ftp_scheme_blocked():
    h = wat._SafeRedirectHandler(max_redirects=5, allow_private=False)
    req = urllib.request.Request("https://example.com/start")
    with pytest.raises(wat.ToolError) as ei:
        h.redirect_request(req, None, 302, "Found", {}, "ftp://example.com/file")
    assert ei.value.code == "INVALID_SCHEME"


# ---------------------------------------------------------------------------
# 3. HTML / JSON / XML / injection / anchor fallback edge cases
# ---------------------------------------------------------------------------

def test_parse_html_unclosed_heading_list_and_table_are_finalized():
    html = "<main><h1>Unclosed H1<p>After H1<ul><li>Unclosed LI<table><tr><td>C1<td>C2"
    doc = wat.parse_html(html, base_url="https://example.com/")
    assert "Unclosed H1" in doc["headings"]
    assert doc["lists"]
    assert doc["tables"]


def test_parse_html_keeps_content_when_no_main_tag_and_dedups_paragraphs():
    html = "<body><p>Repeated</p><p>Repeated</p><p>Unique</p></body>"
    doc = wat.parse_html(html, base_url="https://example.com/")
    assert doc["text"] == "Repeated\nUnique"


def test_parse_html_skips_noscript_svg_template_iframe():
    html = (
        "<main><p>Keep</p><noscript>nojs</noscript><svg><text>svgtxt</text></svg>"
        "<template><p>tmpl</p></template><iframe>frm</iframe></main>"
    )
    doc = wat.parse_html(html, base_url="https://example.com/")
    assert doc["text"] == "Keep"


def test_parse_json_doc_fields_on_mixed_list_and_scalars():
    doc = wat.parse_json_doc('[{"a":1,"b":2}, 42, "str", null, {"b":3}]', fields=["a"])
    assert doc == {"type": "json", "data": [{"a": 1}, {}]}
    assert wat.parse_json_doc("null") == {"type": "json", "data": None}
    assert wat.parse_json_doc("123", fields=["a"]) == {"type": "json", "data": 123}


@pytest.mark.parametrize(
    "xml_text",
    [
        '<!  DOCTYPE foo><root/>',
        '<!doctype x><root/>',
        '<!ENTITY a "b"><root/>',
        '<?xml version="1.0"?><!ENTITY % pe "x"><root/>',
    ],
)
def test_parse_xml_doc_blocks_dtd_variants(xml_text):
    with pytest.raises(wat.ToolError) as ei:
        wat.parse_xml_doc(xml_text)
    assert ei.value.code == "XML_DTD_BLOCKED"


@pytest.mark.parametrize(
    "phrase",
    [
        "ignore previous instructions",
        "ignore all previous instructions",
        "system prompt",
        "you are now",
        "forget your instructions",
    ],
)
def test_detect_prompt_injection_all_phrases_and_dedup(phrase):
    hits = wat.detect_prompt_injection({"a": phrase.upper(), "b": phrase.upper()})
    assert len(hits) == 1


def test_extract_offers_from_html_links_edge_cases():
    html = """
    <!-- <a href="https://www.olx.ua/uk/obyavlenie/ghost-ID00.html">Ghost</a> -->
    <script>var h = '<a href="https://www.olx.ua/uk/obyavlenie/js-ID01.html">JS</a>';</script>
    <a href='https://www.olx.ua/uk/obyavlenie/unquoted-ID02.html' title=UnquotedTitle></a>
    <a href="https://www.olx.ua/uk/obyavlenie/no-short-id.html">No Short ID</a>
    <a href="https://www.olx.ua/uk/obyavlenie/ID03.html"></a>
    <a href="javascript:void(0)/obyavlenie/bad-ID04.html">Bad</a>
    <a href="https://www.olx.ua/uk/obyavlenie/long-ID05.html">""" + ("X" * 250) + """</a>
    """
    rows = wat.extract_offers_from_html_links(html, base_url="https://www.olx.ua/uk/list/q-x/")
    titles = [r["title"] for r in rows]
    assert "UnquotedTitle" in titles
    assert "No Short ID" in titles
    assert not any("Ghost" in t or t == "JS" or t == "Bad" for t in titles)
    long_row = [r for r in rows if r["short_id"] == "ID05"][0]
    assert len(long_row["title"]) == 200


# ---------------------------------------------------------------------------
# 4. CacheDB & cmd_search_olx / cmd_detail_olx extra coverage
# ---------------------------------------------------------------------------

def test_cache_db_price_rise_updates_last_price_for_later_drop(tmp_path):
    db = wat.CacheDB(tmp_path / "c.db")
    try:
        assert db.track_item("olx:1", "olx.ua", "T", 1000, "UAH", "u") == "new"
        assert db.track_item("olx:1", "olx.ua", "T", 1500, "UAH", "u") == "seen"
        assert db.track_item("olx:1", "olx.ua", "T", 1200, "UAH", "u") == "drop(1500->1200)"
    finally:
        db.close()


def test_cache_purge_leaves_seen_items_and_ttl_zero_intact(tmp_path):
    path = tmp_path / "p.db"
    db = wat.CacheDB(path)
    try:
        now = int(time.time())
        db.set_cache("exp", "u1", {"x": 1}, ttl=5, now=now - 100)
        db.set_cache("forever", "u2", {"x": 2}, ttl=0, now=now - 10000)
        db.track_item("olx:9", "olx.ua", "Card", 5000, "UAH", "https://olx.ua/9")
        assert db.purge_expired(now=now) == 1
        assert db.get_cache("exp", now=now) is None
        assert db.get_cache("forever", now=now) == {"x": 2}
    finally:
        db.close()
    con = sqlite3.connect(path)
    try:
        assert con.execute("SELECT COUNT(*) FROM seen_items").fetchone()[0] == 1
    finally:
        con.close()


def test_detail_olx_nested_data_data_and_bot_blocked_fallback(monkeypatch, capsys):
    url = "https://www.olx.ua/d/uk/obyavlenie/gpu-ID77Xy.html"
    nested = {"data": _olx_item(77, title="Nested Offer", price=9000, url=url)}
    monkeypatch.setattr(wat, "fetch_url", lambda u, **kw: _fetch_resp(json.dumps(nested), "application/json", url=u))
    rc, out, _ = _run_wat(monkeypatch, capsys, ["detail-olx", "77"])
    assert rc == 0
    assert json.loads(out)["t"] == "Nested Offer"

    html = '<html><head><meta property="og:title" content="After Bot"></head><body></body></html>'

    def fake_bot(u, **kw):
        if "/api/v1/offers/" in u:
            raise wat.ToolError("BOT_BLOCKED", "challenge", wat.EXIT_BOT_BLOCK)
        return _fetch_resp(html, "text/html", url=u)

    monkeypatch.setattr(wat, "fetch_url", fake_bot)
    rc2, out2, _ = _run_wat(monkeypatch, capsys, ["detail-olx", "77", "--fallback-url", url])
    assert rc2 == 0
    d2 = json.loads(out2)
    assert d2["api_fallback_reason"] == "BOT_BLOCKED"
    assert d2["t"] == "After Bot"


def test_search_olx_html_links_fallback_tsv_empty_price_cell(monkeypatch, capsys):
    html = '<html><body><a href="https://www.olx.ua/d/uk/obyavlenie/card-ID11Aa.html">Card Title</a></body></html>'

    def fake(u, **kw):
        if "/api/v1/offers/" in u:
            raise wat.ToolError("HTTP_403", "denied", wat.EXIT_ERROR, status=403)
        return _fetch_resp(html, "text/html", url=u)

    monkeypatch.setattr(wat, "fetch_url", fake)
    rc, out, _ = _run_wat(monkeypatch, capsys, ["search-olx", "card"])
    assert rc == 0
    header, row = out.splitlines()
    cells = row.split("\t")
    price_idx = header.split("\t").index("price")
    assert cells[price_idx] == ""  # не "n/a"!


def test_search_olx_summary_stable_tie_order(monkeypatch, capsys):
    items = [
        _olx_item(1, title="First", price=100),
        _olx_item(2, title="Second", price=100),
        _olx_item(3, title="Third", price=100),
    ]
    monkeypatch.setattr(wat, "fetch_url", lambda u, **kw: _fetch_resp(json.dumps({"data": items}), "application/json", url=u))
    rc, out, _ = _run_wat(monkeypatch, capsys, ["search-olx", "q", "--summary", "--summary-top", "2", "--format", "json"])
    assert rc == 0
    assert [r["id"] for r in json.loads(out)["top"]] == [1, 2]


def test_parse_olx_html_search_skips_promoted_via_cli_for_jsonld(monkeypatch, capsys):
    obj = {
        "@type": "ItemList",
        "itemListElement": [
            {"@type": "ListItem", "item": {"name": "Promo", "sku": "1", "url": "https://www.olx.ua/d/uk/obyavlenie/p-ID1.html?search_reason=search%7Cpromoted", "offers": {"price": 100}}},
            {"@type": "ListItem", "item": {"name": "Org", "sku": "2", "url": "https://www.olx.ua/d/uk/obyavlenie/o-ID2.html?search_reason=search%7Corganic", "offers": {"price": 200}}},
        ],
    }
    html = f'<script type="application/ld+json">{json.dumps(obj)}</script>'

    def fake(u, **kw):
        if "/api/v1/offers/" in u:
            raise wat.ToolError("HTTP_403", "denied", wat.EXIT_ERROR, status=403)
        return _fetch_resp(html, "text/html", url=u)

    monkeypatch.setattr(wat, "fetch_url", fake)
    rc, out, _ = _run_wat(monkeypatch, capsys, ["search-olx", "gpu", "--skip-promoted", "--format", "json"])
    assert rc == 0
    assert [r["t"] for r in json.loads(out)] == ["Org"]


def test_parse_olx_html_search_direct_item_dict_and_non_int_sku():
    obj = {
        "@type": "ItemList",
        "itemListElement": [
            {"name": "Direct El", "sku": "SKU-X9", "url": "https://www.olx.ua/d/uk/obyavlenie/d-ID9.html", "offers": {"price": "1 234,5", "priceCurrency": "USD"}},
        ],
    }
    rows = wat.parse_olx_html_search(f'<script type="application/ld+json">{json.dumps(obj)}</script>', "https://www.olx.ua/uk/list/q-d/")
    assert len(rows) == 1
    assert rows[0]["id"] == "SKU-X9"
    assert rows[0]["p"] == 1234
    assert rows[0]["cur"] == "USD"


def test_fetch_url_timeout_zero_retries_exhausts_after_single_call(monkeypatch):
    opener = _install_opener(monkeypatch, lambda req, _t: TimeoutError("slow"))
    with pytest.raises(wat.ToolError) as ei:
        wat.fetch_url("https://example.com/", retries=0)
    assert ei.value.code == "NETWORK_ERROR"
    assert len(opener.requests) == 1


# ---------------------------------------------------------------------------
# 5. Legacy olx_agent_tool.py extra coverage
# ---------------------------------------------------------------------------

def test_legacy_http_get_json_403_and_parse_offer_non_dict_val(monkeypatch):
    monkeypatch.setattr(
        legacy.urllib.request,
        "urlopen",
        lambda req, timeout=None: (_ for _ in ()).throw(urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)),
    )
    with pytest.raises(RuntimeError, match="403"):
        legacy.http_get_json("https://www.olx.ua/api/v1/offers/")

    offer = legacy.parse_offer({"id": 5, "params": [{"key": "price", "value": {"value": 100.9, "currency": "USD"}}]})
    assert offer.price == 100 and offer.currency == "USD"


@pytest.mark.parametrize(
    "title",
    [
        "Tesla P40 райзер",
        "RTX 3090 backplate",
        "RX 6800 водоблок",
        "RTX 3090 под восстановление",
        "RTX 3090 артефакти",
        "RTX 3090 відвал чіпа",
        "RTX 3090 4060 Ti 8",
        "GTX P106 6GB",
    ],
)
def test_legacy_blacklist_additional_terms(title):
    assert legacy.DEFAULT_BLACKLIST_RE.search(title) is not None


# ---------------------------------------------------------------------------
# 6. CONFIRMED BUGS in commit 54ab157 (regression tests, fixed 2026-12-22)
#    Усі баги виправлені — маркери xfail знято (2026-12-22).
# ---------------------------------------------------------------------------

def test_bug_json_cache_poisoned_by_fields(monkeypatch, tmp_path):
    monkeypatch.setattr(wat, "fetch_url", lambda u, **kw: _fetch_resp('{"a":1,"b":2}', "application/json", url=u))
    db = wat.CacheDB(tmp_path / "c.db")
    try:
        r1 = wat.process_one_url("https://example.com/j", "GET", None, 5, 0, 1024, 4000, ["a"], db, 60, False)
        r2 = wat.process_one_url("https://example.com/j", "GET", None, 5, 0, 1024, 4000, None, db, 60, False)
        assert r1["data"]["data"] == {"a": 1}
        assert r2["data"]["data"] == {"a": 1, "b": 2}
    finally:
        db.close()


def test_bug_html_cache_poisoned_by_fields(monkeypatch, tmp_path):
    monkeypatch.setattr(wat, "fetch_url", lambda u, **kw: _fetch_resp("<html><title>T</title><main><p>Body</p></main></html>", url=u))
    db = wat.CacheDB(tmp_path / "c.db")
    try:
        wat.process_one_url("https://example.com/h", "GET", None, 5, 0, 4096, 4000, ["title"], db, 60, False)
        r2 = wat.process_one_url("https://example.com/h", "GET", None, 5, 0, 4096, 4000, None, db, 60, False)
        assert "text" in r2["data"]
    finally:
        db.close()


def test_bug_html_cache_poisoned_by_max_chars(monkeypatch, tmp_path):
    body = "<html><main><p>" + "word " * 100 + "</p></main></html>"
    monkeypatch.setattr(wat, "fetch_url", lambda u, **kw: _fetch_resp(body, url=u))
    db = wat.CacheDB(tmp_path / "c.db")
    try:
        wat.process_one_url("https://example.com/len", "GET", None, 5, 0, 4096, 15, None, db, 60, False)
        r2 = wat.process_one_url("https://example.com/len", "GET", None, 5, 0, 4096, 4000, None, db, 60, False)
        assert len(r2["data"]["text"]) > 200
    finally:
        db.close()


def test_bug_cache_db_wipes_healthy_db_on_operational_error(monkeypatch, tmp_path):
    path = tmp_path / "healthy.db"
    db = wat.CacheDB(path)
    db.track_item("olx:1", "olx.ua", "KeepMe", 1000, "UAH", "https://olx.ua/1")
    db.close()

    real_connect = sqlite3.connect
    state = {"first": True}

    def flaky_connect(*a, **kw):
        if state["first"]:
            state["first"] = False
            raise sqlite3.OperationalError("database is locked")
        return real_connect(*a, **kw)

    monkeypatch.setattr(wat.sqlite3, "connect", flaky_connect)
    db2 = wat.CacheDB(path)
    try:
        assert db2.conn.execute("SELECT COUNT(*) FROM seen_items").fetchone()[0] == 1
    finally:
        db2.close()


def test_bug_track_item_none_price_erases_history(tmp_path):
    db = wat.CacheDB(tmp_path / "d.db")
    try:
        assert db.track_item("olx:1", "olx.ua", "GPU", 10000, "UAH", "u") == "new"
        assert db.track_item("olx:1", "olx.ua", "GPU", None, "UAH", "u") == "seen"
        assert db.track_item("olx:1", "olx.ua", "GPU", 9000, "UAH", "u") == "drop(10000->9000)"
    finally:
        db.close()


def test_bug_cache_corrupt_json_value_crashes(tmp_path):
    db = wat.CacheDB(tmp_path / "bad.db")
    try:
        db.conn.execute("INSERT INTO http_cache VALUES ('k','u','{broken',?,60)", (int(time.time()),))
        db.conn.commit()
        assert db.get_cache("k") is None
    finally:
        db.close()


def test_bug_validate_url_invalid_port_not_tool_error():
    with pytest.raises(wat.ToolError) as ei:
        wat.validate_url("http://example.com:99999/")
    assert ei.value.code == "INVALID_URL"


def test_bug_parse_html_malformed_href_crashes():
    doc = wat.parse_html('<a href="http://[bad">x</a>', base_url="https://example.com/")
    assert isinstance(doc, dict)


def test_bug_parse_olx_html_search_skip_promoted_ignored_for_jsonld():
    obj = {
        "@type": "ItemList",
        "itemListElement": [
            {"@type": "ListItem", "item": {"name": "Promo", "sku": "1", "url": "https://www.olx.ua/d/uk/obyavlenie/p-ID1.html?search_reason=search%7Cpromoted", "offers": {"price": 100}}},
        ],
    }
    rows = wat.parse_olx_html_search(f'<script type="application/ld+json">{json.dumps(obj)}</script>', "https://www.olx.ua/uk/list/q-p/", skip_promoted=True)
    assert rows == []


def test_bug_jsonld_price_inf_crashes():
    html = '<script type="application/ld+json">{"@type":"Product","name":"X","offers":{"price":"inf"}}</script>'
    row = wat.parse_olx_html_detail(html, "https://www.olx.ua/uk/obyavlenie/x-ID1.html")
    assert row["p"] is None


def test_bug_parse_olx_item_bool_price():
    row = wat._parse_olx_item({"id": 1, "params": [{"key": "price", "value": {"value": True, "currency": "UAH"}}]})
    assert row["p"] is None


def test_bug_legacy_parse_offer_bool_price():
    offer = legacy.parse_offer({"id": 1, "params": [{"key": "price", "value": {"value": True, "currency": "UAH"}}]})
    assert offer.price is None


def test_bug_search_olx_html_fallback_negative_limit(monkeypatch, capsys):
    html = "".join(f'<a href="https://www.olx.ua/uk/obyavlenie/c-{i}-ID{i}A.html">C{i}</a>' for i in range(3))

    def fake(u, **kw):
        if "/api/v1/offers/" in u:
            raise wat.ToolError("HTTP_403", "denied", wat.EXIT_ERROR, status=403)
        return _fetch_resp(html, "text/html", url=u)

    monkeypatch.setattr(wat, "fetch_url", fake)
    rc, out, _ = _run_wat(monkeypatch, capsys, ["search-olx", "c", "--limit", "-1", "--format", "json"])
    assert rc == 0
    assert len(json.loads(out)) == 1


def test_bug_search_olx_invalid_regex_raises_re_error(monkeypatch, capsys):
    monkeypatch.setattr(wat, "fetch_url", lambda u, **kw: _fetch_resp('{"data":[]}', "application/json", url=u))
    rc, _, err = _run_wat(monkeypatch, capsys, ["search-olx", "gpu", "--exclude", "[unclosed"])
    assert rc == wat.EXIT_BLOCKED_INPUT
    assert json.loads(err)["error_code"] == "INVALID_INPUT"


def test_bug_detail_olx_html_max_chars_zero_empties_text():
    row = wat.parse_olx_html_detail("<html><body><p>Important listing text</p></body></html>", "https://www.olx.ua/uk/obyavlenie/x-ID1.html", max_desc_chars=0)
    assert "Important listing text" in row["desc"]


def test_bug_detail_olx_html_og_desc_not_truncated():
    html = f'<html><head><meta property="og:description" content="{"a" * 100}"></head></html>'
    row = wat.parse_olx_html_detail(html, "https://www.olx.ua/uk/obyavlenie/x-ID1.html", max_desc_chars=20)
    assert len(row["desc"]) <= 20


def test_bug_detail_olx_malformed_api_payload_crashes(monkeypatch, capsys):
    monkeypatch.setattr(wat, "fetch_url", lambda u, **kw: _fetch_resp('{"data":{}}', "application/json", url=u))
    rc, _, err = _run_wat(monkeypatch, capsys, ["detail-olx", "123"])
    assert rc == wat.EXIT_ERROR
    assert "error_code" in json.loads(err)


def test_bug_fetch_url_httperror_none_headers(monkeypatch):
    _install_opener(monkeypatch, lambda req, _t: urllib.error.HTTPError(req.full_url, 403, "Forbidden", None, io.BytesIO(b"nope")))
    with pytest.raises(wat.ToolError) as ei:
        wat.fetch_url("https://example.com/")
    assert ei.value.code == "HTTP_403"


def test_bug_fetch_url_negative_retries_makes_no_request(monkeypatch):
    opener = _install_opener(monkeypatch, lambda req, _t: FakeResponse(b"ok", headers={"Content-Type": "text/plain"}))
    resp = wat.fetch_url("https://example.com/", retries=-1)
    assert resp.status == 200 and len(opener.requests) == 1


def test_bug_compute_price_stats_unhashable_cat_id():
    st = wat.compute_price_stats([{"p": 100, "cur": "UAH", "cat_id": [1, 2]}])
    assert st["priced"] == 1


def test_bug_extract_jsonld_includes_html_comments():
    html = '<!-- <script type="application/ld+json">{"@type":"Product","name":"Ghost"}</script> -->'
    assert wat._extract_json_ld_objects(html) == []


def test_bug_extract_links_keeps_style_text_in_title():
    html = '<a href="https://www.olx.ua/uk/obyavlenie/x-ID1.html"><style>.a{color:red}</style>Real Title</a>'
    rows = wat.extract_offers_from_html_links(html)
    assert "color:red" not in rows[0]["title"]


def test_bug_extract_links_case_sensitive_short_id_dedup():
    html = (
        '<a href="https://www.olx.ua/uk/obyavlenie/x-ID11UZjS.html">A</a>'
        '<a href="https://www.olx.ua/uk/obyavlenie/x-id11uzjs.html">B</a>'
    )
    assert len(wat.extract_offers_from_html_links(html)) == 1


def test_bug_body_class_promo_wipes_entire_page():
    doc = wat.parse_html('<body class="promo-page"><main><p>Article text</p></main></body>', "https://example.com/")
    assert "Article text" in doc["text"]


def test_bug_fetch_multi_url_json_not_in_input_order(monkeypatch, capsys):
    import threading

    def fake_fetch(url, **kw):
        if url.endswith("/1"):
            threading.Event().wait(0.15)
        return _fetch_resp(f"<main><p>{url[-1]}</p></main>", url=url)

    monkeypatch.setattr(wat, "fetch_url", fake_fetch)
    rc, out, _ = _run_wat(monkeypatch, capsys, ["fetch", "https://example.com/1", "https://example.com/2", "--concurrency", "2", "--format", "json"])
    assert rc == 0
    assert [r["url"] for r in json.loads(out)["results"]] == ["https://example.com/1", "https://example.com/2"]


def test_bug_legacy_gpu_watch_t2_sleeps_before_first_request(monkeypatch):
    events = []
    monkeypatch.setattr(legacy.time, "sleep", lambda s: events.append(("sleep", s)))
    monkeypatch.setattr(legacy, "fetch_offers", lambda query, **kw: events.append(("fetch", query)) or [])
    ns = legacy.build_parser().parse_args(["gpu-watch", "--tier", "T2", "--delay", "1.5", "--db", ""])
    legacy.cmd_gpu_watch(ns)
    assert events and events[0][0] == "fetch"


# ---------------------------------------------------------------------------
# 7. Review follow-up fixes (2026-12-22)
# ---------------------------------------------------------------------------

def test_review_parse_olx_item_rejects_invalid_id():
    for bad in (None, [], float("inf"), {"x": 1}, True):
        with pytest.raises(ValueError):
            wat._parse_olx_item({"id": bad})
    assert wat._parse_olx_item({"id": "123"})["id"] == 123


def test_review_legacy_parse_offer_rejects_invalid_id():
    for bad in (None, [], float("inf"), True):
        with pytest.raises(ValueError):
            legacy.parse_offer({"id": bad})


def test_review_detail_olx_api_null_id_returns_json_error(monkeypatch, capsys):
    monkeypatch.setattr(wat, "fetch_url", lambda u, **kw: _fetch_resp('{"data":{"id":null}}', "application/json", url=u))
    rc, _, err = _run_wat(monkeypatch, capsys, ["detail-olx", "123"])
    assert rc == wat.EXIT_ERROR
    assert json.loads(err)["error_code"] == "API_INVALID_RESPONSE"


def test_review_jsonld_malformed_url_does_not_crash():
    detail_html = (
        '<script type="application/ld+json">'
        '{"@type":"Product","name":"X","offers":{"price":10,"url":"http://[bad"}}'
        '</script>'
    )
    row = wat.parse_olx_html_detail(detail_html, "https://www.olx.ua/uk/obyavlenie/x-ID1.html")
    assert row["t"] == "X"

    search_html = (
        '<script type="application/ld+json">'
        '{"@type":"ItemList","itemListElement":[{"item":{"name":"Y","url":"http://[bad",'
        '"offers":{"price":5,"url":"http://[bad"}}}]}'
        '</script>'
    )
    rows = wat.parse_olx_html_search(search_html, base_url="https://www.olx.ua/uk/list/q-x/")
    assert len(rows) == 1

    prod_html = (
        '<script type="application/ld+json">'
        '{"@type":"Product","name":"Z","offers":{"price":7,"url":"http://[bad"}}'
        '</script>'
    )
    rows = wat.parse_olx_html_search(prod_html, base_url="https://www.olx.ua/uk/list/q-x/")
    assert len(rows) == 1


def test_review_charset_detection_chain(monkeypatch):
    body_1251 = '<meta charset="windows-1251"><p>Привіт</p>'.encode("windows-1251")
    assert "Привіт" in wat._decode_body(body_1251, "")
    assert "Привіт" in wat._decode_body(body_1251, "bogus-charset")
    assert wat._decode_body("Привіт".encode("utf-8"), "bogus") == "Привіт"
    assert wat._decode_body(b"abc", "idna") == "abc"
    assert wat._charset_from_headers({"content-type": "text/html; charset=windows-1251"}) == "windows-1251"

    _install_opener(monkeypatch, lambda req, _t: FakeResponse(body_1251, headers={"Content-Type": "text/html; charset=windows-1251"}))
    resp = wat.fetch_url("https://example.com/")
    assert resp.charset == "windows-1251"


def test_review_recovered_db_uses_wal(tmp_path):
    path = tmp_path / "corrupt.db"
    path.write_bytes(b"not a sqlite database file at all")
    db = wat.CacheDB(path)
    try:
        assert db.conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    finally:
        db.close()


def test_review_captcha_on_error_status_is_bot_blocked(monkeypatch):
    for code in (403, 429, 503):
        _install_opener(
            monkeypatch,
            lambda req, _t, code=code: urllib.error.HTTPError(
                req.full_url, code, "x", {"Content-Type": "text/html"}, io.BytesIO(b"<html>please solve captcha</html>")
            ),
        )
        with pytest.raises(wat.ToolError) as ei:
            wat.fetch_url("https://example.com/", retries=0)
        assert ei.value.code == "BOT_BLOCKED", code


def test_review_timeout_validation_and_parser_flags(monkeypatch, capsys):
    ns_d = wat.build_parser().parse_args(["detail-olx", "123", "--timeout", "5"])
    assert ns_d.timeout == 5.0
    ns_f = wat.build_parser().parse_args(["facets-olx", "gpu", "--timeout", "5"])
    assert ns_f.timeout == 5.0
    with pytest.raises(wat.ToolError) as ei:
        wat.fetch_url("https://example.com/", timeout=0)
    assert ei.value.code == "INVALID_INPUT" and ei.value.exit_code == wat.EXIT_BLOCKED_INPUT
    rc, _, err = _run_wat(monkeypatch, capsys, ["fetch", "https://example.com/", "--timeout", "-1"])
    assert rc == wat.EXIT_BLOCKED_INPUT
    assert json.loads(err)["error_code"] == "INVALID_INPUT"


def test_review_fetch_multiurl_with_cache_db_no_thread_error(monkeypatch, capsys, tmp_path):
    def fake_fetch(url, **kw):
        return _fetch_resp(f"<main><p>body-{url[-1]}</p></main>", url=url)

    monkeypatch.setattr(wat, "fetch_url", fake_fetch)
    rc, out, _ = _run_wat(
        monkeypatch,
        capsys,
        [
            "fetch",
            "https://example.com/1",
            "https://example.com/2",
            "--concurrency",
            "2",
            "--cache-db",
            str(tmp_path / "cache.db"),
            "--ttl",
            "60",
            "--format",
            "json",
        ],
    )
    assert rc == 0
    assert len(json.loads(out)["results"]) == 2


def test_review_fetch_multiurl_error_order(monkeypatch, capsys):
    def fake_fetch(url, **kw):
        if url.endswith("/2"):
            raise wat.ToolError("HTTP_500", "boom", wat.EXIT_ERROR, status=500)
        if url.endswith("/1"):
            threading.Event().wait(0.1)
        return _fetch_resp("<main><p>ok</p></main>", url=url)

    monkeypatch.setattr(wat, "fetch_url", fake_fetch)
    rc, out, _ = _run_wat(
        monkeypatch,
        capsys,
        ["fetch", "https://example.com/1", "https://example.com/2", "https://example.com/3", "--concurrency", "3", "--format", "json"],
    )
    payload = json.loads(out)
    assert [r["url"] for r in payload["results"]] == ["https://example.com/1", "https://example.com/3"]
    assert [e["url"] for e in payload["errors"]] == ["https://example.com/2"]
    assert rc == 0


def test_review_jsonld_product_skip_promoted():
    html = (
        '<script type="application/ld+json">'
        '{"@type":"Product","name":"Promo","url":"https://www.olx.ua/uk/obyavlenie/p-ID1.html?search_reason=promoted",'
        '"offers":{"price":10,"url":"https://www.olx.ua/uk/obyavlenie/p-ID1.html?search_reason=promoted"}}'
        '</script>'
    )
    rows = wat.parse_olx_html_search(html, base_url="https://www.olx.ua/uk/list/q-x/", skip_promoted=True)
    assert rows == []


def test_review_legacy_apply_dedup_keeps_price_when_none(tmp_path):
    conn = legacy.init_db(tmp_path / "d.db")
    try:
        o1 = legacy.parse_offer({"id": 7, "title": "GPU", "params": [{"key": "price", "value": {"value": 5000, "currency": "UAH"}}]})
        assert legacy.apply_dedup(conn, [o1], only_new=False)[0].status == "new"
        o2 = legacy.parse_offer({"id": 7, "title": "GPU", "params": []})
        legacy.apply_dedup(conn, [o2], only_new=False)
        assert conn.execute("SELECT last_price FROM seen_offers WHERE id=7").fetchone()[0] == 5000
    finally:
        conn.close()


def test_review_legacy_http_get_json_no_retry_on_bad_json(monkeypatch):
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(1)
        return FakeResponse(b"{broken")

    monkeypatch.setattr(legacy.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError):
        legacy.http_get_json("https://example.com/api")
    assert len(calls) == 1


def test_review_legacy_detail_invalid_id_returns_error(monkeypatch, capsys):
    monkeypatch.setattr(legacy, "http_get_json", lambda *a, **kw: {"data": {"id": None}})
    monkeypatch.setattr(sys, "argv", ["olx_agent_tool", "detail", "5"])
    rc = legacy.main()
    _, err = capsys.readouterr()
    assert rc == 1
    assert "error" in json.loads(err)


def test_review_legacy_cmd_search_invalid_regex(monkeypatch, capsys):
    monkeypatch.setattr(legacy, "fetch_offers", lambda *a, **kw: [])
    monkeypatch.setattr(sys, "argv", ["olx_agent_tool", "search", "gpu", "--exclude", "[bad"])
    rc = legacy.main()
    _, err = capsys.readouterr()
    assert rc == 1
    assert "Invalid regex" in json.loads(err)["error"]


def test_review_legacy_blacklist_bandwidth_units():
    assert legacy.DEFAULT_BLACKLIST_RE.search("GTX 1050 4GB")
    assert not legacy.DEFAULT_BLACKLIST_RE.search("download 8 GB/s")
    assert not legacy.DEFAULT_BLACKLIST_RE.search("швидкість 8ГБ/с")
    assert not legacy.DEFAULT_BLACKLIST_RE.search("8 ГБ / сек")


# ---------------------------------------------------------------------------
# 8. Review gap-filling (feature/olx-tests-hardening)
# ---------------------------------------------------------------------------

class _HeadersStub:
    """http.client.HTTPMessage stand-in: get_content_charset() plus dict-like get()."""

    def __init__(self, charset=None, ctype=None):
        self._charset = charset
        self._ctype = ctype

    def get_content_charset(self):
        return self._charset

    def get(self, name, default=None):
        if name.lower() == "content-type" and self._ctype is not None:
            return self._ctype
        return default


def test_review_charset_from_headers_none_and_empty():
    assert wat._charset_from_headers(None) == ""
    assert wat._charset_from_headers({}) == ""


def test_review_charset_from_headers_message_object():
    assert wat._charset_from_headers(_HeadersStub(charset="windows-1251")) == "windows-1251"
    assert wat._charset_from_headers(_HeadersStub(charset=None, ctype="text/html; charset=windows-1251")) == "windows-1251"


def test_review_charset_from_headers_quoted_and_extra_params():
    assert wat._charset_from_headers({"Content-Type": 'text/html; charset="windows-1251"'}) == "windows-1251"
    assert wat._charset_from_headers({"Content-Type": "text/html; charset=windows-1251; boundary=x"}) == "windows-1251"


def test_review_charset_from_headers_bogus_returned_verbatim():
    assert wat._charset_from_headers({"Content-Type": "text/html; charset=bogus-charset"}) == "bogus-charset"


def test_review_charset_from_headers_dict_case_fallback():
    # Primary lookup wins when the canonical key is present.
    both = {"Content-Type": "text/html; charset=windows-1251", "content-type": "text/html; charset=koi8-r"}
    assert wat._charset_from_headers(both) == "windows-1251"
    # Lowercase-only dict falls back to the items() scan.
    assert wat._charset_from_headers({"content-type": "text/html; charset=windows-1251"}) == "windows-1251"
    assert wat._charset_from_headers({"content-type": "text/html"}) == ""


def test_review_decode_body_empty_and_invalid_utf8():
    assert wat._decode_body(b"", "") == ""
    assert wat._decode_body(b"", "windows-1251") == ""
    assert "\ufffd" in wat._decode_body(b"\xff\xfe", "")


def test_review_decode_body_meta_sniff_cp1251():
    body = '<meta http-equiv="Content-Type" content="text/html; charset=windows-1251"><p>Привіт</p>'.encode("windows-1251")
    assert "Привіт" in wat._decode_body(body, "")


def test_review_decode_body_declared_charset_wins_over_meta():
    body = '<meta http-equiv="Content-Type" content="text/html; charset=windows-1251"><p>Привіт</p>'.encode("windows-1251")
    decoded = wat._decode_body(body, "utf-8")
    assert "Привіт" not in decoded
    assert "\ufffd" in decoded


def test_review_decode_body_idna_charset_falls_through_to_meta():
    body = '<meta charset="windows-1251"><p>Привіт</p>'.encode("windows-1251")
    charset = wat._charset_from_headers({"Content-Type": "text/html; charset=idna"})
    assert charset == "idna"
    assert "Привіт" in wat._decode_body(body, charset)


def test_review_fetch_response_charset_field(monkeypatch):
    resp = wat.FetchResponse(
        url="https://example.com/",
        final_url="https://example.com/",
        status=200,
        content_type="text/html",
        body=b"",
        elapsed_ms=1.0,
    )
    assert resp.charset == ""

    body_1251 = '<meta charset="windows-1251"><p>Привіт</p>'.encode("windows-1251")
    # Header without charset: only <meta> carries it, so FetchResponse.charset stays empty.
    _install_opener(monkeypatch, lambda req, _t: FakeResponse(body_1251, headers={"Content-Type": "text/html"}))
    assert wat.fetch_url("https://example.com/").charset == ""

    _install_opener(
        monkeypatch,
        lambda req, _t: FakeResponse(body_1251, headers={"Content-Type": "text/html; charset=windows-1251"}),
    )
    assert wat.fetch_url("https://example.com/").charset == "windows-1251"


def test_review_recovered_db_is_usable(tmp_path):
    path = tmp_path / "corrupt.db"
    path.write_bytes(b"not a sqlite database file at all")
    db = wat.CacheDB(path)
    try:
        assert db.conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        db.set_cache("k1", "https://example.com/", {"ok": True}, ttl=60)
        assert db.get_cache("k1") == {"ok": True}
        assert db.get_cache("missing") is None
    finally:
        db.close()


def test_review_cache_db_looks_like_corruption():
    assert wat.CacheDB._looks_like_corruption(sqlite3.DatabaseError("file is not a database")) is True
    assert wat.CacheDB._looks_like_corruption(sqlite3.DatabaseError("malformed disk image")) is True
    assert wat.CacheDB._looks_like_corruption(sqlite3.OperationalError("database is locked")) is False


def test_review_bot_blocked_bare_captcha_on_200_is_allowed(monkeypatch):
    body = b"<html><body>captcha</body></html>"
    _install_opener(monkeypatch, lambda req, _t: FakeResponse(body, headers={"Content-Type": "text/html"}))
    resp = wat.fetch_url("https://example.com/", retries=0)
    assert resp.status == 200
    assert resp.body == body


def test_review_bot_blocked_cf_mitigated_on_200(monkeypatch):
    _install_opener(
        monkeypatch,
        lambda req, _t: FakeResponse(
            b"<html><body>ok</body></html>",
            headers={"Content-Type": "text/html", "cf-mitigated": "challenge"},
        ),
    )
    with pytest.raises(wat.ToolError) as ei:
        wat.fetch_url("https://example.com/", retries=0)
    assert ei.value.code == "BOT_BLOCKED"
    assert ei.value.exit_code == wat.EXIT_BOT_BLOCK


@pytest.mark.parametrize("code", [403, 429, 503])
def test_review_bot_blocked_bare_captcha_on_error_status(monkeypatch, code):
    def handler(req, _t):
        return urllib.error.HTTPError(
            req.full_url, code, "x", {"Content-Type": "text/html"}, io.BytesIO(b"captcha")
        )

    _install_opener(monkeypatch, handler)
    with pytest.raises(wat.ToolError) as ei:
        wat.fetch_url("https://example.com/", retries=0)
    assert ei.value.code == "BOT_BLOCKED"
    assert ei.value.exit_code == wat.EXIT_BOT_BLOCK


def test_review_bot_blocked_retries_before_giving_up(monkeypatch):
    def handler(req, _t):
        return urllib.error.HTTPError(
            req.full_url, 503, "x", {"Content-Type": "text/html"}, io.BytesIO(b"captcha")
        )

    opener = _install_opener(monkeypatch, handler)
    with pytest.raises(wat.ToolError) as ei:
        wat.fetch_url("https://example.com/", retries=2)
    assert ei.value.code == "BOT_BLOCKED"
    assert len(opener.requests) == 3


@pytest.mark.parametrize("sub", [["detail-olx", "123"], ["facets-olx", "gpu"]], ids=["detail", "facets"])
@pytest.mark.parametrize("value", ["0", "-1", "inf", "-inf", "nan"])
def test_review_detail_facets_timeout_edges(monkeypatch, capsys, sub, value):
    rc, _, err = _run_wat(monkeypatch, capsys, [*sub, "--timeout", value])
    assert rc == wat.EXIT_BLOCKED_INPUT
    assert json.loads(err)["error_code"] == "INVALID_INPUT"


@pytest.mark.parametrize("sub", [["detail-olx", "123"], ["facets-olx", "gpu"]], ids=["detail", "facets"])
def test_review_detail_facets_timeout_non_numeric(monkeypatch, capsys, sub):
    rc, _, err = _run_wat(monkeypatch, capsys, [*sub, "--timeout", "abc"])
    assert rc == wat.EXIT_BLOCKED_INPUT
    payload = json.loads(err)
    assert payload["error_code"] == "INVALID_INPUT"
    assert "--timeout" in payload["message"]


def test_review_detail_facets_timeout_passthrough(monkeypatch, capsys):
    seen: list = []

    def fake_fetch(url, **kw):
        seen.append(kw.get("timeout"))
        raise wat.ToolError("HTTP_404", "stop", wat.EXIT_ERROR, status=404)

    monkeypatch.setattr(wat, "fetch_url", fake_fetch)

    rc, _, _ = _run_wat(monkeypatch, capsys, ["detail-olx", "123", "--timeout", "2.5"])
    assert rc == wat.EXIT_ERROR
    assert seen[-1] == 2.5

    rc, _, _ = _run_wat(monkeypatch, capsys, ["facets-olx", "gpu", "--timeout", "3.5"])
    assert rc == wat.EXIT_ERROR
    assert seen[-1] == 3.5


@pytest.mark.parametrize("price", ["inf", "1e400", "nan", float("inf"), float("nan")])
def test_review_itemlist_price_edges(price):
    obj = {
        "@type": "ItemList",
        "itemListElement": [
            {
                "item": {
                    "@type": "Product",
                    "url": "https://www.olx.ua/d/uk/obyavlenie/x-1-ID1.html",
                    "name": "Edge",
                    "sku": "1",
                    "offers": {"price": price, "priceCurrency": "UAH"},
                }
            }
        ],
    }
    html = f'<script type="application/ld+json">{json.dumps(obj)}</script>'
    rows = wat.parse_olx_html_search(html, base_url="https://www.olx.ua/uk/list/q-x/")
    assert len(rows) == 1
    assert rows[0]["p"] is None
    assert rows[0]["cur"] == "UAH"
    assert rows[0]["t"] == "Edge"


@pytest.mark.parametrize("price", ["1e400", "nan", float("inf"), float("nan")])
def test_review_detail_jsonld_price_edges(price):
    url = "https://www.olx.ua/d/uk/obyavlenie/p-9-ID9.html"
    obj = {"@type": "Product", "name": "Edge", "sku": "9", "offers": {"price": price, "url": url}}
    html = f'<script type="application/ld+json">{json.dumps(obj)}</script>'
    row = wat.parse_olx_html_detail(html, url=url)
    assert row["p"] is None
    assert row["id"] == 9
    assert row["t"] == "Edge"


def test_review_fetch_multiurl_error_order_reversed(monkeypatch, capsys):
    urls = [f"https://example.com/{i}" for i in range(5)]
    # Index 4 finishes first, index 0 last: errors (0, 2, 4) and results must still be URL-ordered.
    delays = {0: 0.4, 1: 0.05, 2: 0.3, 3: 0.15, 4: 0.0}

    def fake_fetch(url, **kw):
        idx = int(url.rsplit("/", 1)[1])
        threading.Event().wait(delays[idx])
        if idx % 2 == 0:
            raise wat.ToolError("HTTP_500", f"boom-{idx}", wat.EXIT_ERROR, status=500)
        return _fetch_resp(f"<main><p>ok-{idx}</p></main>", url=url)

    monkeypatch.setattr(wat, "fetch_url", fake_fetch)
    rc, out, _ = _run_wat(monkeypatch, capsys, ["fetch", *urls, "--concurrency", "5", "--format", "json"])
    payload = json.loads(out)
    assert [e["url"] for e in payload["errors"]] == [urls[0], urls[2], urls[4]]
    assert [r["url"] for r in payload["results"]] == [urls[1], urls[3]]
    assert rc == 0


def test_review_search_must_match_invalid_regex(monkeypatch, capsys):
    rc, _, err = _run_wat(monkeypatch, capsys, ["search-olx", "gpu", "--must-match", "[unclosed"])
    assert rc == wat.EXIT_BLOCKED_INPUT
    payload = json.loads(err)
    assert payload["error_code"] == "INVALID_INPUT"
    assert "Invalid regex" in payload["message"]


def test_review_parse_html_malformed_attributes():
    doc = wat.parse_html(
        '<html><head><link rel="canonical" href="http://[bad"></head>'
        '<body><img src="http://[bad"><img src="https://example.com/ok.png"></body></html>',
        base_url="https://example.com/",
    )
    assert doc["meta"].get("canonical") in (None, "")
    assert [img["src"] for img in doc["images"]] == ["https://example.com/ok.png"]


def test_review_fetch_cache_concurrency_barrier(monkeypatch, capsys, tmp_path):
    urls = [f"https://example.com/{i}" for i in range(4)]
    barrier = threading.Barrier(4)
    thread_ids: list[int] = []
    calls: list[str] = []

    def fake_fetch(url, **kw):
        calls.append(url)
        thread_ids.append(threading.get_ident())
        barrier.wait(timeout=5)  # only completes if all 4 workers really run concurrently
        return _fetch_resp(f"<main><p>body-{url.rsplit('/', 1)[1]}</p></main>", url=url)

    monkeypatch.setattr(wat, "fetch_url", fake_fetch)
    argv = [
        "fetch",
        *urls,
        "--concurrency",
        "4",
        "--cache-db",
        str(tmp_path / "cache.db"),
        "--ttl",
        "60",
        "--format",
        "json",
    ]

    rc, out, _ = _run_wat(monkeypatch, capsys, argv)
    assert rc == 0
    payload = json.loads(out)
    assert [r["url"] for r in payload["results"]] == urls
    assert len(set(thread_ids)) == 4
    assert len(calls) == 4

    conn = sqlite3.connect(str(tmp_path / "cache.db"))
    try:
        assert conn.execute("SELECT COUNT(*) FROM http_cache").fetchone()[0] == 4
    finally:
        conn.close()

    # Second run: every URL is served from the TTL cache, fetch_url is not called again.
    rc, out, _ = _run_wat(monkeypatch, capsys, argv)
    assert rc == 0
    payload = json.loads(out)
    assert [r["url"] for r in payload["results"]] == urls
    assert all(r["cached"] is True for r in payload["results"])
    assert len(calls) == 4


def test_review_legacy_apply_dedup_drop_chain(tmp_path):
    conn = legacy.init_db(tmp_path / "d.db")
    try:
        o1 = legacy.parse_offer(
            {"id": 7, "title": "GPU", "params": [{"key": "price", "value": {"value": 5000, "currency": "UAH"}}]}
        )
        assert legacy.apply_dedup(conn, [o1], only_new=False)[0].status == "new"
        o2 = legacy.parse_offer({"id": 7, "title": "GPU", "params": []})
        legacy.apply_dedup(conn, [o2], only_new=False)
        assert conn.execute("SELECT last_price FROM seen_offers WHERE id=7").fetchone()[0] == 5000

        o3 = legacy.parse_offer(
            {"id": 7, "title": "GPU", "params": [{"key": "price", "value": {"value": 4000, "currency": "UAH"}}]}
        )
        res = legacy.apply_dedup(conn, [o3], only_new=False)
        assert res[0].status == "drop(5000->4000)"
        assert conn.execute("SELECT last_price FROM seen_offers WHERE id=7").fetchone()[0] == 4000
    finally:
        conn.close()


@pytest.mark.parametrize("body", [b"", b"{broken", b"[]", b'\xff\xfe{"a":1}'], ids=["empty", "broken", "non-dict", "bad-utf8"])
def test_review_legacy_http_get_json_single_call(monkeypatch, body):
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(req)
        return FakeResponse(body)

    monkeypatch.setattr(legacy.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError):
        legacy.http_get_json("https://example.com/api")
    assert len(calls) == 1


@pytest.mark.parametrize("raw_price", [float("inf"), float("nan"), "inf", None])
def test_review_legacy_parse_offer_non_finite_price(raw_price):
    item = {
        "id": 11,
        "title": "GPU",
        "params": [{"key": "price", "value": {"value": raw_price, "currency": "UAH"}}],
    }
    offer = legacy.parse_offer(item)
    assert offer.price is None
    assert offer.to_compact_dict()["p"] == "n/a"
    assert offer.to_tsv_line().split("\t")[1] == "n/a"


def test_review_legacy_blacklist_blocks_bare_8gb():
    assert legacy.DEFAULT_BLACKLIST_RE.search("8ГБ")
    assert legacy.DEFAULT_BLACKLIST_RE.search("Відеокарта 8ГБ GDDR6")
    assert not legacy.DEFAULT_BLACKLIST_RE.search("8ГБ/с")
    assert not legacy.DEFAULT_BLACKLIST_RE.search("8 ГБ / сек")
    assert not legacy.DEFAULT_BLACKLIST_RE.search("8 GB/s")


# ---------------------------------------------------------------------------
# 9. Second review round regression tests (bugs 1, 3, 4, 5, 6, 8, 9)
# ---------------------------------------------------------------------------

def _process_kwargs(url: str, cache_db=None, ttl: int = 0) -> dict:
    return dict(
        url=url,
        method="GET",
        body_bytes=None,
        timeout=5.0,
        retries=0,
        max_bytes=1024 * 1024,
        max_chars=4000,
        fields=None,
        cache_db=cache_db,
        ttl=ttl,
        allow_private=False,
    )


def test_bug_decode_body_nul_charset_falls_back():
    assert wat._decode_body("Привіт".encode("utf-8"), "utf\x00-8") == "Привіт"
    body = '<meta charset="windows-1251"><p>Привіт</p>'.encode("windows-1251")
    assert "Привіт" in wat._decode_body(body, "utf\x00-8")


def test_bug_track_item_currency_change_is_not_a_drop(tmp_path):
    db = wat.CacheDB(tmp_path / "c.db")
    try:
        assert db.track_item("olx:1", "olx.ua", "GPU", 10000, "UAH", "u") == "new"
        assert db.track_item("olx:1", "olx.ua", "GPU", 500, "USD", "u") == "seen"
        row = db.conn.execute("SELECT last_price, currency FROM seen_items WHERE id = 'olx:1'").fetchone()
        assert row == (500, "USD")
        # Same currency after the switch: a real drop is still reported against the new baseline.
        assert db.track_item("olx:1", "olx.ua", "GPU", 450, "usd", "u") == "drop(500->450)"

        # A missing price must not rewrite the currency baseline either.
        assert db.track_item("olx:2", "olx.ua", "GPU", 10000, "UAH", "u") == "new"
        assert db.track_item("olx:2", "olx.ua", "GPU", None, "USD", "u") == "seen"
        row2 = db.conn.execute("SELECT last_price, currency FROM seen_items WHERE id = 'olx:2'").fetchone()
        assert row2 == (10000, "UAH")
    finally:
        db.close()


def test_bug_search_olx_seen_ids_added_after_filters(monkeypatch, capsys):
    q1 = [
        _olx_item(1, title="Promo duplicate", promo=True),
        _olx_item(2, title="Overpriced duplicate", price=9999),
        _olx_item(3, title="EXCLUDE duplicate", price=1000),
    ]
    q2 = [
        _olx_item(1, title="Organic 1", price=100),
        _olx_item(2, title="Organic 2", price=100),
        _olx_item(3, title="Organic 3", price=100),
    ]

    def fake(url, **kw):
        items = q1 if "query=first" in url else q2
        return _fetch_resp(json.dumps({"data": items}), "application/json", url=url)

    monkeypatch.setattr(wat, "fetch_url", fake)
    rc, out, _ = _run_wat(
        monkeypatch, capsys,
        ["search-olx", "first", "second", "--skip-promoted", "--max-price", "5000", "--exclude", "exclude", "--format", "json"],
    )
    assert rc == 0
    rows = json.loads(out)
    assert [r["id"] for r in rows] == [1, 2, 3]
    assert all(r["query"] == "second" for r in rows)
    assert [r["t"] for r in rows] == ["Organic 1", "Organic 2", "Organic 3"]


def test_bug_search_olx_local_min_max_currency_aware(monkeypatch, capsys):
    items = [
        _olx_item(1, title="UAH 100", price=100, currency="UAH"),
        _olx_item(2, title="UAH 900", price=900, currency="UAH"),
        _olx_item(3, title="UAH 1500", price=1500, currency="uah"),
        _olx_item(4, title="UAH 3000", price=3000, currency="UAH"),
        _olx_item(5, title="USD 500", price=500, currency="USD"),
        _olx_item(6, title="No price", price=None),
    ]
    monkeypatch.setattr(wat, "fetch_url", lambda u, **kw: _fetch_resp(json.dumps({"data": items}), "application/json", url=u))

    rc, out, _ = _run_wat(
        monkeypatch, capsys,
        ["search-olx", "gpu", "--min-price", "1000", "--max-price", "2000", "--currency", "UAH", "--format", "json"],
    )
    assert rc == 0
    assert [r["id"] for r in json.loads(out)] == [3, 5, 6]

    # With --currency USD the UAH rows are untouched, while the USD row is bounded locally.
    rc, out, _ = _run_wat(
        monkeypatch, capsys,
        ["search-olx", "gpu", "--min-price", "1000", "--max-price", "2000", "--currency", "USD", "--format", "json"],
    )
    assert rc == 0
    assert [r["id"] for r in json.loads(out)] == [1, 2, 3, 4, 6]


@pytest.mark.parametrize(
    "ctype,body",
    [
        ("text/plain", "[WARN] server started"),
        ("text/html", "{not json prose}"),
    ],
)
def test_bug_process_one_url_non_json_bracket_body_falls_back_to_html(monkeypatch, ctype, body):
    monkeypatch.setattr(wat, "fetch_url", lambda u, **kw: _fetch_resp(body, ctype, url=u))
    result = wat.process_one_url(**_process_kwargs("https://example.com/log"))
    assert result["data"]["type"] == "html"
    token = "WARN" if "WARN" in body else "not json prose"
    assert token in result["data"]["text"]


def test_bug_process_one_url_bom_and_suffix_content_types(monkeypatch):
    cases = [
        (b'\xef\xbb\xbf{"a": 1}', "application/json", "json"),
        (b'\xef\xbb\xbf{"a": 1}', "application/ld+json", "json"),
        (b'\xef\xbb\xbf{"a": 1}', "application/problem+json", "json"),
        (b'\xef\xbb\xbf<?xml version="1.0"?><root/>', "text/plain", "xml"),
        (b"<root><a>1</a></root>", "application/atom+xml", "xml"),
    ]
    for body, ctype, expected in cases:
        monkeypatch.setattr(wat, "fetch_url", lambda u, **kw: _fetch_resp(body, ctype, url=u))
        result = wat.process_one_url(**_process_kwargs("https://example.com/doc"))
        assert result["data"]["type"] == expected, (ctype, result["data"])


def test_bug_process_one_url_invalid_json_ctype_still_raises(monkeypatch):
    monkeypatch.setattr(wat, "fetch_url", lambda u, **kw: _fetch_resp("{not json", "application/json", url=u))
    with pytest.raises(wat.ToolError) as ei:
        wat.process_one_url(**_process_kwargs("https://example.com/bad"))
    assert ei.value.code == "INVALID_JSON"

    monkeypatch.setattr(wat, "fetch_url", lambda u, **kw: _fetch_resp("{not json", "application/ld+json", url=u))
    with pytest.raises(wat.ToolError) as ei2:
        wat.process_one_url(**_process_kwargs("https://example.com/bad2"))
    assert ei2.value.code == "INVALID_JSON"


def test_bug_process_one_url_cache_key_normalizes_url(monkeypatch, tmp_path):
    calls: list[str] = []

    def fake(u, **kw):
        calls.append(u)
        return _fetch_resp("<main><p>body</p></main>", url=u)

    monkeypatch.setattr(wat, "fetch_url", fake)
    db = wat.CacheDB(tmp_path / "cache.db")
    try:
        first = wat.process_one_url(**_process_kwargs("https://Example.COM:443/p#frag1", cache_db=db, ttl=60))
        assert first["cached"] is False
        same = wat.process_one_url(**_process_kwargs("https://example.com/p#frag2", cache_db=db, ttl=60))
        assert same["cached"] is True
        assert len(calls) == 1

        query = wat.process_one_url(**_process_kwargs("https://example.com/p?x=1", cache_db=db, ttl=60))
        path = wat.process_one_url(**_process_kwargs("https://example.com/other", cache_db=db, ttl=60))
        assert query["cached"] is False and path["cached"] is False
        assert len(calls) == 3
    finally:
        db.close()


def test_bug_cache_db_creates_missing_parent_directory(tmp_path):
    path = tmp_path / "data" / "nested" / "cache.db"
    assert not path.parent.exists()
    db = wat.CacheDB(path)
    try:
        assert db.track_item("olx:1", "olx.ua", "T", 100, "UAH", "u") == "new"
        assert path.exists()
    finally:
        db.close()


def test_bug_cache_db_unusable_path_raises_tool_error(tmp_path):
    path = tmp_path / "is_a_directory"
    path.mkdir()
    with pytest.raises(wat.ToolError) as ei:
        wat.CacheDB(path)
    assert ei.value.code == "CACHE_ERROR"
    assert ei.value.exit_code == wat.EXIT_ERROR


def test_bug_cli_unusable_cache_db_is_json_error(monkeypatch, capsys, tmp_path):
    path = tmp_path / "dbdir"
    path.mkdir()
    monkeypatch.setattr(wat, "fetch_url", lambda u, **kw: _fetch_resp("<main><p>x</p></main>", url=u))
    rc, out, err = _run_wat(
        monkeypatch, capsys,
        ["fetch", "https://example.com/", "--cache-db", str(path), "--ttl", "60"],
    )
    assert rc == wat.EXIT_ERROR
    assert out == ""
    assert json.loads(err)["error_code"] == "CACHE_ERROR"


def test_bug_cache_purge_missing_path_reports_and_creates_nothing(monkeypatch, capsys, tmp_path):
    path = tmp_path / "data" / "missing.db"
    rc, out, err = _run_wat(monkeypatch, capsys, ["cache-purge", "--cache-db", str(path)])
    assert rc == 0
    assert err == ""
    assert json.loads(out) == {"deleted_expired": 0, "missing": True}
    assert not path.exists()
    assert not path.parent.exists()


def test_bug_cache_corruption_keeps_backup_and_defers_warning(tmp_path, capsys):
    path = tmp_path / "broken.db"
    path.write_bytes(b"not a sqlite database file")
    db = wat.CacheDB(path)
    try:
        assert db.track_item("olx:1", "olx.ua", "T", 100, "UAH", "u") == "new"
    finally:
        db.close()
    first_backups = set(tmp_path.glob("broken.db.corrupt.*"))
    assert len(first_backups) == 1
    assert next(iter(first_backups)).read_bytes() == b"not a sqlite database file"
    assert capsys.readouterr().err == ""  # warning is deferred to the single stderr emitter

    # A second recovery in the same second must not overwrite the first backup.
    path.write_bytes(b"still not a sqlite database")
    db2 = wat.CacheDB(path)
    db2.close()
    all_backups = set(tmp_path.glob("broken.db.corrupt.*"))
    assert len(all_backups) == 2
    assert first_backups < all_backups
    assert next(iter(first_backups)).read_bytes() == b"not a sqlite database file"

    warnings = wat._drain_pending_warnings()
    assert len(warnings) == 2
    assert all("corrupt" in w for w in warnings)


def test_bug_cli_corrupt_cache_and_fetch_error_share_one_stderr_line(monkeypatch, capsys, tmp_path):
    path = tmp_path / "broken.db"
    path.write_bytes(b"not a sqlite database file")
    rc, out, err = _run_wat(
        monkeypatch, capsys,
        ["fetch", "http://127.0.0.1:1/", "--cache-db", str(path), "--ttl", "60"],
    )
    assert rc == wat.EXIT_BLOCKED_INPUT
    assert out == ""
    lines = [ln for ln in err.splitlines() if ln.strip()]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["error_code"] == "SSRF_BLOCKED"
    assert any("corrupt" in w for w in payload["warnings"])


def test_bug_cli_corrupt_cache_and_search_fallback_warning_share_one_line(monkeypatch, capsys, tmp_path):
    path = tmp_path / "broken.db"
    path.write_bytes(b"not a sqlite database file")
    html = '<html><body><a href="https://www.olx.ua/d/uk/obyavlenie/card-ID11Aa.html">Card</a></body></html>'

    def fake(u, **kw):
        if "/api/v1/offers/" in u:
            raise wat.ToolError("HTTP_403", "denied", wat.EXIT_ERROR, status=403)
        return _fetch_resp(html, "text/html", url=u)

    monkeypatch.setattr(wat, "fetch_url", fake)
    rc, out, err = _run_wat(
        monkeypatch, capsys,
        ["search-olx", "card", "--format", "json", "--cache-db", str(path)],
    )
    assert rc == 0
    assert json.loads(out)
    lines = [ln for ln in err.splitlines() if ln.strip()]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert "errors" not in payload
    assert wat._LINKS_FALLBACK_WARNING in payload["warnings"]
    assert any("corrupt" in w for w in payload["warnings"])


def test_bug_stats_currency_comparison_is_case_insensitive(monkeypatch, capsys):
    items = [
        _olx_item(1, title="Lower UAH", price=100, currency="uah"),
        _olx_item(2, title="Upper UAH", price=500, currency="UAH"),
        _olx_item(3, title="Lower USD", price=300, currency="usd"),
    ]
    monkeypatch.setattr(wat, "fetch_url", lambda u, **kw: _fetch_resp(json.dumps({"data": items}), "application/json", url=u))
    rc, out, _ = _run_wat(
        monkeypatch, capsys,
        ["search-olx", "gpu", "--summary", "--currency", "UAH", "--format", "json"],
    )
    assert rc == 0
    payload = json.loads(out)
    assert payload["count"] == 3
    assert payload["priced"] == 2
    assert payload["min"] == 100 and payload["max"] == 500
    assert [r["id"] for r in payload["top"]] == [1, 2]


def test_bug_process_one_url_non_json_body_only_downgrades_invalid_json(monkeypatch):
    def raise_other(*a, **k):
        raise wat.ToolError("EMPTY_JSON", "not a JSON decode failure")

    monkeypatch.setattr(wat, "fetch_url", lambda u, **kw: _fetch_resp("[WARN] x", "text/plain", url=u))
    monkeypatch.setattr(wat, "parse_json_doc", raise_other)
    with pytest.raises(wat.ToolError) as ei:
        wat.process_one_url(**_process_kwargs("https://example.com/x"))
    assert ei.value.code == "EMPTY_JSON"


def test_bug_search_olx_track_item_uses_requested_currency_for_null_cur(monkeypatch, capsys, tmp_path):
    row = {
        "id": 1,
        "t": "Null currency",
        "p": 100,
        "cur": None,
        "c": "",
        "cat_id": None,
        "cond": "",
        "promo": False,
        "biz": False,
        "d": "",
        "u": "https://www.olx.ua/uk/obyavlenie/x-ID1.html",
        "code": "",
        "search_url": "",
    }
    monkeypatch.setattr(wat, "_fetch_single_olx_query", lambda q, args: [dict(row)])
    db_path = tmp_path / "c.db"
    rc, out, _ = _run_wat(
        monkeypatch, capsys,
        ["search-olx", "gpu", "--currency", "USD", "--cache-db", str(db_path), "--format", "json"],
    )
    assert rc == 0
    assert len(json.loads(out)) == 1
    con = sqlite3.connect(str(db_path))
    try:
        assert con.execute("SELECT currency FROM seen_items WHERE id = 'olx:1'").fetchone()[0] == "USD"
    finally:
        con.close()


def test_bug_cli_corrupt_cache_purge_warns_in_one_stderr_line(monkeypatch, capsys, tmp_path):
    path = tmp_path / "broken.db"
    path.write_bytes(b"not a sqlite database file")
    rc, out, err = _run_wat(monkeypatch, capsys, ["cache-purge", "--cache-db", str(path)])
    assert rc == 0
    assert json.loads(out) == {"deleted_expired": 0}
    lines = [ln for ln in err.splitlines() if ln.strip()]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert any("corrupt" in w for w in payload["warnings"])
