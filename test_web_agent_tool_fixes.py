# test_web_agent_tool_fixes.py
"""
Регресійні тести на 3 точкові фікси, зроблені після живого тесту OLX:
  1. html_links_fallback (403 + без JSON-LD → витягуємо <a>)
  2. OLX short ID (ID11UZjS) + search_url + чистка tracking-параметрів
  3. Контракт існуючих с'ютів не зламаний

Залежності: conftest (OLXRouter, run_cli, parse_json_output, MODULE_NAME, SEARCH_CMD).
"""
import json

import pytest

from conftest import (
    SEARCH_CMD,
    OLXRouter,
    make_offer,
    parse_json_output,
    run_cli,
)


# ---------------------------------------------------------------------
# Мок HTML (без JSON-LD — саме те, що дає жорсткий 403 OLX)
# ---------------------------------------------------------------------

HTML_ANCHORS_3 = """<html><body>
<a href="https://www.olx.ua/d/uk/obyavlenie/tesla-p40-24gb-ID11UZjS.html">
  Tesla P40 24GB HBM2
</a>
<a href="https://www.olx.ua/d/uk/obyavlenie/tesla-p100-16gb-ID22AbCd.html">
  Tesla P100 16GB
</a>
<a href="https://www.olx.ua/d/uk/obyavlenie/amd-mi50-32gb-ID33EfGh.html">
  AMD Instinct MI50 32GB
</a>
</body></html>"""

HTML_NO_TITLE_TEXT = """<html><body>
<a href="https://www.olx.ua/d/uk/obyavlenie/tesla-p40-24gb-hbm2-ID11UZjS.html"></a>
</body></html>"""

HTML_ARIA_LABEL = """<html><body>
<a href="https://www.olx.ua/d/uk/obyavlenie/foo-ID99XxYy.html"
   aria-label="Tesla P40 з доставкою"></a>
</body></html>"""

HTML_TITLE_ATTR = """<html><body>
<a href="https://www.olx.ua/d/uk/obyavlenie/foo-ID99XxYy.html"
   title="Tesla P100 16GB HBM2"></a>
</body></html>"""

HTML_PROMOTED_PIPE = """<html><body>
<a href="https://www.olx.ua/d/uk/obyavlenie/promoted-p40-ID11UZjS.html?search_reason=search|promoted">
  Promoted P40
</a>
<a href="https://www.olx.ua/d/uk/obyavlenie/regular-p100-ID22AbCd.html">
  Regular P100
</a>
</body></html>"""

HTML_PROMOTED_ENCODED = """<html><body>
<a href="https://www.olx.ua/d/uk/obyavlenie/promoted-p40-ID11UZjS.html?search_reason=search%7Cpromoted">
  Promoted P40
</a>
<a href="https://www.olx.ua/d/uk/obyavlenie/regular-p100-ID22AbCd.html">
  Regular P100
</a>
</body></html>"""

HTML_TRACKING = """<html><body>
<a href="https://www.olx.ua/d/uk/obyavlenie/tesla-p40-ID11UZjS.html?utm_source=google&utm_medium=cpc&ref=abc&fbclid=xyz">
  Tesla P40
</a>
</body></html>"""

HTML_MEANINGFUL_QS = """<html><body>
<a href="https://www.olx.ua/d/uk/obyavlenie/tesla-p40-ID11UZjS.html?page=2&utm_source=x&sort=price">
  Tesla P40
</a>
</body></html>"""


def _fallback_router(html_body):
    """API → 403, HTML-сторінка → html_body."""
    return (OLXRouter()
            .add("/api/", [], status=403)
            .add("olx.ua/", html_fallback=html_body))


# =====================================================================
# FIX 1: html_links_fallback
# =====================================================================

def test_fallback_extracts_titles_from_anchor_text(tool):
    router = _fallback_router(HTML_ANCHORS_3)
    rc, out, _ = run_cli(tool, [SEARCH_CMD, "tesla"], http_side_effect=router)
    assert rc == 0, f"rc={rc}, out={out[:300]}"
    assert "Tesla P40" in out, f"заголовок з <a> не витягнуто:\n{out[:600]}"
    assert "Tesla P100" in out
    assert "MI50" in out
    assert "n/a" not in out.lower(), "лишився 'n/a' — fallback не спрацював"


