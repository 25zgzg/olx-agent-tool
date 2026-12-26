// ---------------------------------------------------------------------------
// main.rs — stdio loop: read JSON-RPC lines from stdin, write responses to
// stdout, diagnostics to stderr only. Invalid input must never crash the loop.
// ---------------------------------------------------------------------------
use std::io::{BufRead, BufReader, Write};

fn main() {
    eprintln!(
        "olx-mcp v{} (MCP protocol {}) serving JSON-RPC 2.0 over stdio",
        olx_mcp::rpc::SERVER_VERSION,
        olx_mcp::rpc::PROTOCOL_VERSION
    );
    let stdin = std::io::stdin();
    let reader = BufReader::new(stdin.lock());
    let mut out = std::io::stdout().lock();
    for line in reader.lines() {
        let line = match line {
            Ok(l) => l,
            Err(_) => break, // stdin closed or unreadable
        };
        if line.trim().is_empty() {
            continue;
        }
        match olx_mcp::rpc::handle_line(&line) {
            Some(response) => {
                if writeln!(out, "{}", response).is_err() || out.flush().is_err() {
                    break; // client gone
                }
            }
            None => {} // notification: no response
        }
    }
}