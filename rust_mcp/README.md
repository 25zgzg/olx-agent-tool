# olx-mcp — low-memory Rust MCP server for OLX.ua

A stdio JSON-RPC 2.0 server (MCP protocol `2024-11-05`) exposing two tools:
`olx_search` and `olx_detail`. It is a Rust port of the OLX search/detail logic
in the parent project's `web_agent_tool.py`, built to run under a local model
with a small memory footprint.

- **Binary:** `target/release/olx-mcp` (~1.8 MB, stripped)
- **Deps:** `ureq` 2 (json), `serde_json`, `url`, `urlencoding` — nothing else
- **Release profile:** `strip = true`, `opt-level = "z"`, `lto = true`,
  `codegen-units = 1`, `panic = "abort"`
- **No runtime installs, no shelling out, no code eval.** Diagnostics go to
  stderr only; stdout carries JSON-RPC lines exclusively.

## Build

```bash
cd rust_mcp
cargo build --release          # → target/release/olx-mcp
```

## Run

The server speaks newline-delimited JSON-RPC 2.0 over stdio. A one-line banner
is printed to **stderr** on startup; stdout is reserved for responses.

```bash
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"cli","version":"0.1"}}}' \
  '{"jsonrpc":"2.0","method":"notifications/initialized"}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"olx_search","arguments":{"query":"i7-3632qm","limit":5}}}' \
  | ./target/release/olx-mcp
```

Supported methods: `initialize`, `notifications/initialized` (notification, no
response), `ping`, `tools/list`, `tools/call`. Invalid JSON yields a
JSON-RPC error response (`-32700`), never a crash; unknown methods yield
`-32601`. Tool execution failures are reported as MCP results with
`isError: true` carrying a `{code, message, status?}` JSON payload.

## Tools

### `olx_search`

Search OLX.ua listings by keyword. Primary path is the JSON API
`https://www.olx.ua/api/v1/offers/?query=…&limit=…&offset=…&currency=UAH&sort_by=…`;
on API failure it falls back to HTML search (`__PRERENDERED_STATE__` →
JSON-LD → anchor links).

| Argument | Type | Range | Default | Notes |
|---|---|---|---|---|
| `query` | string | — | — | **required**, must be non-empty |
| `limit` | integer | 1..50 | 20 | offers per page (clamped) |
| `pages` | integer | 1..10 | 1 | pages to fetch (clamped) |
| `min_price` | integer | ≥0 | — | lower price bound (UAH) |
| `max_price` | integer | ≥0 | — | upper price bound (UAH) |
| `category_id` | integer | — | — | OLX category filter |
| `sort` | string | — | `created_at:desc` | e.g. `price:asc` |
| `skip_promoted` | boolean | — | false | drop promoted offers |

Returns:

```json
{
  "total_available": 28,
  "fetched": 5,
  "pages_fetched": 1,
  "items": [
    {"id": 944804667, "title": "…", "price": 5999, "currency": "UAH",
     "city": "Дніпро", "date": "2026-12-25", "url": "…"}
  ]
}
```

`total_available` is `null` when the API did not report `metadata.total_elements`.
Search items never carry descriptions (matches the Python `--no-desc` behaviour).

### `olx_detail`

Fetch one offer's details. Provide the listing **URL and/or the offer id**
(at least one). URLs are validated: only `http`/`https` on `olx.ua` or
`*.olx.ua` are accepted; anything else is rejected. Fetch strategy: offer API
first, then listing HTML with JSON-LD / `__PRERENDERED_STATE__` extraction.

| Argument | Type | Range | Notes |
|---|---|---|---|
| `url` | string | — | OLX listing URL |
| `id` | integer | ≥1 | numeric offer id |

Returns `{id, title, price, currency, city, date, url, description}` with real
values from the page — no placeholders. `description` is truncated to 800
characters (matches the Python `detail-olx` default `--max-chars`).

## Tests

```bash
cargo test        # 47 passed, 0 failed
```

All tests use inline fixtures and call the pure parsing functions only — no
network access. Fixture names and coverage live in `src/olx_tests.rs` plus
inline `#[cfg(test)]` modules in `src/html.rs`, `src/urls.rs`, `src/rpc.rs`.

## Measured footprint (live, 2026-12-25)

`/usr/bin/time -v` over a stdio session (initialize + tools/call):

| Scenario | Max RSS | Elapsed |
|---|---|---|
| idle (startup only) | 2.8 MB | ~0.00 s |
| `olx_search` "i7-3632qm" limit 5 | 4.8 MB | 0.33 s |
| `olx_detail` (real listing URL) | 7.7 MB | 0.82 s |

All well under the ~15 MB target. The peak is dominated by the large
pre-rendered OLX HTML body held transiently during fallback parsing.

## MCP client configuration

```json
{
  "mcp": {
    "servers": {
      "olx": {
        "type": "local",
        "command": ["/ABS/PATH/TO/olx_agent_tool_local/rust_mcp/target/release/olx-mcp"],
        "timeout": { "startup": 30000, "catalog": 60000 }
      }
    }
  }
}
```

## Known limitations (honest port notes)

- **Detail `date` is usually empty.** The offer detail API endpoint answers
  HTTP 403 to plain clients, so the tool falls back to listing HTML, which does
  not carry a publication date. The Python `detail-olx` behaves the same way
  (its output has no date key). Search results do carry dates.
- **Synthetic ids in the anchor-only fallback tier.** When a page exposes only
  bare anchor links, ids are derived with FNV-1a over the URL (Python uses
  md5 there). They are stable within a run but differ from Python's values.
- **Bot-block detection is status-driven.** On HTTP 403 the server switches to
  the HTML fallback; Python additionally inspects body signatures.
- **Entity unescaping runs once** per text run (Python unescapes twice; only
  double-escaped entities would differ, which does not occur on OLX pages).
- **No descriptions in `olx_search`** — by design, to keep responses compact.

## API shape note

The live OLX search API returns a **flat** body:
`{"data": [<items>], "metadata": {...}, "links": {...}}` — `metadata` and the
items array are top-level siblings, and items carry no top-level `price`
(price lives inside the `params` list). The Python CLI only sees this shape
because its `parse_json_doc` wraps the body in an envelope that
`fetch_olx_raw` then unwraps. This server reads the body directly and parses
the flat shape (`parse_api_page`), with the nested form handled defensively.