def test_fallback_title_from_aria_label(tool):
    router = _fallback_router(HTML_ARIA_LABEL)
    rc, out, _ = run_cli(tool, [SEARCH_CMD, "tesla"], http_side_effect=router)
    assert rc == 0
    assert "Tesla P40" in out


def test_fallback_title_from_title_attr(tool):
    router = _fallback_router(HTML_TITLE_ATTR)
    rc, out, _ = run_cli(tool, [SEARCH_CMD, "tesla"], http_side_effect=router)
    assert rc == 0
    assert "Tesla P100" in out


def test_fallback_title_from_slug_when_all_empty(tool):
    router = _fallback_router(HTML_NO_TITLE_TEXT)
    rc, out, _ = run_cli(tool, [SEARCH_CMD, "tesla"], http_side_effect=router)
    assert rc == 0
    low = out.lower()
    assert "p40" in low or "24gb" in low or "hbm2" in low, \
        f"slug не витягнуто:\n{out[:600]}"


def test_fallback_skip_promoted_pipe(tool):
    router = _fallback_router(HTML_PROMOTED_PIPE)
    rc, out, _ = run_cli(
        tool, [SEARCH_CMD, "tesla", "--skip-promoted"],
        http_side_effect=router,
    )
    assert rc == 0
    assert "Promoted P40" not in out, "promoted (pipe) не відфільтровано"
    assert "Regular P100" in out


def test_fallback_skip_promoted_urlencoded(tool):
    router = _fallback_router(HTML_PROMOTED_ENCODED)
    rc, out, _ = run_cli(
        tool, [SEARCH_CMD, "tesla", "--skip-promoted"],
        http_side_effect=router,
    )
    assert rc == 0
    assert "Promoted P40" not in out, "promoted (%7C) не відфільтровано"
    assert "Regular P100" in out


def test_fallback_without_skip_promoted_keeps_promoted(tool):
    router = _fallback_router(HTML_PROMOTED_PIPE)
    rc, out, _ = run_cli(tool, [SEARCH_CMD, "tesla"], http_side_effect=router)
    assert rc == 0
    assert "Promoted P40" in out
    assert "Regular P100" in out


def test_fallback_deduplicates_links(tool):
    dup = """<html><body>
    <a href="https://www.olx.ua/d/uk/obyavlenie/tesla-p40-ID11UZjS.html">Tesla P40 A</a>
    <a href="https://www.olx.ua/d/uk/obyavlenie/tesla-p40-ID11UZjS.html">Tesla P40 B</a>
    </body></html>"""
    router = _fallback_router(dup)
    rc, out, _ = run_cli(tool, [SEARCH_CMD, "tesla"], http_side_effect=router)
    assert rc == 0
    assert out.count("Tesla P40") <= 1, "дублікат з <a>-fallback не прибрано"


# =====================================================================
# FIX 2: OLX short ID + search_url + tracking cleanup
# =====================================================================

def test_short_id_in_tsv_output(tool):
    router = _fallback_router(HTML_ANCHORS_3)
    rc, out, _ = run_cli(tool, [SEARCH_CMD, "tesla"], http_side_effect=router)
    assert rc == 0
    assert "ID11UZjS" in out, f"short ID відсутній у TSV:\n{out[:600]}"
    assert "ID22AbCd" in out


def test_short_id_in_json_output(tool):
    router = _fallback_router(HTML_ANCHORS_3)
    rc, out, _ = run_cli(
        tool, [SEARCH_CMD, "tesla", "--format", "json"],
        http_side_effect=router,
    )
    assert rc == 0
    data = parse_json_output(out)
    assert data is not None
    offers = data if isinstance(data, list) else data.get("results", data.get("offers", []))
    assert offers, "порожній JSON"
    o = offers[0]
    assert "code" in o, f"JSON не має 'code': {list(o.keys())}"
    assert o["code"].startswith("ID"), f"code={o['code']!r}"
    assert "search_url" in o, f"JSON не має 'search_url': {list(o.keys())}"
    assert o["search_url"].startswith("https://www.olx.ua/uk/list/q-")
    assert o["code"] in o["search_url"]


