// ---------------------------------------------------------------------------
// rpc.rs — JSON-RPC 2.0 + MCP stdio framing, tool schemas and dispatch.
//
// Rules:
// - invalid JSON on a line -> JSON-RPC parse error response (id null), never crash
// - unknown method -> -32601
// - notifications (no "id") -> no response
// - tool execution failures -> MCP result with isError:true (NOT a JSON-RPC error)
// - unknown tool -> -32602
// ---------------------------------------------------------------------------
use serde_json::{Map, Value, json};

use crate::olx::{
    SearchRequest, detail_olx, olx_facets, search_olx, DEFAULT_SORT, DEFAULT_TIMEOUT_SECS,
};
use crate::urls::is_olx_url;

pub const PROTOCOL_VERSION: &str = "2024-11-05";
pub const SERVER_NAME: &str = "olx-mcp";
pub const SERVER_VERSION: &str = "0.1.0";

// JSON-RPC 2.0 error codes
pub const PARSE_ERROR: i64 = -32700;
pub const INVALID_REQUEST: i64 = -32600;
pub const METHOD_NOT_FOUND: i64 = -32601;
pub const INVALID_PARAMS: i64 = -32602;
pub const INTERNAL_ERROR: i64 = -32603;

// Detail description truncation matches Python's --max-chars default.
const DETAIL_MAX_DESC_CHARS: usize = 800;

// ---------------------------------------------------------------------------
// Response builders
// ---------------------------------------------------------------------------

fn rpc_result(id: Value, result: Value) -> Value {
    let mut m = Map::new();
    m.insert("jsonrpc".into(), json!("2.0"));
    m.insert("id".into(), id);
    m.insert("result".into(), result);
    Value::Object(m)
}

fn rpc_error(id: Value, code: i64, message: &str) -> Value {
    let mut m = Map::new();
    m.insert("jsonrpc".into(), json!("2.0"));
    m.insert("id".into(), id);
    let mut err = Map::new();
    err.insert("code".into(), json!(code));
    err.insert("message".into(), json!(message));
    m.insert("error".into(), Value::Object(err));
    Value::Object(m)
}

/// Structured tool-error JSON: code, message, retryable, hint (+ status when known).
/// retryable/hint come from crate::olx::error_hint so the agent can decide
/// whether to retry the same request or change the arguments.
fn olx_error_json(code: &str, message: &str, status: Option<u16>) -> String {
    let (retryable, hint) = crate::olx::error_hint(code);
    let mut m = Map::new();
    m.insert("code".into(), json!(code));
    m.insert("message".into(), json!(message));
    m.insert("retryable".into(), json!(retryable));
    m.insert("hint".into(), json!(hint));
    if let Some(s) = status {
        m.insert("status".into(), json!(s));
    }
    serde_json::to_string(&Value::Object(m)).unwrap_or_else(|_| "{}".to_string())
}

fn tool_error_result(message: &str) -> Value {
    let mut content_item = Map::new();
    content_item.insert("type".into(), json!("text"));
    content_item.insert("text".into(), json!(message));
    let mut res = Map::new();
    res.insert(
        "content".into(),
        Value::Array(vec![Value::Object(content_item)]),
    );
    res.insert("isError".into(), json!(true));
    Value::Object(res)
}

fn tool_ok_result(payload: &Value) -> Value {
    let text = serde_json::to_string(payload).unwrap_or_else(|_| "{}".to_string());
    let mut content_item = Map::new();
    content_item.insert("type".into(), json!("text"));
    content_item.insert("text".into(), json!(text));
    let mut res = Map::new();
    res.insert(
        "content".into(),
        Value::Array(vec![Value::Object(content_item)]),
    );
    Value::Object(res)
}

// ---------------------------------------------------------------------------
// Tool schemas
// ---------------------------------------------------------------------------

