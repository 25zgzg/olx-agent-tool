// olx-mcp: low-memory stdio MCP server for OLX.ua search and detail.
// Modules: fetch (HTTP), urls (URL rules), html (scanners), olx (search/detail logic),
// rpc (JSON-RPC 2.0 + MCP framing). main.rs is the stdio loop.

pub mod detail_extras;
pub mod extra_warnings;
pub mod fetch;
pub mod html;
pub mod html_entities;
pub mod rates;
pub mod search_cache;
pub mod search_order;
pub mod urls;
pub mod olx;
pub mod rpc;

#[cfg(test)]
mod olx_tests;
