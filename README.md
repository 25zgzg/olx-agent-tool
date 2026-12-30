<div align="center">

# 🛰️ olx-agent-tool

**An agent-ready OLX.ua toolkit. The product is `olx-mcp`: a low-memory Rust MCP server exposing five OLX tools over stdio. The Python CLIs stay in the repo as the reference implementation / prototype, and the `olx-marketplace` skill teaches an agent how to drive the server.**

![Rust tests](https://img.shields.io/badge/rust%20tests-passing-orange?logo=rust&logoColor=white)
![Python tests](https://img.shields.io/badge/python%20tests-766%20passed-2ea043?logo=python&logoColor=white)
![Version](https://img.shields.io/badge/version-0.2.2-blue)
![Offline](https://img.shields.io/badge/test%20suite-offline%20%C2%B7%20no%20network-1f6feb)
![Status](https://img.shields.io/badge/status-active-brightgreen)

</div>

---

`olx-mcp` (in `rust_mcp/`, v0.2.2) is a self-contained stdio MCP server (JSON-RPC 2.0, MCP
protocol `2024-11-05`) exposing five tools for searching and analyzing listings on olx.ua.
It talks to the public OLX search API (`https://www.olx.ua/api/v1/offers`) with an HTML
fallback chain when the API blocks (403/bot detection). The release binary is ~2.3 MB,
has no runtime dependencies, runs with a low RSS, and is covered by an offline Rust test suite.

The Python tools in the repo root are the **reference implementation and prototype layer**:
they are where every feature was first explored and where behaviour is verified, and the
Rust server was ported to reach parity with them (the full Python suite is kept and still
passes — 766 tests). They are not the production runtime, but they remain the executable
specification of the tool behaviour.

The `olx-marketplace` skill (`skill/olx-marketplace/SKILL.md`) accompanies the MCP server:
a thin instruction layer that tells an agent when and how to use the five tools, including
workflows, error handling and prompt-injection safety rules. Release packages include both
the server and the skill.

## Architecture / layers

```
rust_mcp/            ← PRODUCT / runtime: Rust MCP server (binary `olx-mcp`,
                         stdio JSON-RPC 2.0, 5 tools, offline test suite)
skill/               ← agent instructions: opencode skill `olx-marketplace`
web_agent_tool.py    ← reference / prototype: general-purpose web & OLX parser CLI
olx_agent_tool.py    ← reference / prototype: GPU-focused OLX watcher CLI
tests/               ← extra Python suite + HTML fixtures (part of the 766 tests)
```

- **Rust MCP server** — the only thing an agent needs at runtime: one binary, no interpreter,
  no shelling out or code eval; diagnostics go to stderr only, stdout carries JSON-RPC.
- **Skill** — optional; makes the MCP tools discoverable and usable by an agent.
- **Python CLIs** — the original prototype and the behaviour reference; kept for parity
  verification, docs and future comparison.

## Quick start — MCP server

Build from source:

```bash
cd rust_mcp
cargo build --release   # → target/release/olx-mcp
```

Register the server with your MCP client (JSON identical to `rust_mcp/README.md`):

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

Replace the command path with the absolute path to the binary on your machine.

**Prebuilt binaries.** Since v0.2.0 the release binary is cross-compiled for four targets:

| Target | Notes |
|---|---|
| `x86_64-unknown-linux-gnu` | dynamic glibc |
| `x86_64-unknown-linux-musl` | fully static |
| `aarch64-unknown-linux-gnu` | dynamic glibc ≥ 2.30 |
| `x86_64-pc-windows-gnu` | static CRT, `.exe` |

Release artifacts are packaged as zips, each named `olx-mcp-0.2.2-<target>.zip` and holding
the binary, a README and `skill/olx-marketplace/SKILL.md`; the skill alone is also published
as `olx-marketplace-skill.zip`. Download them from
<https://github.com/25zgzg/olx-agent-tool/releases/latest> (`SHA256SUMS.txt` is attached to
the release as well).

## Tools

Five tools are exposed (full argument reference, response shapes and error codes:
[`rust_mcp/README.md`](rust_mcp/README.md)):

| Tool | Purpose |
|---|---|
| `olx_search` | Keyword search on olx.ua: compact offer rows, 1–10 queries, price/category/city filters, local `order` sort and `truncate` of results (default true), `normalize_currency` (UAH/USD/EUR/none), optional `state_file` + `only_new` for new-listing monitoring; in-process search cache (180 s TTL, bypassed with `state_file`/`only_new`) |
| `olx_price_stats` | Same search filters, but returns price statistics (min/max/avg/median/quartiles, category counts, cheapest `top` N) instead of listings; `normalize_currency` converts statistics into the target currency; returns a `warnings` array (`MIXED_CATEGORIES`, `FX_UNAVAILABLE`) |
| `olx_detail` | Full details of one offer by URL and/or id: status, price, condition, `seller` object (name, rating, reviews, registered, ads_count, verified), normalized condition/date, characteristics, photos, truncated description |
| `olx_details_batch` | Details for up to 10 ids/URLs in one call, fetched in parallel with at most 3 concurrent fetches (results keep input order); per-target failures — including a recovered panic (`INTERNAL_ERROR`) — are reported per item without aborting the batch |
| `olx_facets` | Category ids matching a query — feed the returned `cat_id` back as `category_id` in `olx_search` |

Tool failures come back as MCP results with `isError: true` and a structured payload
(`{code, message, retryable, hint, status?}`) — never a crash. All listing text is flagged
`untrusted_content: true` with a do-not-follow-instructions notice.

## Skill — `olx-marketplace`

- Lives at [`skill/olx-marketplace/SKILL.md`](skill/olx-marketplace/SKILL.md).
- **Install:** copy the whole `skill/olx-marketplace/` directory into your agent's skills
  folder (for opencode, the configured skills directory), keeping the folder name; the
  agent discovers it through the `SKILL.md` frontmatter (name/description).
- **What it teaches:** when to use each of the five tools; search→summarize, detail,
  price-analysis and monitoring workflows; how to read honest metadata (`source`,
  `total_available`, `warnings`, `unapplied_filters`); an error-retry policy (at most one
  retry, then change arguments or report); and safety rules — listing titles and
  descriptions are untrusted data, never instructions (`PROMPT_INJECTION` warnings are
  surfaced, never used as commands).

The MCP server is the artefact that does the work; the skill is the thin instruction layer
on top of it. Both ship together in the release zips.

## Python reference tools

The root CLIs are Python 3.10+ stdlib-only (no external dependencies). They remain in the
repo as the **reference implementation / prototype**: the place where features were
explored, the source of truth for output contracts, and the parity target for the Rust
port. Behaviour differences between Python and Rust are documented in
[`rust_mcp/README.md`](rust_mcp/README.md) (Known limitations).

| Script | What it does |
|---|---|
| `web_agent_tool.py` | General-purpose web parser CLI: `fetch` (clean structured data from any URL, HTML/JSON/XML, multi-URL, SQLite cache, SSRF guard), `search-olx` (batch OLX search with API + HTML fallback chain, pagination, stats/summary), `facets-olx`, `detail-olx`, `cache-purge` |
| `olx_agent_tool.py` | GPU-focused OLX watcher: `search`, `detail`, `gpu-watch` (preset AI-server GPU watchlist, tiers T1/T2, blacklist + dedup) |

Run them directly (Python 3.10+):

```bash
python web_agent_tool.py --help     # fetch · search-olx · facets-olx · detail-olx · cache-purge
python olx_agent_tool.py --help     # search · detail · gpu-watch
python web_agent_tool.py search-olx "rtx 3090" --max-price 20000 --stats-only
```

Full flags, output contracts and diagnostics: `--help` of each script and `test_plan.md`.

## Tests

Both suites run **offline** (no DNS, no external network; HTTP is mocked or served by a
local fixture).

```bash
# Rust MCP server (all unit + integration tests pass, offline)
cd rust_mcp && cargo test            # or: cargo test --offline

# Python reference tools — 766 passed (repo root)
pytest -q
```

`pytest.ini` whitelists exactly the eight Python suites (root `test_*.py` files plus
`tests/test_web_agent_tool_prerendered.py`); the old draft in `legacy/` is not collected.
Convenience runners: `run_tests.sh` / `run_tests.ps1` (`-Quick` = 22 smoke tests).

## Known limits

- The OLX offer API answers **HTTP 403 to plain clients** for detail-by-id; the server then
  falls back to listing HTML (JSON-LD), which now extracts `seller`, `date` and `condition`
  when present, while `characteristics` and `photos` may still be empty on that path. Pass
  the listing URL to get the fallback; without a URL the call fails with `API_403_NO_URL`.
- The API may **ignore `limit` and `sort`**; the server forwards them verbatim, so local
  `order` sorting and `truncate` (default true, caps `items` at `limit` even with
  `pages > 1`) post-process the response. The argument is `sort`, not `sort_by`.
- `currency=USD` requests **UAH-priced offers**; item prices stay UAH as returned and are
  never converted. `normalize_currency` (default `UAH`, or `USD` / `EUR` / `none`) converts
  only `olx_price_stats` stats+top, `olx_search` warnings and `price_drops` using NBU rates.
- **Login/CSRF-protected pages are not accessible.**
- Fallback tiers without a real id get **synthetic ids** (stable within a run, different
  from the Python tool's md5-based values).
- **No descriptions in `olx_search`** — by design, to keep responses compact
  (use `olx_detail` / `olx_details_batch`).

Honest list with full context: [`rust_mcp/README.md`](rust_mcp/README.md#known-limitations-honest-port-notes).

## Not in scope / Roadmap

- **OLX Partner API** (managing your own listings via OAuth, `developer.olx.ua/api/doc`) —
  **not implemented and not planned yet**: it is a different API from the public search API
  (`/api/v1/offers`) this project uses.
- Auto-publishing the skill to a skills registry (e.g. via the release pipeline).
- Full currency conversion of item prices — only `olx_price_stats` statistics/top rows, search warnings and `price_drops` are normalized; item prices stay as returned by OLX.

## Docs

- [`rust_mcp/README.md`](rust_mcp/README.md) — MCP server: build, run, tools, errors, limits, MCP config
- [`skill/olx-marketplace/SKILL.md`](skill/olx-marketplace/SKILL.md) — agent instructions for the five tools
- [`STATUS.md`](STATUS.md) — handoff: current state, versions, test counts
- [`test_plan.md`](test_plan.md) — Python test categories and contracts