pub fn tools_list() -> Value {
    let olx_search = json!({
        "name": "olx_search",
        "description": "Search OLX.ua listings by keyword. Returns compact offer rows (id, title, price, currency, city, date, url). Uses the OLX JSON API with an HTML fallback when the API blocks the request.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search keywords, e.g. \"i7-3632qm\"."
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 20,
                    "description": "Offers per page (1..50)."
                },
                "pages": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10,
                    "default": 1,
                    "description": "Pages to fetch (1..10)."
                },
                "min_price": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Lower price bound in UAH."
                },
                "max_price": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Upper price bound in UAH."
                },
                "category_id": {
                    "type": "integer",
                    "description": "OLX category id filter."
                },
                "sort": {
                    "type": "string",
                    "default": "created_at:desc",
                    "description": "Sort order, e.g. \"created_at:desc\", \"price:asc\"."
                },
                "skip_promoted": {
                    "type": "boolean",
                    "default": false,
                    "description": "Drop promoted (highlighted) offers."
                }
            },
            "required": ["query"]
        }
    });
    let olx_detail = json!({
        "name": "olx_detail",
        "description": "Fetch one OLX offer's details (title, price, currency, city, date, description). Provide the listing URL and/or the offer id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "OLX listing URL (http/https, host olx.ua or *.olx.ua)."
                },
                "id": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "OLX offer id (numeric)."
                }
            },
            "anyOf": [
                { "required": ["url"] },
                { "required": ["id"] }
            ]
        }
    });
    let olx_facets = json!({
        "name": "olx_facets",
        "description": "Find OLX.ua category ids for a keyword query (top categories by number of matching offers). Use the returned cat_id as category_id in olx_search.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search keywords."
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 30,
                    "description": "Offers to sample (1..50)."
                }
            },
            "required": ["query"]
        }
    });
    json!({ "tools": [olx_search, olx_detail, olx_facets] })
}

// ---------------------------------------------------------------------------
// Argument coercion helpers
// ---------------------------------------------------------------------------

/// Extract an optional integer argument. Returns Ok(None) when absent/null,
/// Ok(Some(v)) when it is an integer, Err(msg) on a wrong type.
fn opt_int_arg(args: &Map<String, Value>, key: &str) -> Result<Option<i64>, String> {
    match args.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::Number(n)) => match n.as_i64() {
            Some(v) => Ok(Some(v)),
            None => Err(format!("'{}' must be an integer", key)),
        },
        Some(_) => Err(format!("'{}' must be an integer", key)),
    }
}

/// Extract an optional string argument.
fn opt_str_arg(args: &Map<String, Value>, key: &str) -> Result<Option<String>, String> {
    match args.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(s)) => Ok(Some(s.clone())),
        Some(_) => Err(format!("'{}' must be a string", key)),
    }
}

/// Extract an optional boolean argument.
fn opt_bool_arg(args: &Map<String, Value>, key: &str, default: bool) -> Result<bool, String> {
    match args.get(key) {
        None | Some(Value::Null) => Ok(default),
        Some(Value::Bool(b)) => Ok(*b),
        Some(_) => Err(format!("'{}' must be a boolean", key)),
    }
}

// ---------------------------------------------------------------------------
// Tool implementations
// ---------------------------------------------------------------------------

fn run_olx_search(args: &Map<String, Value>) -> Result<Value, String> {
    let invalid = |msg: &str| olx_error_json("INVALID_INPUT", msg, None);
    let query = opt_str_arg(args, "query")
        .map_err(|e| invalid(&e))?
        .ok_or_else(|| invalid("Missing required argument 'query'"))?;
    if query.trim().is_empty() {
        return Err(invalid("'query' must not be empty"));
    }
    let limit = opt_int_arg(args, "limit").map_err(|e| invalid(&e))?.unwrap_or(20);
    let pages = opt_int_arg(args, "pages").map_err(|e| invalid(&e))?.unwrap_or(1);
    let min_price = opt_int_arg(args, "min_price").map_err(|e| invalid(&e))?;
    let max_price = opt_int_arg(args, "max_price").map_err(|e| invalid(&e))?;
    let category_id = opt_int_arg(args, "category_id").map_err(|e| invalid(&e))?;
    let sort = opt_str_arg(args, "sort").map_err(|e| invalid(&e))?.unwrap_or_else(|| DEFAULT_SORT.to_string());
    let skip_promoted = opt_bool_arg(args, "skip_promoted", false).map_err(|e| invalid(&e))?;

    let req = SearchRequest {
        query,
        limit,
        pages,
        min_price,
        max_price,
        category_id,
        sort,
        skip_promoted,
        timeout: DEFAULT_TIMEOUT_SECS,
    };
    match search_olx(&req) {
        Ok(outcome) => {
            let mut m = Map::new();
            m.insert("total_available".into(), outcome.total_available.map(|v| json!(v)).unwrap_or(Value::Null));
            m.insert("fetched".into(), json!(outcome.fetched));
            m.insert("pages_fetched".into(), json!(outcome.pages_fetched));
            let items: Vec<Value> = outcome.rows.iter().map(|r| r.to_mcp_json(false)).collect();
            m.insert("returned".into(), json!(items.len()));
            m.insert("items".into(), Value::Array(items));
            m.insert("source".into(), json!(outcome.source));
            m.insert("filtered".into(), json!(outcome.filtered));
            m.insert("has_more".into(), json!(outcome.has_more));
            let unapplied: Vec<Value> = outcome.unapplied_filters.iter().map(|s| json!(s)).collect();
            m.insert("unapplied_filters".into(), Value::Array(unapplied));
            Ok(Value::Object(m))
        }
        Err(e) => Err(olx_error_json(&e.code, &e.message, e.status)),
    }
}

