// ---------------------------------------------------------------------------
// tests/server_loop.rs — end-to-end stdio loop against the real binary
// (env!("CARGO_BIN_EXE_olx-mcp"); cargo builds the bin for integration
// tests). Offline: the scripted session only uses initialize /
// notifications / tools/list / parse-error / unknown-tool and
// all-invalid-targets details-batch paths — none of them touches the
// network.
// ---------------------------------------------------------------------------

use std::io::{BufRead, BufReader, Write};
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::mpsc;
use std::time::{Duration, Instant};

use olx_mcp::rpc::{PROTOCOL_VERSION, SERVER_NAME, SERVER_VERSION};
use serde_json::{json, Value};

// Hard bound on collected stdout lines: a well-behaved server answers the 5
// requests and stays silent for the notification; anything chatty must fail
// the test instead of hanging the suite.
const MAX_RESPONSE_LINES: usize = 8;

// Bound on every wait in a test (stdout collection and child exit): a
// well-behaved server finishes in milliseconds, so a hung server fails fast
// instead of blocking CI.
const SESSION_TIMEOUT: Duration = Duration::from_secs(10);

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
    // Read on a worker thread so the test can bound the wait with a deadline
    // (BufRead::read_line on a hung server would block forever).
    let (tx, rx) = mpsc::channel();
    std::thread::spawn(move || {
        let mut reader = BufReader::new(stdout);
        let mut lines = Vec::new();
        let mut err: Option<String> = None;
        for _ in 0..MAX_RESPONSE_LINES {
            let mut line = String::new();
            match reader.read_line(&mut line) {
                Ok(0) => break, // EOF: the server exited
                Ok(_) => lines.push(line),
                Err(e) => {
                    err = Some(format!("reading stdout: {}", e));
                    break;
                }
            }
        }
        let _ = tx.send((lines, err));
    });
    match rx.recv_timeout(SESSION_TIMEOUT) {
        Ok((lines, None)) => lines,
        Ok((_, Some(err))) => panic!("{}", err),
        Err(mpsc::RecvTimeoutError::Timeout) => {
            let _ = child.kill();
            let _ = child.wait();
            panic!("server did not deliver its responses within {:?}", SESSION_TIMEOUT);
        }
        Err(mpsc::RecvTimeoutError::Disconnected) => {
            let _ = child.kill();
            let _ = child.wait();
            panic!("stdout reader thread exited without a result");
        }
    }
}

/// Wait for the child to exit, killing it and failing the test when it
/// overruns SESSION_TIMEOUT (a hung server must not block CI).
fn wait_for_exit(child: &mut Child) -> ExitStatus {
    let deadline = Instant::now() + SESSION_TIMEOUT;
    loop {
        match child.try_wait().expect("try_wait on the server") {
            Some(status) => return status,
            None => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    panic!("server did not exit within {:?} after EOF", SESSION_TIMEOUT);
                }
                std::thread::sleep(Duration::from_millis(20));
            }
        }
    }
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
    let status = wait_for_exit(&mut child);
    assert!(status.success(), "clean exit on EOF, got {:?}", status);
}

#[test]
fn details_batch_via_stdio_keeps_order_and_counts() {
    let mut child = spawn_server();

    // Feed the whole scripted session, then close stdin (drop the handle):
    // the server sees EOF and must exit cleanly. Every batch target is
    // invalid, so the parallel batch path never touches the network.
    {
        let mut stdin = child.stdin.take().expect("stdin is piped");
        let session = [
            r#"{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}"#,
            r#"{"jsonrpc":"2.0","method":"notifications/initialized"}"#,
            r#"{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"olx_details_batch","arguments":{"targets":["abc","", -5]}}}"#,
            r#"{"jsonrpc":"2.0","id":3,"method":"tools/list"}"#,
        ];
        for line in session {
            writeln!(stdin, "{}", line).expect("write request line");
        }
        stdin.flush().expect("flush stdin");
    } // stdin dropped here -> EOF for the server

    let lines = collect_stdout_lines(&mut child);
    assert_eq!(
        lines.len(),
        3,
        "exactly 3 responses: the notification must stay silent, got {:?}",
        lines
    );

    // 1) initialize is answered first
    let v: Value = serde_json::from_str(&lines[0]).expect("initialize response is JSON");
    assert_eq!(v["id"], json!(1));
    assert_eq!(v["result"]["protocolVersion"], json!(PROTOCOL_VERSION));

    // 2) all-invalid batch: the call itself succeeds, per-item INVALID_INPUT
    //    entries come back in INPUT order, counts are consistent
    let v: Value = serde_json::from_str(&lines[1]).expect("batch response is JSON");
    assert_eq!(v["id"], json!(2));
    assert!(
        v.get("error").is_none(),
        "a bad target is a per-item error, not a JSON-RPC error"
    );
    assert!(
        v["result"]["isError"].is_null(),
        "the batch call itself must succeed: {}",
        lines[1]
    );
    let text = v["result"]["content"][0]["text"].as_str().expect("text content");
    let payload: Value = serde_json::from_str(text).expect("batch payload is JSON");
    assert_eq!(payload["count"], json!(3));
    assert_eq!(payload["ok"], json!(0));
    assert_eq!(payload["failed"], json!(3));
    let results = payload["results"].as_array().expect("results array");
    assert_eq!(results.len(), 3);
    let expected_targets = [json!("abc"), json!(""), json!(-5)];
    for (r, t) in results.iter().zip(expected_targets) {
        assert_eq!(r["target"], t, "results keep the input order and original values");
        assert_eq!(r["ok"], json!(false));
        assert!(r.get("item").is_none());
        assert_eq!(r["error"]["code"], json!("INVALID_INPUT"));
        assert_eq!(r["error"]["retryable"], json!(false));
    }

    // 3) the server survived the batch: tools/list afterwards still answers
    let v: Value = serde_json::from_str(&lines[2]).expect("tools/list response is JSON");
    assert_eq!(v["id"], json!(3));
    let tools = v["result"]["tools"].as_array().expect("tools array");
    assert_eq!(tools.len(), 5, "still 5 tools after the batch");

    // closing stdin exits cleanly
    let status = wait_for_exit(&mut child);
    assert!(status.success(), "clean exit on EOF, got {:?}", status);
}