def test_short_id_search_url_exact_format(tool):
    router = _fallback_router(HTML_ANCHORS_3)
    rc, out, _ = run_cli(
        tool, [SEARCH_CMD, "tesla", "--format", "json"],
        http_side_effect=router,
    )
    data = parse_json_output(out)
    offers = data if isinstance(data, list) else data.get("results", data.get("offers", []))
    urls = [o["search_url"] for o in offers if o.get("search_url")]
    assert any("q-ID11UZjS/" in u for u in urls), f"немає q-ID11UZjS: {urls}"


def test_url_tracking_params_cleaned(tool):
    router = _fallback_router(HTML_TRACKING)
    rc, out, _ = run_cli(tool, [SEARCH_CMD, "tesla"], http_side_effect=router)
    assert rc == 0
    for bad in ("utm_source", "utm_medium", "fbclid", "ref=", "search_reason"):
        assert bad not in out, f"tracking '{bad}' не прибрано"
    assert "ID11UZjS" in out


def test_url_meaningful_params_preserved(tool):
    router = _fallback_router(HTML_MEANINGFUL_QS)
    rc, out, _ = run_cli(tool, [SEARCH_CMD, "tesla"], http_side_effect=router)
    assert rc == 0
    assert "utm_source" not in out
    assert "page=2" in out, "значущий параметр page=2 видалено"
    assert "sort=price" in out, "значущий параметр sort=price видалено"


def test_short_id_from_api_offer_url(tool):
    api_offer = make_offer(1, "Tesla P40", 15000)
    api_offer["url"] = (
        "https://www.olx.ua/d/uk/obyavlenie/tesla-p40-24gb-ID99ApiTest.html"
        "?utm_source=x"
    )
    router = OLXRouter().add("tesla", [api_offer])
    rc, out, _ = run_cli(
        tool, [SEARCH_CMD, "tesla", "--format", "json"],
        http_side_effect=router,
    )
    assert rc == 0
    data = parse_json_output(out)
    offers = data if isinstance(data, list) else data.get("results", data.get("offers", []))
    o = offers[0]
    assert o["code"] == "ID99ApiTest"
    assert "utm_source" not in o["u"], "tracking у JSON-URL не прибрано"


# =====================================================================
# FIX 3: КОНТРАКТ — регресії не ламаємо
# =====================================================================

def test_single_query_no_query_column(tool):
    router = OLXRouter().add("a", [make_offer(1, "T1", 100)])
    rc, out, _ = run_cli(tool, [SEARCH_CMD, "a"], http_side_effect=router)
    assert rc == 0
    lines = [ln for ln in out.splitlines() if ln.strip() and "\t" in ln]
    assert lines[0].split("\t")[0] != "query"


def test_multi_query_first_col_is_query(tool):
    router = (OLXRouter()
              .add("a", [make_offer(1, "T1", 100)])
              .add("b", [make_offer(2, "T2", 200)]))
    rc, out, _ = run_cli(tool, [SEARCH_CMD, "a", "b"], http_side_effect=router)
    assert rc == 0
    lines = [ln for ln in out.splitlines() if ln.strip() and "\t" in ln]
    assert lines[0].split("\t")[0] == "query"


def test_dedup_by_id_still_works(tool):
    router = (OLXRouter()
              .add("a", [make_offer(101, "T", 100)])
              .add("b", [make_offer(101, "T", 100)]))
    rc, out, _ = run_cli(tool, [SEARCH_CMD, "a", "b"], http_side_effect=router)
    assert rc == 0
    # id=101 має бути рівно один раз
    assert out.count("101") <= 2, f"id=101 задублений: {out.count('101')} разів"


def test_max_price_still_works(tool):
    api = [
        make_offer(1, "T1", 5000),
        make_offer(2, "T2", 50000),
    ]
    router = OLXRouter().add("t", api)
    rc, out, _ = run_cli(
        tool, [SEARCH_CMD, "t", "--max-price", "10000"],
        http_side_effect=router,
    )
    assert rc == 0
    assert "5000" in out
    assert "50000" not in out