fn run_olx_detail(args: &Map<String, Value>) -> Result<Value, String> {
    let invalid = |msg: &str| olx_error_json("INVALID_INPUT", msg, None);
    let url = opt_str_arg(args, "url").map_err(|e| invalid(&e))?;
    let id = opt_int_arg(args, "id").map_err(|e| invalid(&e))?;
    if url.is_none() && id.is_none() {
        return Err(invalid("At least one of 'url' or 'id' is required"));
    }
    if let Some(u) = &url {
        if !is_olx_url(u) {
            return Err(invalid(&format!("Invalid URL '{}': only http/https URLs on olx.ua or *.olx.ua are allowed", u)));
        }
    }
    if let Some(i) = id {
        if i < 1 {
            return Err(invalid("'id' must be >= 1"));
        }
    }
    match detail_olx(id, url.as_deref(), DETAIL_MAX_DESC_CHARS, DEFAULT_TIMEOUT_SECS) {
        Ok(row) => Ok(row.to_mcp_json(true)),
        Err(e) => Err(olx_error_json(&e.code, &e.message, e.status)),
    }
}

fn run_olx_facets(args: &Map<String, Value>) -> Result<Value, String> {
    let invalid = |msg: &str| olx_error_json("INVALID_INPUT", msg, None);
    let query = opt_str_arg(args, "query")
        .map_err(|e| invalid(&e))?
        .ok_or_else(|| invalid("Missing required argument 'query'"))?;
    if query.trim().is_empty() {
        return Err(invalid("'query' must not be empty"));
    }
    let limit = opt_int_arg(args, "limit")
        .map_err(|e| invalid(&e))?
        .unwrap_or(30)
        .clamp(1, 50);

    match olx_facets(&query, limit, DEFAULT_TIMEOUT_SECS) {
        Ok((rows, scanned)) => {
            let mut m = Map::new();
            m.insert("query".into(), json!(query));
            m.insert("scanned".into(), json!(scanned));
            let facets: Vec<Value> = rows
                .iter()
                .map(|r| json!({"cat_id": r.cat_id, "count": r.count, "sample": r.sample}))
                .collect();
            m.insert("facets".into(), Value::Array(facets));
            Ok(Value::Object(m))
        }
        Err(e) => Err(olx_error_json(&e.code, &e.message, e.status)),
    }
}

// ---------------------------------------------------------------------------
// Method dispatch
// ---------------------------------------------------------------------------

/// Handle one JSON-RPC line. Returns the response line, or None for a
/// notification (no response is sent).
pub fn handle_line(line: &str) -> Option<String> {
    let msg: Value = match serde_json::from_str(line.trim()) {
        Ok(v) => v,
        Err(e) => {
            return serde_json::to_string(&rpc_error(
                Value::Null,
                PARSE_ERROR,
                &format!("Invalid JSON: {}", e),
            ))
            .ok();
        }
    };
    let obj = match &msg {
        Value::Object(o) => o,
        _ => {
            return serde_json::to_string(&rpc_error(
                Value::Null,
                INVALID_REQUEST,
                "Request must be a JSON object",
            ))
            .ok();
        }
    };
    let id = obj.get("id").cloned().unwrap_or(Value::Null);
    let has_id = obj.get("id").is_some() && !obj["id"].is_null();
    let method = match obj.get("method").and_then(|m| m.as_str()) {
        Some(m) => m.to_string(),
        None => {
            return serde_json::to_string(&rpc_error(
                id,
                INVALID_REQUEST,
                "Missing 'method'",
            ))
            .ok();
        }
    };
    let params = obj.get("params").cloned().unwrap_or(Value::Object(Map::new()));

    let result = match method.as_str() {
        "initialize" => json!({
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": { "tools": {} },
            "serverInfo": { "name": SERVER_NAME, "version": SERVER_VERSION }
        }),
        "ping" => json!({}),
        "tools/list" => tools_list(),
        "tools/call" => match dispatch_tools_call(&params, &id) {
            Ok(v) => v,
            Err(jsonrpc_err) => {
                // JSON-RPC-level error (unknown tool / bad params shape)
                return serde_json::to_string(&jsonrpc_err).ok();
            }
        },
        "notifications/initialized" | "notifications/cancelled" => {
            // notifications: never answer
            return None;
        }
        _ => {
            return serde_json::to_string(&rpc_error(
                id,
                METHOD_NOT_FOUND,
                &format!("Method not found: {}", method),
            ))
            .ok();
        }
    };
    if !has_id {
        return None;
    }
    Some(serde_json::to_string(&rpc_result(id, result)).ok()?)
}

