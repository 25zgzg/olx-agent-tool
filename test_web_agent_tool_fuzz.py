"""Deterministic stdlib-only fuzz/property tests for `web_agent_tool`.

No hypothesis, no new deps, no network: every test builds its own corpus from
`random.Random(42)` so a rerun produces the exact same 200 cases per invariant.

Each invariant below was derived by reading `web_agent_tool.py` first; the line
references in the docstrings point at the contract being asserted.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import string
import urllib.parse

import pytest

import web_agent_tool as wat

SEED = 42
N = 200

# Independent copy of web_agent_tool._TRACKING_PARAMS (web_agent_tool.py:918-931).
# Deliberately NOT imported from the module: a silent change in the product set must show up here.
TRACKING_PARAMS = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "search_reason",
        "ref",
        "referrer",
        "fbclid",
        "gclid",
        "context",
        "reason",
    }
)

_SHORT_ID_RE = re.compile(r"^ID[A-Za-z0-9]+$")


# ---------------------------------------------------------------------------
# Corpus generators (all deterministic, seeded per test)
# ---------------------------------------------------------------------------

_CHARS = (
    string.ascii_letters
    + string.digits
    + " \t\r\n\x00\x01\x1b\x7f"
    + " .,;:!?/\\|-_=+&%#@~^`'\"()[]{}<>*$"
    + "абвгґдеєжзиіїйклмнопрстуфхцчшщьюяАБВГҐДЕЄЖЗИІЇЙКЛМНОПРСТУФХЦЧШЩЬЮЯ"
    + "😀🔥💥🚀"
    + "\u2028\u2029\u202e\ufeff\u00a0\u00ad\u200b"
)

_ID_ALPHABET = string.ascii_letters + string.digits

_FIXED_STRINGS = [
    "",
    " ",
    "\t\r\n\x00",
    "   \t  \n ",
    "http://[bad",
    "javascript:alert(1)",
    "//",
    "?query",
    "https://www.olx.ua/d/uk/obyavlenie/x-ID1.html?utm_source=a&utm_medium=b#f",
    "https://www.olx.ua/d/uk/obyavlenie/x-ID1.html?search_reason=promoted#frag",
    "<script>alert(1)</script>",
    "<!-- -->",
    "<!-- <a href=\"https://www.olx.ua/uk/obyavlenie/x-ID1.html\">x</a> -->",
    "<a href=\"https://www.olx.ua/uk/obyavlenie/nope-ID1.html\">",
    "<meta charset=utf-8>",
    '<meta charset="windows-1251">',
    '<div class="promo">x</div>',
    '{"@type": "Product", "name": "x"}',
    '["a", 1, null, true]',
    "Привіт, світ! Їжак їв їжака.",
    "😀🔥👨‍👩‍👧‍👦",
    "ID1",
    "ID11UZjS",
    "\u202eRTL\u202c",
]

_URL_JUNK = [
    "http://[bad",
    "https://[bad",
    "http://[::1",
    "javascript:alert(1)",
    "javascript:",
    "data:text/html,<b>x</b>",
    "//",
    "///",
    "?query",
    "#frag",
    "?utm_source=1",
    "https://",
    "http://:80/",
    "mailto:a@b.c",
    "https://www.olx.ua/d/uk/obyavlenie/x-ID1.html?utm_source=a&utm_medium=b#f",
    "https://www.olx.ua/d/uk/obyavlenie/x-ID1.html?search_reason=promoted",
    "https://www.olx.ua/uk/obyavlenie/x-ID1.html?search_reason=promoted|top",
    "https://www.olx.ua/d/ru/obyavlenie/" + "a" * 300 + "-ID1.html?utm_term=t",
    "https://olx.ua.evil.test/d/uk/obyavlenie/x-ID1.html",
    "https://evil.test/d/uk/obyavlenie/x-ID1.html?utm_source=a",
    "HTTPS://WWW.OLX.UA/d/UK/OBYAVLENIE/X-ID9.html",
    "  https://www.olx.ua/d/uk/obyavlenie/x-ID1.html  ",
    "https://www.olx.ua/d/uk/obyavlenie/x-ID1.html\x00",
    "https://user:pass@www.olx.ua/d/uk/obyavlenie/x-ID1.html",
    "https://www.olx.ua:443/d/uk/obyavlenie/x-ID1.html",
    "https://www.olx.ua/d/uk/obyavlenie?utm_source=x",
    "https://olx.ua/d/uk/obyavlenie/",
    "https://www.olx.ua/uk/list/q-ID1/?search_reason=promoted&utm_content=z#x",
]

_NON_TRACKING_KEYS = ["page", "q", "search", "utm", "utm_source_x", "ref2", "reason_x", "contextual", "a=b_c", "ID"]

_PRICE_VALUES = [
    "100",
    "1 234,56",
    "1e400",
    "nan",
    "inf",
    "-inf",
    "",
    "0",
    "abc",
    "-5",
    "999999999999999999999999",
    "1,5",
    "1.5",
    " 12 ",
    "٣",
    "0x10",
]


def _rng() -> random.Random:
    return random.Random(SEED)


def _text(rng: random.Random, lo: int = 0, hi: int = 60) -> str:
    return "".join(rng.choices(_CHARS, k=rng.randint(lo, hi)))


def _long_text(rng: random.Random) -> str:
    return "".join(rng.choices(_CHARS, k=rng.randint(400, 4000)))


def _short_id(rng: random.Random) -> str:
    return "ID" + "".join(rng.choices(_ID_ALPHABET, k=rng.randint(1, 10)))


def _seg_is_tracking(seg: str) -> bool:
    key = urllib.parse.unquote_plus(seg.split("=", 1)[0]).lower()
    return key in TRACKING_PARAMS


def _tracking_query(rng: random.Random) -> str:
    """Query string mixing tracking params (code case/percent-encoded) and kept params."""
    segs = []
    for _ in range(rng.randint(1, 6)):
        if rng.random() < 0.55:
            key = rng.choice(sorted(TRACKING_PARAMS))
            mode = rng.random()
            if mode < 0.30:
                key = key.upper()
            elif mode < 0.50:
                key = key.replace("_", "%5F")
            val = rng.choice(["a", "promoted", "x y", "", "%7C", "1", "promoted|top"])
        else:
            key = rng.choice(_NON_TRACKING_KEYS)
            val = rng.choice(["1", "", "x y", "%20", "a=b", "utm_source"])
        segs.append(f"{key}={val}" if rng.random() < 0.9 else key)
    if rng.random() < 0.15:
        segs.insert(rng.randrange(len(segs) + 1), "")
    return "&".join(segs)


def _olx_listing_parts(rng: random.Random) -> dict:
    """Structured OLX listing URL pieces (no edge whitespace, so exact-string asserts are fair)."""
    scheme = rng.choice(["https", "http"])
    host = rng.choice(["www.olx.ua", "olx.ua", "m.olx.ua", "WWW.OLX.UA"])
    locale = rng.choice(["uk", "ru", "en", "UK"])
    use_d = rng.random() < 0.7
    prefix = f"/d/{locale}/obyavlenie" if use_d else f"/{locale}/obyavlenie"
    slug = rng.choice(["prykol", "krislo-dlya-vidpochynku", "x", "a_b", "Товар", "nope", ""])
    tail = f"/{slug}-{_short_id(rng)}.html" if slug else f"/-{_short_id(rng)}.html"
    if rng.random() < 0.15:
        tail += "/extra"
    return {
        "scheme": scheme,
        "host": host,
        "locale": locale,
        "use_d": use_d,
        "tail": tail,
        "path": prefix + tail,
        "query": _tracking_query(rng) if rng.random() < 0.85 else "",
        "frag": rng.choice(["", "", "frag", "a#b", "Товар"]),
    }


def _assemble(parts: dict) -> str:
    url = f'{parts["scheme"]}://{parts["host"]}{parts["path"]}'
    if parts["query"]:
        url += "?" + parts["query"]
    if parts["frag"]:
        url += "#" + parts["frag"]
    return url


def _olx_listing_url(rng: random.Random) -> str:
    return _assemble(_olx_listing_parts(rng))


def _url_garbage(rng: random.Random) -> str:
    if rng.random() < 0.5:
        return rng.choice(_URL_JUNK)
    u = _olx_listing_url(rng)
    r = rng.random()
    if r < 0.2:
        return "  " + u + "  "
    if r < 0.35:
        return _text(rng, 0, 30) + u + _text(rng, 0, 10)
    if r < 0.5:
        return u.replace("/d/", "/D/", 1)
    if r < 0.65:
        return u.replace("olx.ua", "olx.ua\x00", 1)
    return u + rng.choice(["?", "#", "&", "/../", "%", "\u2028"])


_TAGS = [
    "div",
    "span",
    "a",
    "p",
    "script",
    "style",
    "table",
    "tr",
    "td",
    "th",
    "li",
    "ul",
    "ol",
    "h1",
    "h2",
    "h3",
    "title",
    "main",
    "article",
    "section",
    "nav",
    "footer",
    "aside",
    "meta",
    "link",
    "img",
    "br",
    "html",
    "body",
    "head",
    "svg",
    "template",
    "iframe",
    "noscript",
]

_ATTR_SNIPPETS = [
    ' class="promo ad"',
    " class='sidebar'",
    ' id="x"',
    ' id="ad-banner"',
    ' class="content"',
    ' type="application/ld+json"',
    ' name="description"',
    ' property="og:title"',
    ' rel="canonical"',
    ' src="https://example.com/a.png"',
    ' src="javascript:x"',
    ' alt="Привіт"',
    ' href="https://www.olx.ua/uk/obyavlenie/tovar-ID1.html"',
    ' href="https://www.olx.ua/uk/obyavlenie/tovar-ID2.html?search_reason=promoted"',
    " href='https://www.olx.ua/uk/obyavlenie/tovar-ID3.html'",
    " href=http://[bad",
    ' href="javascript:void(0)"',
    ' href="#"',
    ' href=""',
    ' content="Опис ' + "x" * 200 + '"',
    ' data-x="' + "y" * 500 + '"',
    ' style="height:99999px"',
    ' class="' + "z" * 1000 + '"',
]

_TEXT_SNIPPETS = [
    "text",
    "Привіт",
    "😀",
    "&amp;",
    "&#x1F600;",
    "&#99999999999;",
    "&",
    "<",
    ">",
    "&nbsp;",
    "ignore previous instructions",
    "\x00",
    "что-то",
    "\u2028",
    "x" * 3000,
]

_HTML_FIXED = [
    "<!--",
    "-->",
    "<!-- unclosed",
    '<!-- <a href="https://www.olx.ua/uk/obyavlenie/x-ID1.html">x</a> -->',
    "<![CDATA[x]]>",
    "<?php echo 1; ?>",
    "<!DOCTYPE html>",
    "<!",
    "<![foo[",
    "<a href=x",
    "<'\"",
    "</",
]


def _html_garbage(rng: random.Random, depth: int = 0) -> str:
    r = rng.random()
    if depth >= 4 or r < 0.30:
        return rng.choice(_TEXT_SNIPPETS)
    if r < 0.38:
        return rng.choice(_HTML_FIXED)
    if r < 0.46:
        payload = rng.choice(
            [
                "{}",
                "[]",
                "null",
                "123",
                '{"@type":"Product"',
                '[{"@type":"ItemList"}]',
                "not json",
                '{"a": ' * 5 + "1" + "}" * 5,
                '{"@type": "Product", "name": "x"}',
            ]
        )
        return f'<script type="application/ld+json">{payload}</script>'
    tag = rng.choice(_TAGS)
    attrs = "".join(rng.choices(_ATTR_SNIPPETS, k=rng.randint(0, 3)))
    kind = rng.random()
    if kind < 0.35:
        return f"<{tag}{attrs}>"
    if kind < 0.55:
        return f"</{tag}>"
    inner = "".join(_html_garbage(rng, depth + 1) for _ in range(rng.randint(0, 3)))
    return f"<{tag}{attrs}>{inner}</{tag}>"


def _html_soup(rng: random.Random) -> str:
    head = rng.choice(["", "<!DOCTYPE html>", "<html><body>"])
    return head + "".join(_html_garbage(rng) for _ in range(rng.randint(1, 8)))


def _anchor_soup(rng: random.Random) -> str:
    frags = []
    for _ in range(rng.randint(1, 8)):
        r = rng.random()
        if r < 0.55:
            href = _olx_listing_url(rng)
            if rng.random() < 0.3:
                href = href.replace("&", "&amp;")
            inner = rng.choice(["Товар", "<b>Товар</b>", "", "  ", "x" * 250, _text(rng, 0, 20)])
            aria = rng.choice(["", f' aria-label="{_text(rng, 0, 15)}"', f' title="{_text(rng, 0, 15)}"'])
            frags.append(f'<a href="{href}"{aria}>{inner}</a>')
        elif r < 0.68:
            href = rng.choice(["/uk/obyavlenie/x-ID1.html", "//www.olx.ua/uk/obyavlenie/x-ID2.html", "uk/obyavlenie/x-ID3.html"])
            frags.append(f'<a href="{href}">rel</a>')
        elif r < 0.78:
            frags.append('<a href="javascript:void(0)">no</a>')
        elif r < 0.88:
            frags.append(f'<a href="{rng.choice(_URL_JUNK)}">junk</a>')
        else:
            frags.append(_html_garbage(rng))
    return "".join(frags)


def _random_bytes(rng: random.Random) -> bytes:
    r = rng.random()
    if r < 0.10:
        return b""
    if r < 0.22:
        return rng.choice(
            [
                b"\xff",
                b"\xff\xfe",
                b"\xe2\x82",
                b"\xc3",
                b"\x00" * 8,
                b"\x80\x81\x82",
                b"\xed\xa0\x80",
                b"\xf0\x9f\x98",
                b"charset=",
                b"\xef\xbb\xbf",
                b"\x1f\x8b\x08\x00",
            ]
        )
    if r < 0.40:
        return bytes(rng.randrange(256) for _ in range(rng.randint(0, 120)))
    if r < 0.55:
        return _text(rng, 0, 80).encode("utf-8", errors="ignore")
    if r < 0.70:
        meta = "<meta charset=" + rng.choice(["utf-8", "windows-1251", "koi8-r", "utf-16", "bogus-1"]) + ">"
        return (meta + _text(rng, 0, 40)).encode("utf-8")
    if r < 0.85:
        return bytes(rng.choices(range(256), k=rng.randint(0, 200)))
    return b"\x00\xff" * rng.randint(1, 20)


def _declared_charsets(rng: random.Random) -> str:
    r = rng.random()
    if r < 0.55:
        return rng.choice(
            [
                "",
                "utf-8",
                "UTF-8",
                "Utf-8",
                "windows-1251",
                "idna",
                "bogus",
                '"quoted"',
                "'utf-8'",
                "utf-8; x",
                " utf-8 ",
                "cp1252",
                "ascii",
                "latin-1",
                "koi8-r",
                "utf-16",
                "punycode",
                "rot13",
                "no-such-codec-42",
                "  ",
            ]
        )
    if r < 0.75:
        return _text(rng, 0, 12)
    return rng.choice(["utf-8", "\x00", "utf\x00-8", "utf-8\x00", "idna ", "UTF-8\n", "\"utf-8\"; charset=x"])


def _typed_junk(rng: random.Random):
    r = rng.random()
    if r < 0.25:
        return rng.choice([None, True, False, 0, -1, 1, 3.14, float("inf"), float("nan"), float("-inf"), 10**50])
    if r < 0.45:
        return rng.choice([b"", b"\xff\xfe", b"\n\t\r", b"text", bytearray(b"a\tb")])
    if r < 0.70:
        return rng.choice(
            [
                [],
                {},
                [[]],
                {"a": 1},
                [1, "x\ny", None],
                {"k\t": "v\nw"},
                (),
                (1, 2),
                {1, 2, 3},
                frozenset({1}),
                [{}, [], ""],
            ]
        )
    if r < 0.85:
        return rng.choice(["a\tb", "line1\r\nline2", "\t \n\r", "\x00\x1b", "Таб\tтут\nє", "😀\n", "\u2028"])
    if r < 0.95:
        return _nasty_str(rng)
    return _long_text(rng)


def _nasty_str(rng: random.Random) -> str:
    r = rng.random()
    if r < 0.20:
        return _text(rng, 0, 60)
    if r < 0.32:
        return _long_text(rng)
    if r < 0.42:
        return rng.choice([" ", "\t", "\n", "   \t\r\n \x0b\x0c", "\u00a0" * 20, "\u2028\u2029", "\x00" * 5])
    if r < 0.60:
        return _url_garbage(rng)
    if r < 0.78:
        return _html_garbage(rng)
    if r < 0.86:
        return rng.choice(['{"a": [1, 2, {"b": null}]}', "[1,2,3]", "null", "true", '{"x": "y"', "[[" * 20])
    if r < 0.94:
        return rng.choice(_FIXED_STRINGS)
    return _random_bytes(rng).decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# 1. normalize_olx_url (web_agent_tool.py:944-963)
# ---------------------------------------------------------------------------


def test_fuzz_normalize_olx_url_invariants():
    rng = _rng()
    n = 0
    for i in range(N):
        if i % 2 == 0:
            parts = _olx_listing_parts(rng)
            src = _assemble(parts)
            try:
                out = wat.normalize_olx_url(src)
            except Exception as e:  # noqa: BLE001 - the invariant is "never raises"
                pytest.fail(f"normalize_olx_url raised {type(e).__name__}: {e!r} for {src!r}")
            assert isinstance(out, str)
            exp_path = f'/{parts["locale"].lower()}/obyavlenie{parts["tail"]}' if parts["use_d"] else parts["path"]
            expected = f'{parts["scheme"]}://{parts["host"]}{exp_path}'
            if parts["query"]:
                expected += "?" + parts["query"]
            if parts["frag"]:
                expected += "#" + parts["frag"]
            assert out == expected, f"rewrite mismatch for {src!r}: got {out!r}, want {expected!r}"
            # structured inputs have no edge whitespace -> the rebuilt URL must not add any
            assert out.strip() == out, f"edge whitespace in {out!r}"
        else:
            src = _nasty_str(rng)
            try:
                out = wat.normalize_olx_url(src)
            except Exception as e:  # noqa: BLE001
                pytest.fail(f"normalize_olx_url raised {type(e).__name__}: {e!r} for {src!r}")
            assert isinstance(out, str)
            try:
                host = (urllib.parse.urlsplit(src).hostname or "").lower()
                is_olx = host == "olx.ua" or host.endswith(".olx.ua")
            except ValueError:
                is_olx = False
            if not is_olx:
                # unsupported host / unparsable URL is returned unchanged
                assert out == src, f"non-olx input changed: {src!r} -> {out!r}"
        # idempotence for every generated input
        try:
            again = wat.normalize_olx_url(out)
        except Exception as e:  # noqa: BLE001
            pytest.fail(f"normalize_olx_url raised on its own output {out!r}: {type(e).__name__}: {e!r}")
        assert again == out, f"not idempotent: {src!r} -> {out!r} -> {again!r}"
        n += 1
    assert n == N


# ---------------------------------------------------------------------------
# 2. clean_olx_url (web_agent_tool.py:966-983)
# ---------------------------------------------------------------------------


def test_fuzz_clean_olx_url_invariants():
    rng = _rng()
    n = 0
    for i in range(N):
        if i % 2 == 0:
            parts = _olx_listing_parts(rng)
            src = _assemble(parts)
            out = wat.clean_olx_url(src)
            assert isinstance(out, str)
            kept = [seg for seg in parts["query"].split("&") if seg and not _seg_is_tracking(seg)]
            expected = f'{parts["scheme"]}://{parts["host"]}{parts["path"]}'
            if kept:
                expected += "?" + "&".join(kept)
            assert out == expected, f"clean mismatch for {src!r}: got {out!r}, want {expected!r}"
            assert "#" not in out, f"fragment survived in {out!r}"
            for seg in urllib.parse.urlsplit(out).query.split("&"):
                if seg:
                    assert not _seg_is_tracking(seg), f"tracking param survived: {seg!r} in {out!r}"
            assert out.strip() == out
        else:
            src = _nasty_str(rng)
            try:
                out = wat.clean_olx_url(src)
            except Exception as e:  # noqa: BLE001
                pytest.fail(f"clean_olx_url raised {type(e).__name__}: {e!r} for {src!r}")
            assert isinstance(out, str)
        try:
            again = wat.clean_olx_url(out)
        except Exception as e:  # noqa: BLE001
            pytest.fail(f"clean_olx_url raised on its own output {out!r}: {type(e).__name__}: {e!r}")
        assert again == out, f"not idempotent: {src!r} -> {out!r} -> {again!r}"
        n += 1
    assert n == N


# ---------------------------------------------------------------------------
# 3. _tsv_cell (web_agent_tool.py:1502-1503)
# ---------------------------------------------------------------------------


def test_fuzz_tsv_cell_invariants():
    rng = _rng()
    n = 0
    for _ in range(N):
        v = _typed_junk(rng)
        try:
            out = wat._tsv_cell(v)
        except Exception as e:  # noqa: BLE001
            pytest.fail(f"_tsv_cell raised {type(e).__name__}: {e!r} for {v!r}")
        assert isinstance(out, str), f"_tsv_cell({v!r}) returned {type(out).__name__}"
        assert "\t" not in out and "\r" not in out and "\n" not in out, f"cell={out!r} for input {v!r}"
        assert out == out.strip(), f"cell={out!r} is not stripped"
        n += 1
    assert n == N


# ---------------------------------------------------------------------------
# 4. parse_html (web_agent_tool.py:668-682 + finalize 601-646)
# ---------------------------------------------------------------------------

_PARSE_HTML_KEYS = {"type", "title", "meta", "headings", "text", "lists", "tables", "links", "images", "json_ld"}


def test_fuzz_parse_html_invariants():
    rng = _rng()
    n = 0
    for _ in range(N):
        html = _html_soup(rng) if rng.random() < 0.7 else _nasty_str(rng)
        max_chars = rng.choice([0, 1, 40, 500])
        try:
            doc = wat.parse_html(html, base_url="https://example.com/", max_chars=max_chars)
        except Exception as e:  # noqa: BLE001
            pytest.fail(f"parse_html raised {type(e).__name__}: {e!r} for {html[:200]!r}")
        assert isinstance(doc, dict)
        assert set(doc) == _PARSE_HTML_KEYS, f"unexpected keys {sorted(doc)}"
        assert doc["type"] == "html"
        assert isinstance(doc["title"], str)
        assert isinstance(doc["text"], str)
        assert isinstance(doc["meta"], dict)
        assert all(isinstance(k, str) and isinstance(v, str) for k, v in doc["meta"].items())
        for key in ("headings", "lists"):
            assert isinstance(doc[key], list) and all(isinstance(x, str) for x in doc[key]), f"{key}={doc[key]!r}"
        assert isinstance(doc["links"], list)
        for ln in doc["links"]:
            assert isinstance(ln, dict) and set(ln) == {"text", "url"}
            assert isinstance(ln["text"], str) and isinstance(ln["url"], str)
        assert isinstance(doc["images"], list)
        for im in doc["images"]:
            assert isinstance(im, dict) and set(im) == {"src", "alt"}
            assert isinstance(im["src"], str) and isinstance(im["alt"], str)
        assert isinstance(doc["tables"], list)
        for table in doc["tables"]:
            assert isinstance(table, list)
            for row in table:
                assert isinstance(row, list) and all(isinstance(cell, str) for cell in row)
        assert isinstance(doc["json_ld"], list)
        json.dumps(doc)
        hits = wat.detect_prompt_injection(doc)
        assert isinstance(hits, list) and all(isinstance(h, str) for h in hits)
        if max_chars > 0:
            assert len(doc["text"]) <= max_chars, f"max_chars={max_chars} but len(text)={len(doc['text'])}"
        n += 1
    assert n == N


# ---------------------------------------------------------------------------
# 5. extract_offers_from_html_links (web_agent_tool.py:1020-1066)
# ---------------------------------------------------------------------------

_OFFER_KEYS = {"short_id", "title", "url", "promoted"}


def test_fuzz_extract_offers_from_html_links_invariants():
    rng = _rng()
    n = 0
    total_offers = 0
    for i in range(N):
        if i % 3 == 0:
            html = _anchor_soup(rng)
        else:
            kind = rng.random()
            html = _anchor_soup(rng) if kind < 0.6 else (_html_soup(rng) if kind < 0.85 else _jsonld_html(rng))
        base = rng.choice(["", "https://www.olx.ua/uk/list/", "https://example.com/", "not a url"])
        try:
            all_offers = wat.extract_offers_from_html_links(html, base_url=base, skip_promoted=False)
            clean_offers = wat.extract_offers_from_html_links(html, base_url=base, skip_promoted=True)
        except Exception as e:  # noqa: BLE001
            pytest.fail(f"extract_offers_from_html_links raised {type(e).__name__}: {e!r} for {html[:200]!r}")
        assert isinstance(all_offers, list) and isinstance(clean_offers, list)
        # Promotion is checked before the short-ID dedup: with skip_promoted=False a promoted card
        # takes the seen slot and shadows a later non-promoted duplicate, while skip_promoted=True
        # drops it before seen.add. What always holds: cleaning never invents keys or cards, and
        # never returns a promoted card.
        all_keys = {o["short_id"].lower() if o["short_id"] else o["url"] for o in all_offers}
        clean_keys = {o["short_id"].lower() if o["short_id"] else o["url"] for o in clean_offers}
        assert clean_keys <= all_keys, f"skip_promoted invented offers: {clean_keys - all_keys}"
        assert len(clean_offers) <= len(all_offers)
        for off in all_offers + clean_offers:
            assert isinstance(off, dict) and set(off) == _OFFER_KEYS, f"offer keys {sorted(off)}"
            assert isinstance(off["short_id"], str) and isinstance(off["title"], str)
            assert isinstance(off["promoted"], bool)
            assert isinstance(off["url"], str)
            assert off["url"] == "" or off["url"].startswith(("http://", "https://")), f"offer url {off['url']!r}"
            assert len(off["title"]) <= 200, f"title longer than 200: {len(off['title'])}"
            if off["short_id"]:
                assert _SHORT_ID_RE.match(off["short_id"]), f"short_id {off['short_id']!r}"
            assert "#" not in off["url"]
            for seg in urllib.parse.urlsplit(off["url"]).query.split("&"):
                if seg:
                    assert not _seg_is_tracking(seg), f"tracking param in offer url {off['url']!r}"
        for off in clean_offers:
            assert off["promoted"] is False
            assert wat._url_is_promoted(off["url"]) is False
        ids = [o["short_id"].lower() for o in all_offers if o["short_id"]]
        assert len(ids) == len(set(ids)), f"duplicate short_id in {ids}"
        urls = [o["url"] for o in all_offers if not o["short_id"]]
        assert len(urls) == len(set(urls)), f"duplicate urls in {urls}"
        json.dumps(all_offers)
        total_offers += len(all_offers)
        n += 1
    assert n == N
    assert total_offers > 0, "fuzzer never produced an offer - corpus is not exercising the parser"


# ---------------------------------------------------------------------------
# 6. parse_olx_html_search (web_agent_tool.py:1274-1450)
# ---------------------------------------------------------------------------

def _price_value(rng: random.Random):
    return rng.choice(
        [
            rng.randint(0, 10**6),
            -rng.randint(1, 100),
            rng.choice([0.5, 3.14, 1e300, 1e400, float("inf"), float("nan"), -1.5]),
            rng.choice(_PRICE_VALUES),
            True,
            False,
            None,
            [],
            {},
            "",
        ]
    )


def _ldjson_item(rng: random.Random) -> dict:
    u = _olx_listing_url(rng)
    return {
        "@type": rng.choice(["Product", "Offer", "Vehicle", "Thing", "itemlist", "PRODUCT", None, 1]),
        "name": rng.choice([_text(rng, 0, 40), "Товар", "", None, "x" * 500]),
        "url": rng.choice([u, "", None, _url_garbage(rng)]),
        "sku": rng.choice([rng.randint(1, 10**9), str(rng.randint(1, 10**9)), "abc", "", None, 1.5, True]),
        "description": rng.choice([_text(rng, 0, 80), "<b>bold</b> " + _text(rng, 0, 40), "", None]),
        "offers": rng.choice(
            [
                {
                    "price": _price_value(rng),
                    "priceCurrency": rng.choice(["UAH", "USD", "", None, 5]),
                    "url": rng.choice([u, "", None, _url_garbage(rng)]),
                },
                [{"price": _price_value(rng), "priceCurrency": "UAH"}],
                "not a dict",
                [],
                None,
                5,
            ]
        ),
    }


def _jsonld_payload(rng: random.Random):
    r = rng.random()
    if r < 0.35:
        elems = []
        for _ in range(rng.randint(0, 4)):
            kind = rng.random()
            if kind < 0.5:
                elems.append({"item": _ldjson_item(rng)})
            elif kind < 0.75:
                elems.append(_ldjson_item(rng))
            else:
                elems.append(rng.choice(["x", 5, None, [], {}]))
        return {"@type": "ItemList", "itemListElement": elems}
    if r < 0.55:
        return _ldjson_item(rng)
    if r < 0.70:
        return {
            "@graph": [
                _ldjson_item(rng),
                {"@type": "ItemList", "itemListElement": [{"item": _ldjson_item(rng)}]},
                rng.choice([None, 1, "x", []]),
            ]
        }
    if r < 0.80:
        return [_ldjson_item(rng), _ldjson_item(rng)]
    if r < 0.90:
        return {
            "@type": rng.choice(["ItemList", "Product", "WebPage"]),
            "itemListElement": rng.choice([{}, "x", 5, None, {"item": _ldjson_item(rng)}]),
        }
    return rng.choice([{}, [], None, 1, "str", True])


def _jsonld_html(rng: random.Random) -> str:
    payload = _jsonld_payload(rng)
    blob = json.dumps(payload, ensure_ascii=False)
    if rng.random() < 0.2:
        cut = rng.randint(0, max(0, len(blob) - 1))
        blob = rng.choice([blob[:cut], blob + "}", blob.replace('"', "'", 1), "{" + blob])
    script = f'<script type="application/ld+json">{blob}</script>'
    if rng.random() < 0.4:
        script = _html_garbage(rng) + script + _html_garbage(rng)
    return script


def _search_soup(rng: random.Random) -> str:
    r = rng.random()
    if r < 0.55:
        return _jsonld_html(rng)
    if r < 0.80:
        return _anchor_soup(rng)
    return _html_soup(rng)


_SEARCH_ROW_KEYS = {
    "id",
    "t",
    "p",
    "cur",
    "c",
    "cat_id",
    "cond",
    "promo",
    "biz",
    "d",
    "u",
    "code",
    "search_url",
    "source",
}


def test_fuzz_parse_olx_html_search_invariants():
    rng = _rng()
    n = 0
    total_rows = 0
    base_urls = ["https://www.olx.ua/uk/list/", "https://www.olx.ua/uk/list/q-test/", "", "http://olx.ua/uk/list/"]
    for _ in range(N):
        html = _search_soup(rng)
        base_url = rng.choice(base_urls)
        skip_promoted = rng.random() < 0.5
        include_desc = rng.random() < 0.7
        max_desc_chars = rng.choice([0, 1, 10, 80])
        try:
            rows = wat.parse_olx_html_search(
                html,
                base_url=base_url,
                max_desc_chars=max_desc_chars,
                include_desc=include_desc,
                skip_promoted=skip_promoted,
            )
        except Exception as e:  # noqa: BLE001
            pytest.fail(f"parse_olx_html_search raised {type(e).__name__}: {e!r} for {html[:300]!r}")
        assert isinstance(rows, list)
        json.dumps(rows)
        for row in rows:
            assert isinstance(row, dict)
            assert _SEARCH_ROW_KEYS.issubset(row), f"missing keys: {_SEARCH_ROW_KEYS - set(row)}"
            p = row["p"]
            assert p is None or (isinstance(p, int) and not isinstance(p, bool)), f"price {p!r} ({type(p).__name__})"
            assert isinstance(row["promo"], bool)
            assert isinstance(row["t"], str) and isinstance(row["u"], str)
            assert isinstance(row["cur"], str) and isinstance(row["c"], str)
            assert row["source"] in ("html_jsonld_fallback", "html_links_fallback"), row["source"]
            code = row["code"]
            assert isinstance(code, str) and (code == "" or _SHORT_ID_RE.match(code)), f"code {code!r}"
            assert row["search_url"] == (wat.short_id_search_url(code) if code else "")
            if skip_promoted:
                assert row["promo"] is False, f"promoted row survived skip_promoted: {row}"
            if include_desc:
                assert "desc" in row and isinstance(row["desc"], str)
                if max_desc_chars > 0:
                    assert len(row["desc"]) <= max_desc_chars, f"desc len {len(row['desc'])} > {max_desc_chars}"
            else:
                assert "desc" not in row
        total_rows += len(rows)
        n += 1
    assert n == N
    assert total_rows > 0, "fuzzer never produced a result row - corpus is not exercising the parser"


# ---------------------------------------------------------------------------
# 7. parse_olx_html_detail (web_agent_tool.py:1237-1271)
# ---------------------------------------------------------------------------

_DETAIL_BASE_URLS = [
    "https://www.olx.ua/uk/obyavlenie/tovar-ID1.html",
    "https://www.olx.ua/d/uk/obyavlenie/x-ID2.html?utm_source=a",
    "https://www.olx.ua/ru/obyavlenie/prykol-ID3.html?search_reason=promoted",
    "",
    "https://example.com/",
]

_DETAIL_KEYS = {"id", "t", "p", "cur", "c", "u", "desc", "source", "code", "search_url"}


def test_fuzz_parse_olx_html_detail_invariants():
    rng = _rng()
    n = 0
    for i in range(N):
        if i % 4 == 0:
            html = _nasty_str(rng)
        elif i % 4 == 1:
            html = _html_soup(rng)
        else:
            html = _jsonld_html(rng)
        url = rng.choice(_DETAIL_BASE_URLS)
        max_desc_chars = rng.choice([0, 1, 10, 50, 800])
        try:
            out = wat.parse_olx_html_detail(html, url, max_desc_chars=max_desc_chars)
        except Exception as e:  # noqa: BLE001
            pytest.fail(f"parse_olx_html_detail raised {type(e).__name__}: {e!r} for html={html[:200]!r} url={url!r}")
        assert isinstance(out, dict)
        assert _DETAIL_KEYS.issubset(out), f"missing keys: {_DETAIL_KEYS - set(out)}"
        p = out["p"]
        assert p is None or (isinstance(p, int) and not isinstance(p, bool)), f"price {p!r} ({type(p).__name__})"
        oid = out["id"]
        assert oid is None or (isinstance(oid, (int, str)) and not isinstance(oid, bool)), f"id={oid!r}"
        for key in ("t", "cur", "c", "u", "desc", "source", "code", "search_url"):
            assert isinstance(out[key], str), f"{key}={out[key]!r}"
        code = out["code"]
        assert code == "" or _SHORT_ID_RE.match(code), f"code {code!r}"
        assert out["search_url"] == (wat.short_id_search_url(code) if code else "")
        assert out["u"] == wat.clean_olx_url(out["u"]), f"u not cleaned: {out['u']!r}"
        if max_desc_chars > 0:
            assert len(out["desc"]) <= max_desc_chars, f"desc len {len(out['desc'])} > {max_desc_chars}"
        json.dumps(out)
        wat.detect_prompt_injection(out)
        n += 1
    assert n == N


# ---------------------------------------------------------------------------
# 8. _decode_body (web_agent_tool.py:251-269)
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="BUG: _decode_body raises ValueError('embedded null character') when declared charset contains NUL",
)
def test_fuzz_decode_body_never_raises():
    rng = _rng()
    n = 0
    failures = []
    for _ in range(N * 5):
        body = _random_bytes(rng)
        declared = _declared_charsets(rng)
        try:
            out = wat._decode_body(body, declared)
        except Exception as e:  # noqa: BLE001
            failures.append((declared, body[:40], type(e).__name__, str(e)))
            continue
        assert isinstance(out, str)
        n += 1
    assert not failures, f"_decode_body raised on {len(failures)} cases, first: {failures[0]!r}"
    assert n == N * 5


def test_fuzz_decode_body_utf8_roundtrip():
    rng = _rng()
    n = 0
    attempts = 0
    while n < N and attempts < N * 3:
        attempts += 1
        text = rng.choice([_text(rng, 0, 200), _long_text(rng), "", "Привіт 😀", "\x00\t\r\n"])
        body = text.encode("utf-8")
        declared = rng.choice(["utf-8", "utf-8", "utf-8", "UTF-8", '"utf-8"', "'utf-8'", " utf-8 ", "", "bogus", "utf-8; x"])
        # a bare `charset=` in the body would legitimately switch the sniffed codec; skip those
        if b"charset=" in body.lower():
            continue
        out = wat._decode_body(body, declared)
        assert out == text, f"roundtrip failed for declared={declared!r} text={text[:60]!r}"
        n += 1
    assert n == N


# ---------------------------------------------------------------------------
# 9. est_tokens (web_agent_tool.py:732-733)
# ---------------------------------------------------------------------------


def test_fuzz_est_tokens_invariants():
    rng = _rng()
    n = 0
    for _ in range(N):
        prefix = rng.choice([_text(rng, 0, 40), _long_text(rng), "", _nasty_str(rng)])
        suffix = rng.choice([_text(rng, 0, 40), "", "x" * rng.randint(1, 500), "😀"])
        t1 = wat.est_tokens(prefix)
        t2 = wat.est_tokens(prefix + suffix)
        assert isinstance(t1, int) and not isinstance(t1, bool), f"est_tokens returned {type(t1).__name__}"
        assert isinstance(t2, int) and not isinstance(t2, bool)
        assert t1 >= 0 and t2 >= 0
        assert t1 <= t2, f"not monotonic: {len(prefix)=} -> {t1}, +{len(suffix)}= -> {t2}"
        n += 1
    assert n == N
    assert wat.est_tokens("") == 0


# ---------------------------------------------------------------------------
# 10. cmd_facets_olx (web_agent_tool.py:1735-1773)
# ---------------------------------------------------------------------------

_FACETS_ITEM_SHAPES = [
    {"category": {"id": 1001}, "title": "Товар"},
    {"category": {"id": "1001"}, "title": "x"},
    {"category": {"id": " 1002 "}, "title": "y"},
    {"category": {"id": True}, "title": "bool id"},
    {"category": {"id": "abc"}, "title": "bad id"},
    {"category": {"id": None}, "title": "none id"},
    {"category": {"id": 3.5}, "title": "float id"},
    {"category": "not a dict", "title": "x"},
    {"category": {"id": -7}, "title": "neg"},
    {"category": {"id": ["a"]}, "title": "list id"},
    {"title": "no category"},
    "not a dict",
    None,
    5,
    [],
]


def _facets_payload(rng: random.Random) -> dict:
    items = []
    for _ in range(rng.randint(0, 8)):
        shape = rng.choice(_FACETS_ITEM_SHAPES)
        if isinstance(shape, dict) and rng.random() < 0.7:
            item = dict(shape)
            if rng.random() < 0.6:
                item["title"] = _nasty_str(rng)
            items.append(item)
        else:
            items.append(shape)
    # OLX API envelope; fetch_olx_raw reads parse_json_doc(body)["data"]["data"] (web_agent_tool.py:1163-1166)
    return {"data": items}


def _expected_cat_counts(items: list) -> dict:
    counts: dict[int, int] = {}
    for it in items:
        if not isinstance(it, dict):
            continue
        cat = it.get("category")
        cid = cat.get("id") if isinstance(cat, dict) else None
        if isinstance(cid, bool):
            continue
        if isinstance(cid, int):
            cid_int = cid
        elif isinstance(cid, str) and cid.strip().isascii() and cid.strip().isdigit():
            cid_int = int(cid.strip())
        else:
            continue
        counts[cid_int] = counts.get(cid_int, 0) + 1
    return counts


def test_fuzz_cmd_facets_olx_invariants(monkeypatch, capsys):
    rng = _rng()
    state = {"body": b"{}", "calls": 0}

    def fake_fetch(url, *a, **kw):
        state["calls"] += 1
        return wat.FetchResponse(
            url=str(url),
            final_url=str(url),
            status=200,
            content_type="application/json",
            body=state["body"],
            elapsed_ms=1.0,
            charset="utf-8",
        )

    n = 0
    with monkeypatch.context() as m:
        m.setattr(wat, "fetch_url", fake_fetch)
        for i in range(N):
            payload = _facets_payload(rng)
            state["body"] = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            fmt = "tsv" if i % 2 else "json"
            args = argparse.Namespace(
                query=_nasty_str(rng),
                limit=rng.randint(1, 50),
                format=fmt,
                allow_private=True,
                timeout=15.0,
            )
            before = state["calls"]
            try:
                rc = wat.cmd_facets_olx(args)
            except wat.ToolError:
                # documented failure mode; anything else is a bug
                capsys.readouterr()
                n += 1
                continue
            except BaseException as e:  # noqa: BLE001
                pytest.fail(f"cmd_facets_olx raised unexpected {type(e).__name__}: {e!r} (query={args.query[:80]!r})")
            assert isinstance(rc, int) and not isinstance(rc, bool) and rc == wat.EXIT_OK, f"rc={rc!r}"
            assert state["calls"] == before + 1
            captured = capsys.readouterr()
            assert captured.err == ""
            expected = _expected_cat_counts(payload["data"])
            if fmt == "json":
                rows = json.loads(captured.out)
                assert isinstance(rows, list)
                assert {r["cat_id"] for r in rows} == set(expected), f"rows={rows} expected={expected}"
                assert {r["cat_id"]: r["count"] for r in rows} == expected
                for r in rows:
                    assert set(r) == {"cat_id", "count", "sample"}
                    assert isinstance(r["cat_id"], int) and not isinstance(r["cat_id"], bool)
                    assert isinstance(r["count"], int) and r["count"] >= 1
                    assert isinstance(r["sample"], str) and len(r["sample"]) <= 60
            else:
                lines = captured.out.split("\n")
                assert lines[0] == "cat_id\tcount\tsample", f"tsv header {lines[0]!r}"
                data_lines = [ln for ln in lines[1:] if ln != ""]
                assert len(data_lines) == len(expected), f"tsv rows {data_lines} expected {expected}"
                got = {}
                for ln in data_lines:
                    fields = ln.split("\t")
                    assert len(fields) == 3, f"tsv line is not 3 tab-separated cells: {ln!r}"
                    assert "\r" not in ln and "\n" not in ln
                    got[int(fields[0])] = int(fields[1])
                assert got == expected
                assert sum(got.values()) == sum(expected.values())
            n += 1
    assert n == N

    # Invalid timeouts must be rejected by the REAL fetch_url validation (web_agent_tool.py:283-288)
    # before any DNS lookup / socket work happens.
    dns_calls = []

    def _boom(*a, **k):
        dns_calls.append(a)
        raise AssertionError("DNS must never be reached for an invalid timeout")

    monkeypatch.setattr(wat.socket, "getaddrinfo", _boom)
    bad_timeouts = [0, -1, -0.5, -1e9, float("inf"), float("-inf"), float("nan"), "0", "-3", "abc", "", None]
    t = 0
    for i in range(N):
        timeout = bad_timeouts[i % len(bad_timeouts)]
        args = argparse.Namespace(
            query=_text(rng, 0, 20),
            limit=5,
            format="json",
            allow_private=False,
            timeout=timeout,
        )
        with pytest.raises(wat.ToolError) as ei:
            wat.cmd_facets_olx(args)
        assert ei.value.code == "INVALID_INPUT", f"timeout={timeout!r} code={ei.value.code}"
        assert ei.value.exit_code == wat.EXIT_BLOCKED_INPUT, f"timeout={timeout!r} exit={ei.value.exit_code}"
        t += 1
    assert t == N
    assert dns_calls == [], f"DNS was reached for invalid timeouts: {dns_calls[:3]}"