def test_tsv_compact_after_code_column(tool):
    offers = []
    for i in range(1, 21):
        o = make_offer(i, f"Tesla P40 {i}", 15000 + i * 100)
        o["url"] = (
            f"https://www.olx.ua/d/uk/obyavlenie/tesla-p40-{i}-ID{i:02d}UZjS.html"
            f"?utm_source=x&utm_medium=y"
        )
        offers.append(o)
    router = OLXRouter().add("tesla", offers)
    rc, out, _ = run_cli(tool, [SEARCH_CMD, "tesla"], http_side_effect=router)
    assert rc == 0
    assert len(out) < 4000, f"TSV задовгий після code+cleanup: {len(out)} символів"


# ---------------------------------------------------------------------
# Regression (fuzz corpus, 2026-12-30): CPython's parse_marked_section
# raises AssertionError on unknown status keywords (e.g. <![foo[...]]>);
# _CleanHTMLParser must tolerate them without breaking the parse.
# ---------------------------------------------------------------------

def test_marked_section_unknown_keyword_tolerated(tool):
    doc = tool.parse_html("<p>before</p><![foo[ignored]]><p>after</p>", base_url="")
    assert "before" in doc["text"]
    assert "after" in doc["text"]


def test_marked_section_unterminated_does_not_raise(tool):
    doc = tool.parse_html("<p>x</p><![unterminated", base_url="")
    assert "x" in doc["text"]


def test_marked_section_known_families_unchanged(tool):
    # cdata-style sections stay invisible in the text, like the stdlib
    doc = tool.parse_html("<p>a</p><![CDATA[raw]]><p>b</p>", base_url="")
    assert "a" in doc["text"]
    assert "b" in doc["text"]
    assert "raw" not in doc["text"]


def test_marked_section_unknown_keyword_no_leak(tool):
    doc = tool.parse_html("<p>before</p><![foo[ignored]]><p>after</p>", base_url="")
    assert "before" in doc["text"]
    assert "after" in doc["text"]
    assert "foo" not in doc["text"], "section name leaked into text"
    assert "ignored" not in doc["text"], "section payload leaked into text"


def test_marked_section_unterminated_unknown_keyword(tool):
    # unterminated section: stdlib keeps the raw tail as data at EOF, but
    # nothing may raise and the preceding paragraph must survive
    doc = tool.parse_html("<p>x</p><![unterminated", base_url="")
    assert "x" in doc["text"]


def test_marked_section_incomplete_name_at_eof(tool):
    # feed() and close() must both survive a section name that never completes
    parser = tool._CleanHTMLParser(base_url="")
    parser.feed("<p>y</p><![partial")
    parser.close()
    doc = parser.finalize()
    assert "y" in doc["text"]


@pytest.mark.parametrize(
    "html, kept, leaked",
    [
        ("<p>z</p><![!bad]]><p>end</p>", ["z", "end"], ["bad"]),
        ("<p>z2</p><![ 1]]><p>end2</p>", ["z2", "end2"], ["1"]),
    ],
)
def test_marked_section_malformed_name_tokens(tool, html, kept, leaked):
    # stdlib _scan_name raises AssertionError on these tokens; the override
    # tolerates them and skips the section like an unknown keyword.
    doc = tool.parse_html(html, base_url="")
    for token in kept:
        assert token in doc["text"], f"{token!r} lost from text"
    for token in leaked:
        assert token not in doc["text"], f"marker junk {token!r} leaked into text"


def test_marked_section_whitespace_tolerant_terminator(tool):
    # `] ]>` (space between the brackets) terminates like the stdlib `]\s*]\s*>`
    doc = tool.parse_html("<p>w</p><![foo[a ] ]><p>v</p>", base_url="")
    assert "w" in doc["text"]
    assert "v" in doc["text"]
    assert "]" not in doc["text"], "section terminator leaked into text"