/// tools/call dispatch. Ok = MCP result value; Err = JSON-RPC error value to send.
fn dispatch_tools_call(params: &Value, req_id: &Value) -> Result<Value, Value> {
    let params_obj = match params {
        Value::Object(o) => o,
        _ => {
            return Err(rpc_error(
                req_id.clone(),
                INVALID_PARAMS,
                "tools/call params must be an object",
            ))
        }
    };
    let name = match params_obj.get("name").and_then(|v| v.as_str()) {
        Some(n) => n.to_string(),
        None => {
            return Err(rpc_error(
                req_id.clone(),
                INVALID_PARAMS,
                "Missing tool name",
            ))
        }
    };
    let args = params_obj
        .get("arguments")
        .cloned()
        .unwrap_or(Value::Object(Map::new()));
    let args_map = match &args {
        Value::Object(m) => m.clone(),
        _ => {
            return Err(rpc_error(
                req_id.clone(),
                INVALID_PARAMS,
                "tools/call arguments must be an object",
            ))
        }
    };

    match name.as_str() {
        "olx_search" => match run_olx_search(&args_map) {
            Ok(payload) => Ok(tool_ok_result(&payload)),
            Err(msg) => Ok(tool_error_result(&msg)),
        },
        "olx_detail" => match run_olx_detail(&args_map) {
            Ok(payload) => Ok(tool_ok_result(&payload)),
            Err(msg) => Ok(tool_error_result(&msg)),
        },
        "olx_facets" => match run_olx_facets(&args_map) {
            Ok(payload) => Ok(tool_ok_result(&payload)),
            Err(msg) => Ok(tool_error_result(&msg)),
        },
        _ => Ok(tool_error_result(&format!("Unknown tool: {}", name))),
    }
}

