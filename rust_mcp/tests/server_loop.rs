// ---------------------------------------------------------------------------
// tests/server_loop.rs — end-to-end stdio loop against the real binary
// (env!("CARGO_BIN_EXE_olx-mcp"); cargo builds the bin for integration
// tests). Offline: the scripted session only uses initialize /
// notifications / tools/list / parse-error / unknown-tool paths — none of
// them touches the network.
// ---------------------------------------------------------------------------

use std::io::{BufRead, BufReader, Write};
use std::process::{Child, Command, Stdio};

use olx_mcp::rpc::{PROTOCOL_VERSION, SERVER_NAME, SERVER_VERSION};
use serde_json::{json, Value};

// Hard bound on collected stdout lines: a well-behaved server answers the 5
// requests and stays silent for the notification; anything chatty must fail
// the test instead of hanging the suite.
const MAX_RESPONSE_LINES: usize = 8;

fn spawn_server() -> Child {
    Command::new(env!("CARGO_BIN_EXE_olx-mcp"))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null()) // the startup banner goes to stderr only
        .spawn()
        .expect("spawn the olx-mcp binary")
}

fn collect_stdout_lines(child: &mut Child) -> Vec<String> {
    let stdout = child.stdout.take().expect("stdout is piped");
    let mut reader = BufReader::new(stdout);
    let mut lines = Vec::new();
    for _ in 0..MAX_RESPONSE_LINES {
        let mut line = String::new();
        let read = reader
            .read_line(&mut line)
            .unwrap_or_else(|e| panic!("reading stdout: {}", e));
        if read == 0 {
            break; // EOF: the server exited
        }
        lines.push(line);
    }
    lines
}

#[test]
fn stdio_loop_serves_garbage_tolerant_and_exits_cleanly() {
    let mut child = spawn_server();

    // Feed the whole scripted session, then close stdin (drop the handle):
    // the server sees EOF and must exit cleanly.
    {
        let mut stdin = child.stdin.take().expect("stdin is piped");
        let session = [
            r#"{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}"#,
            r#"{"jsonrpc":"2.0","method":"notifications/initialized"}"#,
            r#"{"jsonrpc":"2.0","id":2,"method":"tools/list"}"#,
            "{not valid json",
            r#"{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"no_such_tool","arguments":{}}}"#,
            r#"{"jsonrpc":"2.0","id":4,"method":"tools/list"}"#,
        ];
        for line in session {
            writeln!(stdin, "{}", line).expect("write request line");
        }
        stdin.flush().expect("flush stdin");
    } // stdin dropped here -> EOF for the server

    let lines = collect_stdout_lines(&mut child);
    assert_eq!(
        lines.len(),
        5,
        "exactly 5 responses: the notification must stay silent, got {:?}",
        lines
    );

    // 1) initialize is answered first
    let v: Value = serde_json::from_str(&lines[0]).expect("initialize response is JSON");
    assert_eq!(v["id"], json!(1));
    assert_eq!(v["result"]["protocolVersion"], json!(PROTOCOL_VERSION));
    assert_eq!(v["result"]["serverInfo"]["name"], json!(SERVER_NAME));
    assert_eq!(v["result"]["serverInfo"]["version"], json!(SERVER_VERSION));

    // 2) tools/list is the second response (no line for the notification between)
    let v: Value = serde_json::from_str(&lines[1]).expect("tools/list response is JSON");
    assert_eq!(v["id"], json!(2));
    let tools = v["result"]["tools"].as_array().expect("tools array");
    assert_eq!(tools.len(), 5, "the server exposes 5 tools");

    // 3) malformed JSON -> parse error with a null id
    let v: Value = serde_json::from_str(&lines[2]).expect("parse-error response is JSON");
    assert!(v["id"].is_null(), "parse errors carry id null");
    assert_eq!(v["error"]["code"], json!(-32700));

    // 4) unknown tool -> MCP tool error (isError result, NOT a JSON-RPC error)
    let v: Value = serde_json::from_str(&lines[3]).expect("tools/call response is JSON");
    assert_eq!(v["id"], json!(3));
    assert!(
        v.get("error").is_none(),
        "tool failures are results, not JSON-RPC errors"
    );
    assert_eq!(v["result"]["isError"], json!(true));
    let text = v["result"]["content"][0]["text"].as_str().unwrap_or_default();
    assert!(
        text.contains("no_such_tool"),
        "the error text names the tool: {}",
        text
    );

    // 5) the server survived the garbage: a second tools/list still answers
    let v: Value = serde_json::from_str(&lines[4]).expect("second tools/list response is JSON");
    assert_eq!(v["id"], json!(4));
    let tools = v["result"]["tools"].as_array().expect("tools array");
    assert_eq!(tools.len(), 5, "still 5 tools after the garbage");

    // closing stdin exits cleanly
    let status = child.wait().expect("wait for the server to exit");
    assert!(status.success(), "clean exit on EOF, got {:?}", status);
}
