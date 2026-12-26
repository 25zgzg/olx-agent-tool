<div align="center">

# 🛰️ olx-agent-tool

**Token-efficient OLX.ua & web parser CLIs built for AI agents — Python standard library only.**

![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)
![Dependencies](https://img.shields.io/badge/dependencies-stdlib%20only-2ea043)
![Tests](https://img.shields.io/badge/tests-749%20passed-2ea043)
![Offline](https://img.shields.io/badge/test%20suite-offline%20%C2%B7%20no%20DNS-1f6feb)
![Status](https://img.shields.io/badge/status-active-brightgreen)

</div>

---

## ✨ What's inside

Two standalone CLIs that turn noisy web pages and OLX.ua listings into compact,
machine-parseable output (TSV / JSON) that costs AI agents as few tokens as possible.

| Tool | Purpose |
| --- | --- |
| **`web_agent_tool.py`** | General-purpose web parser: fetch & clean any URL, OLX API + HTML fallback chain (`__PRERENDERED_STATE__` → JSON-LD → anchor links), parallel batch search, SQLite cache, SSRF guard. Independent of any GPU-specific logic. |
| **`olx_agent_tool.py`** | GPU-focused OLX.ua watcher: GPU blacklist/tier classifier, `search` / `detail` / `gpu-watch`, dedup & price-drop tracking. |

## 🚀 Why it's different

- **Zero dependencies** — Python 3.10+ stdlib only; drop the scripts anywhere and run.
- **Token-cheap output** — TSV by default for listings, compact JSON for structured data, with token estimates.
- **Resilient scraping** — retries with backoff on 429/5xx, bot-challenge detection, and a 403 fallback chain: embedded page state (`__PRERENDERED_STATE__`) → HTML JSON-LD → anchor links.
- **Agent-safe** — blocks private/local addresses (SSRF), flags prompt-injection hints, strips scripts/styles/ads.
- **Offline test suite** — 749 tests; HTTP is mocked (or hits a local `ThreadingHTTPServer` fixture), DNS and `time.sleep` are patched.

## ⚡ Quick start

```bash
# any URL → clean compact content
python web_agent_tool.py fetch https://example.com --format json

# OLX search: one or many queries, parallel workers, cross-query dedup
python web_agent_tool.py search-olx "tesla p40" "rtx 3090" --max-price 20000 --format tsv

# ultra-compact output (no descriptions) and price/category statistics only
python web_agent_tool.py search-olx "tesla p40" --no-desc
python web_agent_tool.py search-olx "tesla p40" "rtx 3090" --stats-only --format json

# paginated search: 3 pages per query, delay between pages, metadata (total_available/fetched/pages_fetched)
python web_agent_tool.py search-olx "rtx 3090" --pages 3 --delay 1.0 --stats-only --format json

# batch input from stdin / JSON array, with SQLite dedup cache
printf 'p40\np100\n' | python web_agent_tool.py search-olx - --db olx.db --only-new

# single listing, category facets, cache maintenance
python web_agent_tool.py detail-olx 123456789 --max-chars 500
python web_agent_tool.py facets-olx "tesla p40"
python web_agent_tool.py cache-purge --cache-db olx.db

# GPU watchlist (old GPU-specific tool)
python olx_agent_tool.py search "rtx 3090" --max-price 20000
python olx_agent_tool.py detail 123456789
python olx_agent_tool.py gpu-watch --tier T1 --delay 0 --db olx_cache.db
```

### `search-olx` output

Single query → `id  price  cat  st  city  title  url  code  desc` (TSV).
Multiple queries → an extra leading `query` column; rows are deduplicated by offer id.

Descriptions are included by default (full text, no truncation); pass `--no-desc` to omit the `desc` key/column, or `--desc-chars N` to cap them (`0` = unlimited, the default).

`code` is the OLX short ID from the listing URL (`-ID11UZjS.html` → `ID11UZjS`, empty when absent); JSON rows keep the compact `u` key (unchanged contract, now tracking-cleaned) and add `code` and `search_url` (`https://www.olx.ua/uk/list/q-<code>/`, empty when no short ID). Offer URLs are cleaned of tracking params (`utm_*`, `search_reason`, `ref`, `fbclid`, `gclid`, …) while meaningful params (`page`, `sort`, …) are preserved. In TSV, rows without any price data (`html_links_fallback`) get an empty price cell instead of `n/a`. When the HTML fallback has no JSON-LD, anchor-link rows take titles from link text, then `aria-label`, `title`, URL slug, short ID; `--skip-promoted` drops links whose URL carries `search_reason=search|promoted` / `search_reason=promoted`.

When the API is blocked (HTTP 403, or a CAPTCHA/bot challenge on 429/503), `search-olx` falls back to the search HTML page in this order: `window.__PRERENDERED_STATE__` → JSON-LD → anchor links. Real OLX pages embed the listing payload as `window.__PRERENDERED_STATE__`; rows parsed from it get `source="html_prerendered_state"` and carry real price/currency, city, condition, category and promotion data (relative URLs resolved, non-http(s) links and duplicate ids/urls dropped), so `--max-price`/`--min-price`/`--stats-only`/`--summary` work on the fallback path too. JSON-LD rows are `source="html_jsonld_fallback"`, anchor-link rows `html_links_fallback`.

Diagnostics never pollute stdout: when an anchor-link fallback happened and/or some queries failed, `search-olx` prints ONE JSON line to stderr — `{"warnings": [...], "errors": [...]}` (empty keys omitted) — while stdout stays pure TSV/JSON. `search-olx --help` documents the fallback chain and the `source` values.

`--stats-only` replaces listings with price/category statistics (`count`, `priced`, `cur`, `min`, `max`, `avg`, `median`, `mid_range`/`p25-p75`, `cats`). When no offers carry a price (`priced == 0`), only `count`, `priced`, `cur` and `cats` are present — `min`/`max`/`avg`/`median`/`mid_range` are omitted. Multi-query JSON returns `{"total": ..., "by_query": {query: stats}}`; multi-query `--format tsv --stats-only` prints only the `total` line.

`--summary` prints the same statistics plus `top`: up to `--summary-top` (default `5`; `0` = none; negative = usage error; only with `--summary`) cheapest priced offers in the selected `--currency` sorted by price, each `{"id", "t", "p", "cur", "c", "u", "code"}`. It wins over `--stats-only` when both are passed and respects the same filters/dedup pipeline. Batch JSON returns `{"total": ..., "by_query": {query: summary}}`; TSV stays one line and appends ` top=<id>:<price>:<title>;<id>:<price>:<title>` (empty after `top=` when there are no priced offers; `:` and `;` inside titles are replaced with spaces so the `;`-joined entries stay parseable).

### `search-olx` pagination

`--pages N` (default `1`; ASCII digits ≥ 1, otherwise JSON `INVALID_INPUT`, exit 2) walks several result pages per query; `--max-pages N` (default `10`) is a hard ceiling — a larger `--pages` is clamped and reported as a warning in the single stderr diagnostics line (`--pages X clamped to --max-pages Y`). `--delay` now also sleeps between pages of the same query (never before page 1 or after the last page).

- **API path** steps `offset` by the per-page limit clamped to 1..50, dedups offer ids across pages, and stops early on an empty page, zero new ids, or once `offset + limit` reaches the API's `metadata.total_elements` (`metadata.total` is ignored: page-scoped/unverified).
- **HTML fallback**: pages `p > 1` request `?page=p` (the page-1 URL stays byte-identical to before); `search[order]=<sort>` and `currency=<cur>` are added only when `--sort`/`--currency` differ from the defaults (`created_at:desc` / `UAH`); `--offset` is ignored on the fallback; total rows are capped at `--limit * --pages` after collecting; early stop on an empty page, zero new ids, `page_no >= totalPages`, or the cap. Duplicates are dropped by id, and an organic copy replaces a promoted copy of the same id seen on an earlier page. `--category-id` is filtered locally (rows without `cat_id`, i.e. JSON-LD/anchor rows, are kept) because live OLX HTML answers `?category_id=` and `?search[category_id]=` with HTTP 404.
- **Failures**: a failed page 1 behaves as before (403/bot challenge → HTML fallback, anything else raises); a failure on page ≥ 2 keeps the rows already collected, adds the warning `pagination stopped at page N: <CODE>` to the stderr diagnostics line, and still reports metadata (`pages_fetched` counts successful requests only).

Pagination metadata (`--stats-only` / `--summary`): JSON gains `total_available` (int|null — the API's `total_elements`, summed across queries, null when no query reported one; on the HTML fallback it is the unfiltered `listing.listing.totalElements`), `fetched` (rows collected for the query before the CLI-level price/regex/promote/only-new filters, so it can exceed `count`) and `pages_fetched` (int). The keys are on the single-query object and on both `total` and every `by_query[q]` entry (key sets always equal); a failed query reports `0`/`0`/`null`. TSV stats/summary inserts ` total_available=<N|n/a> fetched=<N> pages_fetched=<N>` after `cats={...}` and before ` top=`. The keys appear only when effective `--pages > 1` or some query has a known `total_available`, so single-page output stays byte-identical. Listing-mode stdout is unchanged; the single stderr JSON line gains an aggregated `pagination: {total_available, fetched, pages_fetched}` key only when effective `--pages > 1`. The whole behaviour is described in `search-olx --help`.

### `fetch` output and limits

HTML output keeps at most `--links-limit` links (default `30`) and `--images-limit` images (default `10`); `0` = unlimited. Negative values are a usage error (JSON `INVALID_INPUT`, exit 2). `--drop-jsonld` empties `json_ld` (the key stays as `[]`). The same limits apply to cached responses, and `metrics.out_bytes`/`out_est_tokens` reflect the trimmed doc; JSON/XML docs are untouched. Example: `python web_agent_tool.py fetch https://example.com --links-limit 10 --images-limit 0 --drop-jsonld`.

`fetch` accepts several URLs (`fetch URL1 URL2`). One URL behaves as before (JSON object, or the `title`/`url`/`text` TSV block). Several URLs: JSON returns `{"results": [...], "errors": [...]}`; `--format tsv` prints `url  status  title  text` with one row per input URL in input order (failed rows carry the error code in `status` and empty title/text), errors are also printed as `{"errors": [...]}` on stderr, and the exit code is 1 only if every URL failed. A single `-` still reads the URL list from stdin; `-` among several arguments is treated as a literal URL.

## 🧩 Architecture

```
                 ┌──────────────────────────────┐
  agent / CLI ──▶│          web_agent_tool.py   │
                 │  fetch · search-olx ·        │
                 │  facets-olx · detail-olx ·    │
                 │  cache-purge                 │
                 └───────┬──────────────┬───────┘
                         │              │
              ┌──────────▼─────┐  ┌─────▼──────────┐
              │  HTTP layer    │  │  SQLite cache  │
              │  SSRF guard    │  │  dedup / TTL   │
              │  retry+backoff │  │  last_price    │
              └──────────┬─────┘  └────────────────┘
                         │ 403 → page state → JSON-LD → links
                         ▼
                   OLX.ua API / HTML

                 ┌──────────────────────────────┐
  agent / CLI ──▶│          olx_agent_tool.py   │
                 │  search · detail · gpu-watch │
                 │  GPU blacklist + tier T1/T2  │
                 └──────────────────────────────┘
```

## 🦀 Rust MCP server (`rust_mcp/`)
A low-memory **stdio MCP server** (JSON-RPC 2.0, protocol `2024-11-05`) exposing two tools —
`olx_search` and `olx_detail` — as a Rust port of the OLX search/detail logic from
`web_agent_tool.py`, built for running under a local model. Minimal deps
(`ureq` 2, `serde_json`, `url`, `urlencoding`); release binary ~1.8 MB with
`opt-level="z"` / LTO / strip. Measured Max RSS: idle 2.8 MB, search 4.8 MB,
detail 7.7 MB (target ≤ ~15 MB).
```bash
cd rust_mcp && cargo build --release   # → target/release/olx-mcp
cd rust_mcp && cargo test              # 47 passed (offline fixtures, no network)
```
Tool arguments, return shapes, MCP client configuration and honest limitations:
[`rust_mcp/README.md`](rust_mcp/README.md).

## 🗂️ Repository layout

```
web_agent_tool.py            universal web/OLX parser CLI
olx_agent_tool.py            GPU-focused OLX watcher CLI
test_web_agent_tool.py       240 tests: HTTP layer, parsing, OLX, CLI
test_olx_agent_tool.py       122 tests: parser, filters, dedup, CLI
test_web_agent_tool_batch.py  48 tests: batch search, parallelism, dedup
test_web_agent_tool_extra.py 181 tests: edge cases + regression tests for the audit/review bug fixes
test_web_agent_tool_http.py   41 tests: real local HTTP server + subprocess CLI (redirects, retries, exit codes)
test_web_agent_tool_fuzz.py   11 tests: deterministic stdlib fuzzer for parser helpers
test_web_agent_tool_fixes.py  19 tests: fallback anchor titles, short ID/code, URL cleanup, TSV contract
tests/test_web_agent_tool_prerendered.py  87 tests: `__PRERENDERED_STATE__` fallback, single-line stderr diagnostics, `--pages`/`--max-pages` pagination
tests/fixtures/              olx_search_state.html, olx_search_links_only.html
conftest.py                  shared fixtures & offline HTTP/DNS mocks (params-shaped make_offer, URL-fragment OLXRouter routes)
pytest.ini                   pytest config: whitelists the eight suites above
legacy/                      old draft `test_olx_agent_tool (2).py`, kept but not collected (outside the whitelist)
run_tests.sh / run_tests.ps1 convenience test runners (`-Quick` = 22 smoke tests)
test_plan.md                 test plan & coverage map
STATUS.md                    handoff: current state, next steps, repo snapshot
test.md                      original task notes / checklist
rust_mcp/                    Rust MCP server (olx-mcp): stdio JSON-RPC 2.0, tools olx_search / olx_detail
```

## 🧪 Tests

```bash
python -m pytest -q                                         # 749 passed (all eight suites)
python -m pytest test_web_agent_tool.py -q                  # 240 passed
python -m pytest test_olx_agent_tool.py -q                  # 122 passed
python -m pytest test_web_agent_tool_batch.py -q            # 48 passed
python -m pytest test_web_agent_tool_extra.py -q            # 181 passed
python -m pytest test_web_agent_tool_fixes.py -q            # 19 passed
python -m pytest test_web_agent_tool_http.py -q             # 41 passed
python -m pytest test_web_agent_tool_fuzz.py -q             # 11 passed
python -m pytest tests/test_web_agent_tool_prerendered.py -q # 87 passed
```

All 749 tests run **offline** — real sockets only go to a local `ThreadingHTTPServer`
fixture; DNS, `urllib.request.urlopen` and `time.sleep` are patched. No `xfail` markers left.

> `pytest.ini` whitelists exactly these eight files, so bare `pytest` collects them and
> skips the old `test_olx_agent_tool (2).py` draft, which now lives in `legacy/`.

## 🛡️ Safety notes

- `fetch_url` resolves hostnames and refuses private/loopback/link-local targets before any request.
- Redirects are re-validated; credentials embedded in URLs are rejected.
- HTML extraction drops `script`/`style`/`noscript`/`iframe` and ad/chrome blocks; injection hints are reported.
- Runtime never shells out, never evaluates code, and never installs packages.

## 🗺️ Roadmap

- [x] Core parser hardening + full offline test suites
- [x] Unified batch `search-olx` with `--db` / `--timeout` / JSON-LD fallback
- [x] `search-olx` pagination (`--pages` / `--max-pages`) with `total_available` / `fetched` / `pages_fetched` metadata
- [x] Private GitHub repository (`25zgzg/olx-agent-tool`)
- [ ] Approve TZ → create `PLAN.md`
- [ ] Port to Rust — stage 1 done: `rust_mcp/olx-mcp` stdio MCP server (tools `olx_search` / `olx_detail`)

## 📄 Docs

- [`STATUS.md`](STATUS.md) — what was done, what's next, repo snapshot
- [`rust_mcp/README.md`](rust_mcp/README.md) — Rust MCP server: build, run, tools, tests, measured RSS, MCP config
- [`test_plan.md`](test_plan.md) — test categories and contracts
- `tz.md` — draft TZ (local, outside the repo)