// ---------------------------------------------------------------------------
// Tests (offline: fixtures + validation paths only, no live network)
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    fn parse(line: &str) -> Value {
        serde_json::from_str(line).expect("valid JSON response")
    }

    #[test]
    fn invalid_json_gives_parse_error() {
        let resp = handle_line("{not json").expect("response");
        let v = parse(&resp);
        assert_eq!(v["jsonrpc"], json!("2.0"));
        assert!(v["id"].is_null());
        assert_eq!(v["error"]["code"], json!(PARSE_ERROR));
    }

    #[test]
    fn unknown_method_gives_method_not_found() {
        let resp = handle_line(r#"{"jsonrpc":"2.0","id":7,"method":"bogus/method","params":{}}"#)
            .expect("response");
        let v = parse(&resp);
        assert_eq!(v["id"], json!(7));
        assert_eq!(v["error"]["code"], json!(METHOD_NOT_FOUND));
    }

    #[test]
    fn initialize_roundtrip() {
        let resp = handle_line(r#"{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}"#)
            .expect("response");
        let v = parse(&resp);
        assert_eq!(v["result"]["protocolVersion"], json!(PROTOCOL_VERSION));
        assert_eq!(v["result"]["capabilities"]["tools"], json!({}));
        assert_eq!(v["result"]["serverInfo"]["name"], json!("olx-mcp"));
    }

    #[test]
    fn initialized_notification_gets_no_response() {
        assert!(handle_line(r#"{"jsonrpc":"2.0","method":"notifications/initialized"}"#).is_none());
    }

    #[test]
    fn ping_returns_empty_object() {
        let resp = handle_line(r#"{"jsonrpc":"2.0","id":2,"method":"ping"}"#).expect("response");
        let v = parse(&resp);
        assert_eq!(v["result"], json!({}));
    }

    #[test]
    fn tools_list_has_three_tools() {
        let resp = handle_line(r#"{"jsonrpc":"2.0","id":3,"method":"tools/list"}"#).expect("response");
        let v = parse(&resp);
        let tools = v["result"]["tools"].as_array().expect("tools array");
        assert_eq!(tools.len(), 3);
        assert_eq!(tools[0]["name"], json!("olx_search"));
        assert_eq!(tools[1]["name"], json!("olx_detail"));
        assert_eq!(tools[2]["name"], json!("olx_facets"));
        // schemas declare their required fields
        assert_eq!(tools[0]["inputSchema"]["required"], json!(["query"]));
        assert_eq!(tools[2]["inputSchema"]["required"], json!(["query"]));
    }

    #[test]
    fn facets_invalid_query_gives_tool_error() {
        // no network needed: validation fails before any fetch
        for (id, args) in [
            (10, "{}"),
            (11, r#"{"query":""}"#),
            (12, r#"{"query":"   "}"#),
        ] {
            let line = format!(
                r#"{{"jsonrpc":"2.0","id":{},"method":"tools/call","params":{{"name":"olx_facets","arguments":{}}}}}"#,
                id, args
            );
            let resp = handle_line(&line).expect("response");
            let v = parse(&resp);
            assert_eq!(v["result"]["isError"], json!(true));
            let text = v["result"]["content"][0]["text"].as_str().unwrap();
            let err: Value = serde_json::from_str(text).expect("tool error is JSON");
            assert_eq!(err["code"], json!("INVALID_INPUT"), "args: {}", args);
            assert_eq!(err["retryable"], json!(false));
        }
    }

    #[test]
    fn unknown_tool_gives_tool_error() {
        let resp = handle_line(
            r#"{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"nope","arguments":{}}}"#,
        )
        .expect("response");
        let v = parse(&resp);
        // unknown tools are a tool-level error (isError result), not a JSON-RPC error
        assert!(v.get("error").is_none(), "no JSON-RPC error: {}", resp);
        assert_eq!(v["result"]["isError"], json!(true));
        let text = v["result"]["content"][0]["text"].as_str().unwrap();
        assert!(text.contains("nope"), "message mentions tool name: {}", text);
    }

    #[test]
    fn search_missing_query_gives_tool_error() {
        // no network needed: validation fails before any fetch
        let resp = handle_line(
            r#"{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"olx_search","arguments":{}}}"#,
        )
        .expect("response");
        let v = parse(&resp);
        assert_eq!(v["result"]["isError"], json!(true));
        let text = v["result"]["content"][0]["text"].as_str().unwrap();
        assert!(text.contains("query"));
        // structured error with retry guidance
        let err: Value = serde_json::from_str(text).expect("tool error is JSON");
        assert_eq!(err["code"], json!("INVALID_INPUT"));
        assert_eq!(err["retryable"], json!(false));
        assert!(!err["hint"].as_str().unwrap().is_empty());
    }

    #[test]
    fn transient_error_json_is_retryable() {
        let text = olx_error_json("HTTP_429", "rate limited", Some(429));
        let v: Value = serde_json::from_str(&text).expect("valid JSON");
        assert_eq!(v["code"], json!("HTTP_429"));
        assert_eq!(v["retryable"], json!(true));
        assert!(!v["hint"].as_str().unwrap().is_empty());
        assert_eq!(v["status"], json!(429));
    }

    #[test]
    fn search_bad_limit_type_gives_tool_error() {
        let resp = handle_line(
            r#"{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"olx_search","arguments":{"query":"x","limit":"five"}}}"#,
        )
        .expect("response");
        let v = parse(&resp);
        assert_eq!(v["result"]["isError"], json!(true));
    }

    #[test]
    fn detail_rejects_non_olx_url() {
        let resp = handle_line(
            r#"{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"olx_detail","arguments":{"url":"https://example.com/x.html"}}}"#,
        )
        .expect("response");
        let v = parse(&resp);
        assert_eq!(v["result"]["isError"], json!(true));
        let text = v["result"]["content"][0]["text"].as_str().unwrap();
        assert!(text.contains("olx.ua"));
    }

    #[test]
    fn detail_requires_url_or_id() {
        let resp = handle_line(
            r#"{"jsonrpc":"2.0","id":8,"method":"tools/call","params":{"name":"olx_detail","arguments":{}}}"#,
        )
        .expect("response");
        let v = parse(&resp);
        assert_eq!(v["result"]["isError"], json!(true));
    }

    #[test]
    fn detail_rejects_id_below_one() {
        let resp = handle_line(
            r#"{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"olx_detail","arguments":{"id":0}}}"#,
        )
        .expect("response");
        let v = parse(&resp);
        assert_eq!(v["result"]["isError"], json!(true));
    }

    #[test]
    fn ok_result_wraps_payload_as_text_content() {
        // exercise the result wrapper directly (no network)
        let payload = json!({"total_available": null, "fetched": 0, "pages_fetched": 0, "items": []});
        let v = tool_ok_result(&payload);
        assert!(v.get("isError").is_none());
        let text = v["content"][0]["text"].as_str().unwrap();
        let back: Value = serde_json::from_str(text).unwrap();
        assert_eq!(back, payload);
    }
}