def test_marked_section_ms_office_family(tool):
    # `<![if x]>` / `<![endif]>` are consumed via the `]\s*>` terminator;
    # the content between them is ordinary document text (stdlib semantics).
    doc = tool.parse_html("<p>a</p><![if x]>data<![endif]><p>c</p>", base_url="")
    assert "a" in doc["text"]
    assert "data" in doc["text"], "MS Office section content must stay as text"
    assert "c" in doc["text"]
    assert "if x" not in doc["text"], "MS marker leaked into text"
    assert "endif" not in doc["text"], "MS marker leaked into text"


def test_marked_section_known_families_skip_raw(tool):
    for fam in ("cdata", "ignore", "temp", "include", "rcdata"):
        doc = tool.parse_html(f"<p>k</p><![{fam}[raw]]><p>l</p>", base_url="")
        assert "k" in doc["text"], fam
        assert "l" in doc["text"], fam
        assert "raw" not in doc["text"], f"{fam} payload leaked into text"


def test_marked_section_report_zero_skips_unknown_decl(tool):
    class CountingParser(tool._CleanHTMLParser):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.unknown_calls: list[str] = []

        def unknown_decl(self, data):
            self.unknown_calls.append(data)

    raw = "<p>x</p><![foo[raw]]><p>y</p>"
    i = raw.find("<![")
    end = raw.find("]]>") + 3  # index just after the terminator

    quiet = CountingParser(base_url="")
    quiet.rawdata = raw  # white-box: the section is still unconsumed
    assert quiet.parse_marked_section(i, report=0) == end
    assert quiet.unknown_calls == [], "report=0 must not call unknown_decl"

    loud = CountingParser(base_url="")
    loud.rawdata = raw
    assert loud.parse_marked_section(loud.rawdata.find("<![", ), report=1) == end
    assert loud.unknown_calls == ["foo[raw"], "report=1 reports the section head"


def test_marked_section_incremental_feed_across_chunks(tool):
    parser = tool._CleanHTMLParser(base_url="")
    parser.feed("<p>inc</p><![fo")   # name incomplete -> parser waits for more data
    parser.feed("o[x]]><p>tail</p>") # the section now completes and is skipped
    parser.close()
    doc = parser.finalize()
    assert "inc" in doc["text"]
    assert "tail" in doc["text"]
    assert "foo" not in doc["text"], "section name leaked across the chunk boundary"
    assert "x]]" not in doc["text"], "section payload leaked across the chunk boundary"


def test_marked_section_adjacent_sections(tool):
    doc = tool.parse_html("<p>m</p><![a]]><![b]]><p>n</p>", base_url="")
    assert "m" in doc["text"]
    assert "n" in doc["text"]
    assert "]]" not in doc["text"], "adjacent section terminators leaked into text"


def test_marked_section_charrefs_around_section(tool):
    doc = tool.parse_html("<p>a&amp;b</p><![foo[x]]><p>c</p>", base_url="")
    assert "a&b" in doc["text"], "charref conversion must survive marked sections"
    assert "foo" not in doc["text"]


def test_parse_olx_html_detail_with_marked_sections(tool):
    html = (
        "<html><head><title>Pixel</title></head><body>"
        "<![CDATA[cdata secret payload]]>"
        '<a href="https://www.olx.ua/d/uk/obyavlenie/promoted-pixel-ID11UZjS.html?search_reason=search|promoted">Promoted pixel</a>'
        "<![foo[ignored section]]>"
        "<p>Опис товару &#8212; стан відмінний</p>"
        "</body></html>"
    )
    url = "https://www.olx.ua/d/uk/obyavlenie/promoted-pixel-ID11UZjS.html"
    out = tool.parse_olx_html_detail(html, url, max_desc_chars=100)
    assert isinstance(out, dict)
    assert out.get("code") == "ID11UZjS"
    assert "cdata secret payload" not in json.dumps(out, ensure_ascii=False), \
        "CDATA payload leaked into the detail fields"


def test_marked_section_doc_serializable_and_injection_check(tool):
    doc = tool.parse_html("<p>hello world</p><![foo[x]]>", base_url="")
    assert isinstance(json.dumps(doc), str)  # output contract: JSON-serializable
    hits = tool.detect_prompt_injection(doc)
    assert isinstance(hits, list)
    assert hits == [], "a clean doc must not trip the injection detector"
