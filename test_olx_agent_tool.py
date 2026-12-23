"""Pytest suite for olx_agent_tool.py.

Every HTTP call is mocked and every SQLite database lives in ``tmp_path``, so the
suite is fully offline and deterministic.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.parse

import pytest

import olx_agent_tool
from olx_agent_tool import (
    API_BASE,
    DEFAULT_BLACKLIST_RE,
    Offer,
    apply_dedup,
    emit_offers,
    fetch_offers,
    filter_offers,
    http_get_json,
    init_db,
    parse_offer,
    strip_html,
)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def api_item(
    offer_id: str | int = "10001",
    title: str = "NVIDIA Tesla P40 24GB",
    price: int | float | None = 12500,
    currency: str = "UAH",
    city: str = "Київ",
    url: str = "https://www.olx.ua/d/uk/obyavlenie/x-ID10001.html",
    state: str = "Вживане",
    business: bool = False,
    promotion: dict | None = None,
    created: str = "2026-12-20T10:00:00+0200",
    description: str | None = None,
) -> dict:
    item: dict = {
        "id": offer_id,
        "title": title,
        "url": url,
        "location": {"city": {"name": city}},
        "params": [
            {"key": "price", "value": {"value": price, "currency": currency}},
            {"key": "state", "value": {"label": state}},
        ],
        "business": business,
        "last_refresh_time": created,
    }
    if promotion is not None:
        item["promotion"] = promotion
    if description is not None:
        item["description"] = description
    return item


def make_offer(**overrides) -> Offer:
    data = {
        "id": 1,
        "title": "RTX 3090 24GB",
        "price": 40000,
        "currency": "UAH",
        "city": "Київ",
        "url": "https://www.olx.ua/d/uk/obyavlenie/x-ID1.html",
        "condition": "Вживане",
        "business": False,
        "promoted": False,
        "created": "2026-12-20",
    }
    data.update(overrides)
    return Offer(**data)


class FakeResponse:
    def __init__(self, body: str) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body.encode("utf-8")

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc_info) -> bool:
        return False


def patch_urlopen(monkeypatch, results):
    """Patch urlopen; ``results`` items are FakeResponse or Exception instances."""
    calls: list = []
    queue = list(results)
    last = results[-1]

    def fake_urlopen(req, timeout=None):
        calls.append(req)
        item = queue.pop(0) if queue else last
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(olx_agent_tool.urllib.request, "urlopen", fake_urlopen)
    return calls


def patch_sleep(monkeypatch):
    calls: list = []
    monkeypatch.setattr(olx_agent_tool.time, "sleep", lambda seconds: calls.append(seconds))
    return calls


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://www.olx.ua/api/v1/offers/", code, "err", None, None)


def run_main(monkeypatch, argv: list[str]) -> int:
    monkeypatch.setattr(sys, "argv", ["olx_agent_tool", *argv])
    return olx_agent_tool.main()


def query_params(url: str) -> dict:
    return urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)


# --------------------------------------------------------------------------- #
# strip_html
# --------------------------------------------------------------------------- #
def test_strip_html_removes_tags():
    assert strip_html("<p>Hello <b>world</b></p>") == "Hello world"


def test_strip_html_decodes_entities():
    assert strip_html("Hello&nbsp;World &amp; more") == "Hello World & more"


def test_strip_html_drops_script_and_style_with_contents():
    raw = "<p>Keep</p><script>var x = 1;</script><style>.a{color:red}</style><p>Text</p>"
    out = strip_html(raw)
    assert out == "Keep Text"
    assert "var x" not in out
    assert ".a{" not in out


def test_strip_html_converts_br_to_space():
    assert strip_html("Line1<br>Line2") == "Line1 Line2"
    assert strip_html("Line1<br/>Line2") == "Line1 Line2"
    assert strip_html("Line1<br />Line2") == "Line1 Line2"


def test_strip_html_collapses_whitespace():
    assert strip_html("  a \n\t b   c  ") == "a b c"


def test_strip_html_handles_empty_and_none():
    assert strip_html("") == ""
    assert strip_html(None) == ""


def test_strip_html_truncates_with_ellipsis():
    out = strip_html("<p>" + "a" * 50 + "</p>", max_chars=10)
    assert out == "aaaaaaaaa…"
    assert len(out) == 10


def test_strip_html_drops_multiline_and_uppercase_script_style_blocks():
    raw = (
        '<p>A</p><SCRIPT type="text/javascript">\nline1()\nline2()\n</SCRIPT>'
        "<STYLE>\nbody{color:red}\n</STYLE><p>B</p>"
    )
    out = strip_html(raw)
    assert out == "A B"
    assert "line1" not in out
    assert "color:red" not in out


def test_strip_html_keeps_long_text_when_max_chars_zero():
    text = "word " * 100
    out = strip_html(text, max_chars=0)
    assert out == " ".join(["word"] * 100)


# --------------------------------------------------------------------------- #
# parse_offer
# --------------------------------------------------------------------------- #
def test_parse_offer_extracts_normal_offer():
    offer = parse_offer(api_item())
    assert offer.id == 10001
    assert offer.title == "NVIDIA Tesla P40 24GB"
    assert offer.price == 12500
    assert offer.currency == "UAH"
    assert offer.city == "Київ"
    assert offer.url == "https://www.olx.ua/d/uk/obyavlenie/x-ID10001.html"
    assert offer.condition == "Вживане"
    assert offer.business is False
    assert offer.promoted is False
    assert offer.created == "2026-12-20"
    assert offer.description == ""
    assert offer.status == "new"


def test_parse_offer_reads_description_only_when_requested():
    item = api_item(description="<p>Body text</p>")
    assert parse_offer(item).description == ""
    assert parse_offer(item, max_desc_chars=50).description == "Body text"


def test_parse_offer_truncates_description():
    item = api_item(description="x" * 100)
    desc = parse_offer(item, max_desc_chars=10).description
    assert len(desc) == 10
    assert desc.endswith("…")


def test_parse_offer_handles_missing_optional_fields():
    offer = parse_offer({"id": "7"})
    assert offer.id == 7
    assert offer.title == ""
    assert offer.price is None
    assert offer.currency == "UAH"
    assert offer.city == ""
    assert offer.url == ""
    assert offer.condition == ""
    assert offer.created == ""
    assert offer.promoted is False


def test_parse_offer_rejects_missing_id():
    with pytest.raises(ValueError):
        parse_offer({"title": "no id"})


def test_parse_offer_rejects_non_dict():
    with pytest.raises(ValueError):
        parse_offer(["not", "a", "dict"])


def test_parse_offer_allows_missing_title():
    assert parse_offer({"id": 5}).title == ""


def test_parse_offer_ignores_non_dict_params_entries():
    item = api_item()
    item["params"] = ["x", {"key": "price", "value": "bad"}, 5]
    offer = parse_offer(item)
    assert offer.id == 10001
    assert offer.price is None
    assert offer.currency == "UAH"
    assert offer.condition == ""


def test_parse_offer_preserves_unicode_and_emoji():
    offer = parse_offer(api_item(title="Відеокарта 🔥 GeForce RTX", city="Львів"))
    assert offer.title == "Відеокарта 🔥 GeForce RTX"
    assert offer.city == "Львів"


def test_parse_offer_detects_promotion_flags():
    assert parse_offer(api_item(promotion={"top_ad": True})).promoted is True
    assert parse_offer(api_item(promotion={"highlighted": True})).promoted is True
    assert parse_offer(api_item(promotion={"urgent": True})).promoted is True
    assert parse_offer(api_item(promotion={"highlighted": False})).promoted is False


def test_parse_offer_falls_back_to_region_and_created_time():
    item = api_item()
    item["location"] = {"region": {"name": "Одеська область"}}
    item.pop("last_refresh_time")
    item["created_time"] = "2026-11-01T09:00:00+0200"
    offer = parse_offer(item)
    assert offer.city == "Одеська область"
    assert offer.created == "2026-11-01"


# --------------------------------------------------------------------------- #
# fetch_offers
# --------------------------------------------------------------------------- #
def test_fetch_offers_builds_query_params(monkeypatch):
    captured = {}

    def fake_json(url, **kwargs):
        captured["url"] = url
        return {"data": [api_item()]}

    monkeypatch.setattr(olx_agent_tool, "http_get_json", fake_json)
    offers = fetch_offers(
        "rtx 3090",
        limit=7,
        offset=14,
        category_id=123,
        min_price=1000,
        max_price=2000,
        currency="USD",
        sort_by="filter_float_price:asc",
    )

    assert captured["url"].startswith(f"{API_BASE}/?")
    params = query_params(captured["url"])
    assert params["query"] == ["rtx 3090"]
    assert params["limit"] == ["7"]
    assert params["offset"] == ["14"]
    assert params["category_id"] == ["123"]
    assert params["filter_float_price:from"] == ["1000"]
    assert params["filter_float_price:to"] == ["2000"]
    assert params["currency"] == ["USD"]
    assert params["sort_by"] == ["filter_float_price:asc"]
    assert len(offers) == 1
    assert isinstance(offers[0], Offer)


def test_fetch_offers_omits_optional_params(monkeypatch):
    captured = {}

    def fake_json(url, **kwargs):
        captured["url"] = url
        return {"data": []}

    monkeypatch.setattr(olx_agent_tool, "http_get_json", fake_json)
    fetch_offers("tesla p40")
    params = query_params(captured["url"])
    assert "category_id" not in params
    assert "filter_float_price:from" not in params
    assert "filter_float_price:to" not in params
    assert params["currency"] == ["UAH"]
    assert params["sort_by"] == ["created_at:desc"]


def test_fetch_offers_clamps_limit(monkeypatch):
    urls = []

    def fake_json(url, **kwargs):
        urls.append(url)
        return {"data": []}

    monkeypatch.setattr(olx_agent_tool, "http_get_json", fake_json)
    fetch_offers("x", limit=500)
    fetch_offers("x", limit=0)
    assert query_params(urls[0])["limit"] == ["50"]
    assert query_params(urls[1])["limit"] == ["1"]


def test_fetch_offers_skips_malformed_and_warns(monkeypatch, capsys):
    def fake_json(url, **kwargs):
        return {"data": [api_item(offer_id="1"), {"title": "no id"}, api_item(offer_id="2")]}

    monkeypatch.setattr(olx_agent_tool, "http_get_json", fake_json)
    offers = fetch_offers("gpu")
    assert [o.id for o in offers] == [1, 2]
    assert "[warn] skipped malformed offer" in capsys.readouterr().err


def test_fetch_offers_passes_description_limit(monkeypatch):
    def fake_json(url, **kwargs):
        return {"data": [api_item(description="y" * 80)]}

    monkeypatch.setattr(olx_agent_tool, "http_get_json", fake_json)
    offers = fetch_offers("gpu", max_desc_chars=12)
    assert len(offers[0].description) == 12


@pytest.mark.parametrize(
    "bad_item",
    [
        "bad",
        {"id": 2, "location": "Kyiv"},
        {"id": 3, "location": {"city": "Kyiv"}},
        {"id": 4, "promotion": "top"},
    ],
    ids=["non-dict-item", "non-dict-location", "non-dict-city", "non-dict-promotion"],
)
def test_fetch_offers_skips_items_with_unexpected_shapes(monkeypatch, capsys, bad_item):
    def fake_json(url, **kwargs):
        return {"data": [api_item(offer_id="1"), bad_item, api_item(offer_id="9")]}

    monkeypatch.setattr(olx_agent_tool, "http_get_json", fake_json)
    offers = fetch_offers("gpu")
    assert [o.id for o in offers] == [1, 9]
    assert "[warn] skipped malformed offer" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# http_get_json
# --------------------------------------------------------------------------- #
def test_http_get_json_returns_dict(monkeypatch):
    patch_urlopen(monkeypatch, [FakeResponse('{"data": [{"id": 1}]}')])
    assert http_get_json("https://example.invalid/api") == {"data": [{"id": 1}]}


def test_http_get_json_rejects_non_object_json(monkeypatch):
    patch_sleep(monkeypatch)
    patch_urlopen(monkeypatch, [FakeResponse("[1, 2, 3]")])
    with pytest.raises(RuntimeError) as exc:
        http_get_json("https://example.invalid/api")
    assert "Expected JSON object" in str(exc.value)


def test_http_get_json_rejects_empty_body(monkeypatch):
    patch_sleep(monkeypatch)
    patch_urlopen(monkeypatch, [FakeResponse("   ")])
    with pytest.raises(RuntimeError) as exc:
        http_get_json("https://example.invalid/api")
    assert "Empty response body" in str(exc.value)


@pytest.mark.parametrize("code", [429, 500, 502, 503, 504])
def test_http_get_json_retries_transient_errors(monkeypatch, code):
    sleeps = patch_sleep(monkeypatch)
    calls = patch_urlopen(monkeypatch, [http_error(code), FakeResponse('{"data": []}')])
    assert http_get_json("https://example.invalid/api") == {"data": []}
    assert len(calls) == 2
    assert sleeps == [1.5]


def test_http_get_json_does_not_retry_403(monkeypatch):
    sleeps = patch_sleep(monkeypatch)
    calls = patch_urlopen(monkeypatch, [http_error(403)])
    with pytest.raises(RuntimeError) as exc:
        http_get_json("https://example.invalid/api")
    assert "403" in str(exc.value)
    assert len(calls) == 1
    assert sleeps == []


def test_http_get_json_does_not_retry_404(monkeypatch):
    patch_sleep(monkeypatch)
    calls = patch_urlopen(monkeypatch, [http_error(404)])
    with pytest.raises(RuntimeError) as exc:
        http_get_json("https://example.invalid/api")
    assert "HTTP 404" in str(exc.value)
    assert len(calls) == 1


def test_http_get_json_fails_after_retry_limit(monkeypatch):
    patch_sleep(monkeypatch)
    calls = patch_urlopen(monkeypatch, [http_error(500)])
    with pytest.raises(RuntimeError):
        http_get_json("https://example.invalid/api")
    assert len(calls) == 3


def test_http_get_json_retries_url_errors(monkeypatch):
    sleeps = patch_sleep(monkeypatch)
    patch_urlopen(
        monkeypatch,
        [urllib.error.URLError("boom"), FakeResponse('{"ok": true}')],
    )
    assert http_get_json("https://example.invalid/api") == {"ok": True}
    assert sleeps == [1.5]


def test_http_get_json_raises_after_url_error_limit(monkeypatch):
    patch_sleep(monkeypatch)
    patch_urlopen(monkeypatch, [TimeoutError("slow")])
    with pytest.raises(RuntimeError) as exc:
        http_get_json("https://example.invalid/api")
    assert "Request failed" in str(exc.value)


# --------------------------------------------------------------------------- #
# filter_offers
# --------------------------------------------------------------------------- #
def test_filter_offers_max_price_is_inclusive():
    offers = [make_offer(id=1, price=20000), make_offer(id=2, price=20001)]
    kept = filter_offers(offers, None, None, skip_promoted=False, max_price=20000)
    assert [o.id for o in kept] == [1]


def test_filter_offers_skip_promoted():
    offers = [make_offer(id=1), make_offer(id=2, promoted=True)]
    assert [o.id for o in filter_offers(offers, None, None, skip_promoted=True)] == [1]
    assert [o.id for o in filter_offers(offers, None, None, skip_promoted=False)] == [1, 2]


def test_filter_offers_exclude_regex_hits_title_and_description():
    offers = [
        make_offer(id=1, title="RTX 3090 коробка"),
        make_offer(id=2, title="RTX 3090", description="стан: несправна"),
        make_offer(id=3, title="RTX 3090"),
    ]
    kept = filter_offers(
        offers,
        exclude_re=olx_agent_tool.DEFAULT_BLACKLIST_RE,
        must_match_re=None,
        skip_promoted=False,
    )
    assert [o.id for o in kept] == [3]


def test_filter_offers_must_match_regex():
    offers = [make_offer(id=1, title="RTX 3090 24GB"), make_offer(id=2, title="RX 6800")]
    kept = filter_offers(
        offers,
        exclude_re=None,
        must_match_re=olx_agent_tool.re.compile("3090"),
        skip_promoted=False,
    )
    assert [o.id for o in kept] == [1]


def test_filter_offers_dedups_by_id_in_batch():
    offers = [make_offer(id=1), make_offer(id=1, price=999), make_offer(id=2)]
    kept = filter_offers(offers, None, None, skip_promoted=False)
    assert [o.id for o in kept] == [1, 2]
    assert kept[0].price == 40000


def test_filter_offers_allows_missing_price():
    offers = [make_offer(id=1, price=None), make_offer(id=2, price=50000)]
    kept = filter_offers(offers, None, None, skip_promoted=False, max_price=20000)
    assert [o.id for o in kept] == [1]


def test_filter_offers_combines_all_filters():
    offers = [
        make_offer(id=1, title="RTX 3090 24GB", price=40000),
        make_offer(id=2, title="RTX 3090 24GB", price=45000, promoted=True),
        make_offer(id=3, title="RTX 3090 кулер", price=30000),
        make_offer(id=4, title="RX 6800 16GB", price=18000),
    ]
    kept = filter_offers(
        offers,
        exclude_re=DEFAULT_BLACKLIST_RE,
        must_match_re=olx_agent_tool.re.compile("3090", olx_agent_tool.re.IGNORECASE),
        skip_promoted=True,
        max_price=42000,
    )
    assert [o.id for o in kept] == [1]


# --------------------------------------------------------------------------- #
# DEFAULT_BLACKLIST_RE
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "title",
    [
        "NVIDIA Tesla K80 12GB",
        "NVIDIA Tesla M10 32GB",
        "NVIDIA Tesla M40 24GB",
        "NVIDIA Tesla M60 16GB",
        "NVIDIA GRID K1 16GB",
        "NVIDIA GRID K2 8GB",
        "Sapphire RX 580 mining edition",
        "NVIDIA CMP 30HX 6GB",
        "Radeon RX 6600 8GB",
        "RTX 2060 Super 8 Гб",
        "RTX 3060 8GB",
        "Кулер для відеокарти RTX 3090",
        "Tesla P40 на запчастини",
        "RTX 3090 несправна",
        "Коробка від RTX 3090",
    ],
)
def test_blacklist_rejects_unsuitable_listings(title):
    assert DEFAULT_BLACKLIST_RE.search(title) is not None


@pytest.mark.parametrize(
    "title",
    [
        "AMD Radeon Vega Frontier Edition 16GB",
        "Radeon Pro WX 9100 16GB",
        "AMD Radeon Instinct MI25 16GB",
        "NVIDIA Tesla P40 24GB",
        "NVIDIA Tesla P100 16GB",
        "AMD Instinct MI50 32GB",
        "RTX 3060 12GB",
        "AMD Radeon RX 6800 16GB",
        "AMD Radeon RX 6900 XT 16GB",
        "RTX 4060 Ti 16GB",
        "RTX 5060 Ti 16GB",
        "RTX 3090 24GB",
        "RTX 3090 24 ГБ",
        "Tesla P40 24GB",
    ],
)
def test_blacklist_accepts_target_cards(title):
    assert DEFAULT_BLACKLIST_RE.search(title) is None


# --------------------------------------------------------------------------- #
# SQLite dedup
# --------------------------------------------------------------------------- #
def test_apply_dedup_first_run_marks_new(tmp_path):
    conn = init_db(tmp_path / "cache.db")
    try:
        offers = [make_offer(id=1, price=11000)]
        out = apply_dedup(conn, offers, only_new=False)
        assert [o.status for o in out] == ["new"]
    finally:
        conn.close()


def test_apply_dedup_second_run_only_new_is_empty(tmp_path):
    db = tmp_path / "cache.db"
    conn = init_db(db)
    try:
        apply_dedup(conn, [make_offer(id=1, price=11000)], only_new=False)
        out = apply_dedup(conn, [make_offer(id=1, price=11000)], only_new=True)
        assert out == []
    finally:
        conn.close()


def test_apply_dedup_second_run_marks_seen(tmp_path):
    db = tmp_path / "cache.db"
    conn = init_db(db)
    try:
        apply_dedup(conn, [make_offer(id=1, price=11000)], only_new=False)
        out = apply_dedup(conn, [make_offer(id=1, price=11000)], only_new=False)
        assert [o.status for o in out] == ["seen"]
    finally:
        conn.close()


def test_apply_dedup_detects_price_drop(tmp_path):
    db = tmp_path / "cache.db"
    conn = init_db(db)
    try:
        apply_dedup(conn, [make_offer(id=1, price=11000)], only_new=False)
        out = apply_dedup(conn, [make_offer(id=1, price=9800)], only_new=False)
        assert [o.status for o in out] == ["drop(11000->9800)"]
    finally:
        conn.close()


def test_apply_dedup_price_increase_is_not_a_drop(tmp_path):
    db = tmp_path / "cache.db"
    conn = init_db(db)
    try:
        apply_dedup(conn, [make_offer(id=1, price=11000)], only_new=False)
        out = apply_dedup(conn, [make_offer(id=1, price=12000)], only_new=False)
        assert [o.status for o in out] == ["seen"]
    finally:
        conn.close()


def test_apply_dedup_persists_across_reopen(tmp_path):
    db = tmp_path / "cache.db"
    conn = init_db(db)
    apply_dedup(conn, [make_offer(id=1, price=11000)], only_new=False)
    conn.close()

    conn = init_db(db)
    try:
        out = apply_dedup(conn, [make_offer(id=1, price=11000)], only_new=True)
        assert out == []
        row = conn.execute("SELECT title, last_price FROM seen_offers WHERE id = 1").fetchone()
        assert row == ("RTX 3090 24GB", 11000)
    finally:
        conn.close()


def test_apply_dedup_multiple_ids(tmp_path):
    db = tmp_path / "cache.db"
    conn = init_db(db)
    try:
        apply_dedup(
            conn,
            [make_offer(id=1, price=11000), make_offer(id=2, price=20000)],
            only_new=False,
        )
        out = apply_dedup(
            conn,
            [
                make_offer(id=1, price=11000),
                make_offer(id=2, price=18000),
                make_offer(id=3, price=5000),
            ],
            only_new=False,
        )
        assert [(o.id, o.status) for o in out] == [
            (1, "seen"),
            (2, "drop(20000->18000)"),
            (3, "new"),
        ]
    finally:
        conn.close()


def test_apply_dedup_without_price_never_drops(tmp_path):
    db = tmp_path / "cache.db"
    conn = init_db(db)
    try:
        apply_dedup(conn, [make_offer(id=1, price=None)], only_new=False)
        out = apply_dedup(conn, [make_offer(id=1, price=None)], only_new=False)
        assert [o.status for o in out] == ["seen"]
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Offer serialization / emit_offers
# --------------------------------------------------------------------------- #
def test_to_compact_dict_minimal_keys():
    row = make_offer(id=9, price=12500, title="Tesla P40", city="Київ").to_compact_dict()
    assert row["id"] == 9
    assert row["t"] == "Tesla P40"
    assert row["p"] == "12500 UAH"
    assert row["c"] == "Київ"
    assert row["st"] == "new"
    assert row["u"].startswith("https://")
    assert "desc" not in row


def test_to_compact_dict_optional_keys():
    row = make_offer(tier="T1", condition="Вживане", business=True, description="body").to_compact_dict(
        include_desc=True
    )
    assert row["tier"] == "T1"
    assert row["cond"] == "Вживане"
    assert row["biz"] == 1
    assert row["d"] == "2026-12-20"
    assert row["desc"] == "body"


def test_to_compact_dict_missing_price():
    assert make_offer(price=None).to_compact_dict()["p"] == "n/a"


def test_to_tsv_line_basic():
    line = make_offer(id=5, price=12500).to_tsv_line()
    assert line.split("\t") == [
        "5",
        "12500UAH",
        "new,Вживане",
        "Київ",
        "RTX 3090 24GB",
        "https://www.olx.ua/d/uk/obyavlenie/x-ID1.html",
    ]


def test_to_tsv_line_flags_order_and_seen_status():
    line = make_offer(tier="T2", status="drop(20000->18000)", condition="Нове", business=True)
    assert line.to_tsv_line().split("\t")[2] == "T2,drop(20000->18000),Нове,biz"
    assert make_offer(status="seen").to_tsv_line().split("\t")[2] == "Вживане"


def test_to_tsv_line_sanitizes_tabs_newlines():
    offer = make_offer(title="Line1\nLine2\tTabbed\rCR", city="Київ\n")
    fields = offer.to_tsv_line().split("\t")
    assert len(fields) == 6
    assert fields[3] == "Київ"
    assert fields[4] == "Line1 Line2 Tabbed CR"
    assert "\n" not in offer.to_tsv_line()
    assert "\r" not in offer.to_tsv_line()


def test_to_tsv_line_sanitizes_condition_description_and_url():
    offer = make_offer(
        condition="Вживане\nта\tперевірене",
        description="Line1\nLine2\tTabbed\rCR",
        url="https://www.olx.ua/d/uk/x-ID1.html\nnext",
    )
    line = offer.to_tsv_line(include_desc=True)
    assert "\n" not in line
    assert "\r" not in line
    fields = line.split("\t")
    assert len(fields) == 7
    assert fields[2] == "new,Вживане та перевірене"
    assert fields[5] == "https://www.olx.ua/d/uk/x-ID1.html next"
    assert fields[6] == "Line1 Line2 Tabbed CR"


def test_to_tsv_line_missing_price():
    assert make_offer(price=None).to_tsv_line().split("\t")[1] == "n/a"


def test_to_tsv_line_include_desc():
    offer = make_offer(description="short desc")
    assert offer.to_tsv_line(include_desc=True).split("\t")[-1] == "short desc"
    assert len(offer.to_tsv_line().split("\t")) == 6


def test_emit_offers_tsv_header_and_rows(capsys):
    emit_offers([make_offer(id=1), make_offer(id=2)], "tsv", include_desc=False)
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "id\tprice\tflags\tcity\ttitle\turl"
    assert len(lines) == 3
    assert lines[1].startswith("1\t")


def test_emit_offers_tsv_empty_list_has_only_header(capsys):
    emit_offers([], "tsv", include_desc=False)
    assert capsys.readouterr().out.splitlines() == ["id\tprice\tflags\tcity\ttitle\turl"]


def test_emit_offers_tsv_include_desc_column(capsys):
    emit_offers([make_offer(description="body")], "tsv", include_desc=True)
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].endswith("\tdesc")
    assert lines[1].endswith("\tbody")


def test_emit_offers_json_is_compact(capsys):
    emit_offers([make_offer(id=1)], "json", include_desc=False)
    out = capsys.readouterr().out.strip()
    assert json.loads(out)[0]["id"] == 1
    assert ", " not in out and ": " not in out


def test_emit_offers_json_pretty(capsys):
    emit_offers([make_offer(id=1)], "json-pretty", include_desc=False)
    out = capsys.readouterr().out
    assert len(out.strip().splitlines()) > 1
    assert json.loads(out)[0]["id"] == 1


def test_tsv_output_never_leaks_raw_script_html():
    offer = parse_offer(api_item(description="<p>clean text</p><script>evil()</script>"), max_desc_chars=100)
    line = offer.to_tsv_line(include_desc=True)
    assert "<script" not in line
    assert "evil()" not in line
    assert "clean text" in line


# --------------------------------------------------------------------------- #
# CLI: search
# --------------------------------------------------------------------------- #
def test_cli_search_tsv(monkeypatch, capsys):
    def fake_json(url, **kwargs):
        return {"data": [api_item(offer_id="1", price=10000), api_item(offer_id="2", price=12000)]}

    monkeypatch.setattr(olx_agent_tool, "http_get_json", fake_json)
    assert run_main(monkeypatch, ["search", "rtx 3090"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "id\tprice\tflags\tcity\ttitle\turl"
    assert len(lines) == 3
    assert lines[1].split("\t")[0] == "1"


def test_cli_search_applies_filters(monkeypatch, capsys):
    def fake_json(url, **kwargs):
        return {
            "data": [
                api_item(offer_id="1", price=10000),
                api_item(offer_id="2", price=30000),
                api_item(offer_id="3", price=10000, title="RTX 3090 коробка"),
                api_item(offer_id="4", price=10000, promotion={"top_ad": True}),
            ]
        }

    monkeypatch.setattr(olx_agent_tool, "http_get_json", fake_json)
    assert (
        run_main(
            monkeypatch,
            ["search", "rtx", "--max-price", "20000", "--exclude", "коробк", "--skip-promoted"],
        )
        == 0
    )
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2
    assert lines[1].split("\t")[0] == "1"


def test_cli_search_must_match(monkeypatch, capsys):
    def fake_json(url, **kwargs):
        return {"data": [api_item(offer_id="1", title="RTX 3090 24GB")]}

    monkeypatch.setattr(olx_agent_tool, "http_get_json", fake_json)
    assert run_main(monkeypatch, ["search", "gpu", "--must-match", "4090"]) == 0
    assert capsys.readouterr().out.splitlines() == ["id\tprice\tflags\tcity\ttitle\turl"]


def test_cli_search_json_format(monkeypatch, capsys):
    def fake_json(url, **kwargs):
        return {"data": [api_item(offer_id="1")]}

    monkeypatch.setattr(olx_agent_tool, "http_get_json", fake_json)
    assert run_main(monkeypatch, ["search", "gpu", "--format", "json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert isinstance(rows, list)
    assert rows[0]["id"] == 1
    assert rows[0]["p"] == "12500 UAH"


def test_cli_search_include_desc(monkeypatch, capsys):
    def fake_json(url, **kwargs):
        return {"data": [api_item(offer_id="1", description="<b>nice card</b>")]}

    monkeypatch.setattr(olx_agent_tool, "http_get_json", fake_json)
    assert run_main(monkeypatch, ["search", "gpu", "--include-desc"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].endswith("\tdesc")
    assert lines[1].endswith("\tnice card")


def test_cli_search_dedup_only_new_second_run_is_header_only(monkeypatch, capsys, tmp_path):
    def fake_json(url, **kwargs):
        return {"data": [api_item(offer_id="1")]}

    monkeypatch.setattr(olx_agent_tool, "http_get_json", fake_json)
    db = str(tmp_path / "cache.db")

    assert run_main(monkeypatch, ["search", "gpu", "--db", db, "--only-new"]) == 0
    first = capsys.readouterr().out.splitlines()
    assert len(first) == 2

    assert run_main(monkeypatch, ["search", "gpu", "--db", db, "--only-new"]) == 0
    second = capsys.readouterr().out.splitlines()
    assert second == ["id\tprice\tflags\tcity\ttitle\turl"]


def test_cli_search_network_error(monkeypatch, capsys):
    def fake_json(url, **kwargs):
        raise RuntimeError("HTTP 403 from OLX API")

    monkeypatch.setattr(olx_agent_tool, "http_get_json", fake_json)
    assert run_main(monkeypatch, ["search", "gpu"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err) == {"error": "HTTP 403 from OLX API"}


# --------------------------------------------------------------------------- #
# CLI: detail
# --------------------------------------------------------------------------- #
def test_cli_detail_strips_html_and_respects_max_chars(monkeypatch, capsys):
    def fake_json(url, **kwargs):
        assert url == f"{API_BASE}/123/"
        return {
            "data": api_item(
                offer_id="123",
                title="Tesla P40",
                description="<p>Hello world this is a long description</p><script>evil()</script>",
            )
        }

    monkeypatch.setattr(olx_agent_tool, "http_get_json", fake_json)
    assert run_main(monkeypatch, ["detail", "123", "--max-chars", "15"]) == 0
    row = json.loads(capsys.readouterr().out)
    assert row["id"] == 123
    assert row["t"] == "Tesla P40"
    assert row["desc"].endswith("…")
    assert len(row["desc"]) == 15
    assert "evil" not in row["desc"]
    assert "<script" not in row["desc"]


def test_cli_detail_json_pretty(monkeypatch, capsys):
    def fake_json(url, **kwargs):
        return {"data": api_item(offer_id="5")}

    monkeypatch.setattr(olx_agent_tool, "http_get_json", fake_json)
    assert run_main(monkeypatch, ["detail", "5", "--format", "json-pretty"]) == 0
    out = capsys.readouterr().out
    assert len(out.strip().splitlines()) > 1
    assert json.loads(out)["id"] == 5


# --------------------------------------------------------------------------- #
# CLI: gpu-watch
# --------------------------------------------------------------------------- #
GPU_BY_QUERY = {
    "Vega Frontier Edition": [
        api_item(offer_id="11", title="AMD Radeon Vega Frontier Edition 16GB", price=11000),
        api_item(offer_id="12", title="NVIDIA Tesla K80 12GB", price=5000),
        api_item(offer_id="13", title="Radeon RX 6600 8GB", price=4000),
    ],
    "Tesla P40": [
        api_item(offer_id="14", title="NVIDIA Tesla P40 24GB", price=15000),
        api_item(offer_id="15", title="Tesla P40 несправна", price=3000),
    ],
}


def test_cli_gpu_watch_filters_and_labels_tier(monkeypatch, capsys, tmp_path):
    def fake_json(url, **kwargs):
        query = query_params(url)["query"][0]
        return {"data": GPU_BY_QUERY.get(query, [])}

    monkeypatch.setattr(olx_agent_tool, "http_get_json", fake_json)
    db = str(tmp_path / "gpu.db")
    assert run_main(monkeypatch, ["gpu-watch", "--tier", "T1", "--delay", "0", "--db", db]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "id\tprice\tflags\tcity\ttitle\turl"
    ids = [line.split("\t")[0] for line in lines[1:]]
    assert ids == ["11", "14"]
    for line in lines[1:]:
        assert line.split("\t")[2].startswith("T1")


def test_cli_gpu_watch_keeps_p40_and_drops_k80(monkeypatch, capsys, tmp_path):
    def fake_json(url, **kwargs):
        query = query_params(url)["query"][0]
        return {"data": GPU_BY_QUERY.get(query, [])}

    monkeypatch.setattr(olx_agent_tool, "http_get_json", fake_json)
    db = str(tmp_path / "gpu.db")
    assert run_main(monkeypatch, ["gpu-watch", "--tier", "T1", "--delay", "0", "--db", db]) == 0
    out = capsys.readouterr().out
    assert "Tesla P40 24GB" in out
    assert "K80" not in out
    assert "RX 6600 8GB" not in out
    assert "несправна" not in out


def test_cli_gpu_watch_network_errors_exit_code_2(monkeypatch, capsys, tmp_path):
    def fake_json(url, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(olx_agent_tool, "http_get_json", fake_json)
    db = str(tmp_path / "gpu.db")
    assert run_main(monkeypatch, ["gpu-watch", "--tier", "T1", "--delay", "0", "--db", db]) == 2
    captured = capsys.readouterr()
    assert "queries failed" in captured.err
    assert captured.out.splitlines() == ["id\tprice\tflags\tcity\ttitle\turl"]


# --------------------------------------------------------------------------- #
# CLI: argparse contract
# --------------------------------------------------------------------------- #
def test_cli_rejects_unknown_subcommand(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["olx_agent_tool", "bogus"])
    with pytest.raises(SystemExit):
        olx_agent_tool.main()


def test_cli_detail_requires_offer_id(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["olx_agent_tool", "detail"])
    with pytest.raises(SystemExit):
        olx_agent_tool.main()


def test_cli_argparse_errors_are_json(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["olx_agent_tool", "bogus"])
    with pytest.raises(SystemExit) as exc:
        olx_agent_tool.main()
    assert exc.value.code == 2
    err = capsys.readouterr().err
    lines = [ln for ln in err.splitlines() if ln.strip()]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["error_code"] == "INVALID_INPUT"
    assert "bogus" in payload["message"]


def test_cli_detail_bad_int_is_json_error(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["olx_agent_tool", "detail", "not-an-int"])
    with pytest.raises(SystemExit) as exc:
        olx_agent_tool.main()
    assert exc.value.code == 2
    payload = json.loads(capsys.readouterr().err.strip())
    assert payload["error_code"] == "INVALID_INPUT"
    assert "offer_id" in payload["message"]


# --------------------------------------------------------------------------- #
# Review round 2: currency-aware dedup and price bounds
# --------------------------------------------------------------------------- #
def test_apply_dedup_currency_change_is_not_a_drop(tmp_path):
    conn = init_db(tmp_path / "cache.db")
    try:
        first = apply_dedup(conn, [make_offer(id=1, price=10000, currency="UAH")], only_new=False)
        assert [o.status for o in first] == ["new"]

        switched = apply_dedup(conn, [make_offer(id=1, price=500, currency="USD")], only_new=False)
        assert [o.status for o in switched] == ["seen"]
        row = conn.execute("SELECT last_price, currency FROM seen_offers WHERE id = 1").fetchone()
        assert row == (500, "USD")

        dropped = apply_dedup(conn, [make_offer(id=1, price=450, currency="usd")], only_new=False)
        assert [o.status for o in dropped] == ["drop(500->450)"]
    finally:
        conn.close()


def test_apply_dedup_currency_change_is_seen_for_only_new(tmp_path):
    conn = init_db(tmp_path / "cache.db")
    try:
        apply_dedup(conn, [make_offer(id=1, price=10000, currency="UAH")], only_new=False)
        assert apply_dedup(conn, [make_offer(id=1, price=500, currency="USD")], only_new=True) == []
        assert apply_dedup(conn, [make_offer(id=1, price=400, currency="USD")], only_new=True)[0].status == "drop(500->400)"
    finally:
        conn.close()


def test_filter_offers_price_bounds_only_match_requested_currency():
    offers = [
        make_offer(id=1, price=100, currency="UAH"),
        make_offer(id=2, price=1500, currency="uah"),
        make_offer(id=3, price=3000, currency="UAH"),
        make_offer(id=4, price=500, currency="USD"),
        make_offer(id=5, price=None, currency="UAH"),
    ]
    kept = filter_offers(
        offers,
        None,
        None,
        skip_promoted=False,
        max_price=2000,
        min_price=1000,
        currency="UAH",
    )
    assert [o.id for o in kept] == [2, 4, 5]


def test_filter_offers_dedup_does_not_burn_id_on_filtered_first_row():
    promoted_first = [make_offer(id=1, promoted=True), make_offer(id=1)]
    assert [o.id for o in filter_offers(promoted_first, None, None, skip_promoted=True)] == [1]

    excluded_first = [make_offer(id=2, title="Кулер"), make_offer(id=2, title="RTX 3090 24GB")]
    kept = filter_offers(excluded_first, DEFAULT_BLACKLIST_RE, None, skip_promoted=False)
    assert [o.id for o in kept] == [2]


def test_cli_search_local_min_max_currency_aware(monkeypatch, capsys):
    def fake_json(url, **kwargs):
        return {
            "data": [
                api_item(offer_id="1", price=100, currency="UAH"),
                api_item(offer_id="2", price=1500, currency="UAH"),
                api_item(offer_id="3", price=500, currency="USD"),
            ]
        }

    monkeypatch.setattr(olx_agent_tool, "http_get_json", fake_json)
    assert (
        run_main(
            monkeypatch,
            ["search", "gpu", "--min-price", "1000", "--max-price", "2000", "--currency", "UAH", "--format", "json"],
        )
        == 0
    )
    rows = json.loads(capsys.readouterr().out)
    assert [r["id"] for r in rows] == [2, 3]
