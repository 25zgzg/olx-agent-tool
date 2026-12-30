// R1: detail seller/date/condition extraction from __PRERENDERED_STATE__,
// JSON-LD objects and HTML data-testid fallback.

use serde_json::{Map, Value};
use crate::html::{clean_text, extract_json_ld_objects, extract_prerendered_state, html_attr};

#[derive(Debug, Clone)]
pub struct DetailExtras {
    /// Object with exactly 6 keys: name, rating, reviews, registered, ads_count,
    /// verified (unknown = Value::Null); None if there is no valid seller name.
    pub seller: Option<Value>,
    /// "YYYY-MM-DD" or "".
    pub date: String,
    /// "new" | "used" | "".
    pub condition: String,
}

#[derive(Default)]
struct SellerParts {
    name: Option<String>, registered: Option<String>, rating: Option<f64>,
    reviews: Option<i64>, ads_count: Option<i64>, verified: Option<bool>,
}

pub fn extract_detail_extras(raw_html: &str) -> DetailExtras {
    if raw_html.trim().is_empty() {
        return DetailExtras { seller: None, date: String::new(), condition: String::new() };
    }
    let state = extract_prerendered_state(raw_html);
    let json_ld = extract_json_ld_objects(raw_html);
    let state_parts = state.as_ref().map(seller_parts_state).unwrap_or_default();
    DetailExtras {
        seller: merge_seller(state_parts, seller_parts_html(raw_html)),
        date: extract_date(&json_ld, state.as_ref()),
        condition: extract_condition(&json_ld, state.as_ref()),
    }
}

/// Validate a leading YYYY-MM-DD (followed by end, 'T' or ' '); return the 10 chars.
fn iso_date_prefix(s: &str) -> Option<String> {
    let t = s.trim();
    let b = t.as_bytes();
    let is_digits = |r: std::ops::Range<usize>| b.get(r.clone()).map_or(false, |x| x.iter().all(u8::is_ascii_digit));
    if b.len() < 10 || !is_digits(0..4) || b[4] != b'-' || !is_digits(5..7) || b[7] != b'-' || !is_digits(8..10) {
        return None;
    }
    if b.len() > 10 && !matches!(b[10], b'T' | b't' | b' ') {
        return None;
    }
    let date = &t[..10];
    let month: u32 = date[5..7].parse().ok()?;
    let day: u32 = date[8..10].parse().ok()?;
    if !(1..=12).contains(&month) || !(1..=31).contains(&day) { None } else { Some(date.to_string()) }
}

fn extract_date(json_ld: &[Value], state: Option<&Value>) -> String {
    for v in json_ld_values(json_ld, "datePublished") {
        if let Some(d) = v.as_str().and_then(iso_date_prefix) { return d; }
    }
    if let Some(st) = state {
        let ad = get_ad(st);
        for key in ["createdTime", "lastRefreshTime"] {
            let raw = ad.and_then(|a| a.get(key)).or_else(|| st.get(key)).and_then(|v| v.as_str());
            if let Some(d) = raw.and_then(iso_date_prefix) { return d; }
        }
    }
    String::new()
}

fn extract_condition(json_ld: &[Value], state: Option<&Value>) -> String {
    for v in json_ld_values(json_ld, "itemCondition") {
        if let Some(s) = v.as_str() {
            let l = s.to_ascii_lowercase();
            if l.contains("newcondition") { return "new".to_string(); }
            if l.contains("usedcondition") { return "used".to_string(); }
        }
    }
    if let Some(st) = state {
        let ad = get_ad(st);
        let params = ad.and_then(|a| a.get("params")).or_else(|| st.get("params"));
        if let Some(c) = params_state_normalized(params) { return c.to_string(); }
        let ic = ad.and_then(|a| a.get("itemCondition")).or_else(|| st.get("itemCondition"));
        if let Some(c) = ic.and_then(|v| v.as_str()).and_then(normalize_item_condition) { return c.to_string(); }
    }
    String::new()
}

/// Values of `key` on JSON-LD objects: top-level first, then inside offers (dict or list).
fn json_ld_values<'a>(objs: &'a [Value], key: &str) -> Vec<&'a Value> {
    let mut out: Vec<&Value> = objs.iter().filter_map(|o| o.get(key)).collect();
    for o in objs {
        match o.get("offers") {
            Some(Value::Object(offer)) => out.extend(offer.get(key)),
            Some(Value::Array(items)) => out.extend(items.iter().filter_map(|it| it.get(key))),
            _ => {}
        }
    }
    out
}

fn norm_cond_token(s: &str) -> Option<&'static str> {
    match s.trim().to_ascii_lowercase().as_str() { "new" => Some("new"), "used" => Some("used"), _ => None }
}

fn params_state_normalized(params: Option<&Value>) -> Option<&'static str> {
    match params? {
        Value::Array(items) => items.iter().find_map(|item| {
            if item.get("key").and_then(|k| k.as_str()) == Some("state") {
                item.get("normalizedValue").and_then(|v| v.as_str()).and_then(norm_cond_token)
            } else { None }
        }),
        Value::Object(map) => match map.get("state")? {
            Value::Object(obj) => obj.get("normalizedValue").and_then(|v| v.as_str()).and_then(norm_cond_token),
            Value::String(s) => norm_cond_token(s),
            _ => None,
        },
        _ => None,
    }
}

fn normalize_item_condition(s: &str) -> Option<&'static str> {
    match s.trim().to_lowercase().as_str() {
        "нове" | "новий" | "нова" | "new" => Some("new"),
        "вживане" | "б/у" | "used" => Some("used"),
        _ => None,
    }
}

/// Ad object path: state["ad"]["ad"]; tolerate a direct state["ad"] object.
fn get_ad(state: &Value) -> Option<&Value> {
    let top = state.get("ad")?;
    if let Some(inner) = top.get("ad") {
        if inner.is_object() { return Some(inner); }
    }
    if top.is_object() { Some(top) } else { None }
}

fn seller_parts_state(state: &Value) -> SellerParts {
    let Some(user) = get_ad(state).and_then(|ad| ad.get("user")).filter(|u| u.is_object()) else {
        return SellerParts::default();
    };
    SellerParts {
        name: user.get("name").and_then(|v| v.as_str()).map(|s| s.trim().to_string()).filter(|s| !s.is_empty()),
        registered: user.get("created").and_then(|v| v.as_str()).and_then(iso_date_prefix),
        rating: user.get("rating").and_then(parse_rating_value),
        reviews: first_count(user, &["reviews", "reviewsCount", "reviews_count", "feedbackCount"]),
        ads_count: first_count(user, &["adsCount", "ads_count", "adsTotal"]),
        verified: user.get("verified").or_else(|| user.get("isVerified")).or_else(|| user.get("is_verified"))
            .and_then(|v| v.as_bool()),
    }
}

fn first_count(user: &Value, keys: &[&str]) -> Option<i64> {
    keys.iter().find_map(|k| user.get(*k).and_then(parse_count_value))
}

fn parse_rating_value(v: &Value) -> Option<f64> {
    match v {
        Value::Number(n) => n.as_f64().filter(|r| r.is_finite() && (0.0..=5.0).contains(r)),
        Value::String(s) => parse_rating_str(s),
        _ => None,
    }
}

fn parse_count_value(v: &Value) -> Option<i64> {
    match v {
        Value::Number(n) => n.as_i64().filter(|i| *i >= 0).or_else(|| n.as_u64().and_then(|u| i64::try_from(u).ok())),
        Value::String(s) => parse_int_str(s),
        _ => None,
    }
}

/// "17", "17 відгуків" -> 17; negative or non-numeric -> None.
fn parse_int_str(s: &str) -> Option<i64> {
    let digits: String = s.trim().chars().take_while(|c| c.is_ascii_digit()).collect();
    digits.parse::<i64>().ok().filter(|i| *i >= 0)
}

/// "4,8", "4.8 (17)" -> 4.8; outside 0.0..=5.0 -> None.
fn parse_rating_str(s: &str) -> Option<f64> {
    let trimmed = s.trim_start();
    let mut buf = String::new();
    if trimmed.starts_with('-') { buf.push('-'); }
    let mut started = false;
    for ch in trimmed.chars() {
        let c = if ch == ',' { '.' } else { ch };
        if c.is_ascii_digit() || (c == '.' && started) {
            buf.push(c);
            started = true;
        } else if started {
            break;
        }
    }
    let v: f64 = buf.parse().ok()?;
    if v.is_finite() && (0.0..=5.0).contains(&v) { Some(v) } else { None }
}

// --- seller: HTML fallback -------------------------------------------------

const VOID_TAGS: &[&str] = &["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"];

fn seller_parts_html(raw_html: &str) -> SellerParts {
    SellerParts {
        name: find_testid_text(raw_html, "user-profile-user-name").map(|s| s.trim().to_string()).filter(|s| !s.is_empty()),
        registered: find_testid_text(raw_html, "member-since").and_then(|s| parse_member_since(&s)),
        rating: find_testid_text(raw_html, "seller-rating").and_then(|s| parse_rating_str(&s)),
        reviews: find_testid_text(raw_html, "reviews-count").and_then(|s| parse_int_str(&s)),
        ads_count: find_testid_text(raw_html, "ads-count").and_then(|s| parse_int_str(&s)),
        verified: find_testid_text(raw_html, "verified-badge").map(|_| true),
    }
}

const MONTHS: &[(&str, u32)] = &[
    ("січень", 1), ("січня", 1), ("лютий", 2), ("лютого", 2), ("березень", 3), ("березня", 3),
    ("квітень", 4), ("квітня", 4), ("травень", 5), ("травня", 5), ("червень", 6), ("червня", 6),
    ("липень", 7), ("липня", 7), ("серпень", 8), ("серпня", 8), ("вересень", 9), ("вересня", 9),
    ("жовтень", 10), ("жовтня", 10), ("листопад", 11), ("листопада", 11), ("грудень", 12), ("грудня", 12),
    ("january", 1), ("jan", 1), ("february", 2), ("feb", 2), ("march", 3), ("mar", 3), ("april", 4), ("apr", 4),
    ("may", 5), ("june", 6), ("jun", 6), ("july", 7), ("jul", 7), ("august", 8), ("aug", 8),
    ("september", 9), ("sep", 9), ("october", 10), ("oct", 10), ("november", 11), ("nov", 11),
    ("december", 12), ("dec", 12),
];

/// "на OLX з січень 2018 р." -> "2018-01"; unparseable -> None.
fn parse_member_since(text: &str) -> Option<String> {
    let lower = text.to_lowercase();
    let toks: Vec<&str> = lower.split(|c: char| !c.is_alphanumeric()).filter(|t| !t.is_empty()).collect();
    let month = toks.iter().find_map(|t| MONTHS.iter().find(|(n, _)| n == t).map(|(_, m)| *m))?;
    let year = toks.iter().filter(|t| t.len() == 4 && t.bytes().all(|b| b.is_ascii_digit()))
        .find_map(|t| t.parse::<u32>().ok().filter(|y| (1900..=2100).contains(y)))?;
    Some(format!("{:04}-{:02}", year, month))
}

/// R1.06: state has priority; HTML fills fields missing in state.
fn merge_seller(state: SellerParts, html: SellerParts) -> Option<Value> {
    let name = state.name.or(html.name)?;
    let registered = state.registered.or(html.registered);
    let rating = state.rating.or(html.rating).filter(|r| r.is_finite() && (0.0..=5.0).contains(r));
    let reviews = state.reviews.or(html.reviews).filter(|n| *n >= 0);
    let ads_count = state.ads_count.or(html.ads_count).filter(|n| *n >= 0);
    let verified = state.verified.or(html.verified);
    let mut map = Map::new();
    map.insert("name".into(), Value::String(name));
    map.insert("rating".into(), rating.map(Value::from).unwrap_or(Value::Null));
    map.insert("reviews".into(), reviews.map(Value::from).unwrap_or(Value::Null));
    map.insert("registered".into(), registered.map(Value::String).unwrap_or(Value::Null));
    map.insert("ads_count".into(), ads_count.map(Value::from).unwrap_or(Value::Null));
    map.insert("verified".into(), verified.map(Value::Bool).unwrap_or(Value::Null));
    Some(Value::Object(map))
}

// --- minimal data-testid element scanner -----------------------------------

fn find_tag_gt(hay: &str, start: usize) -> Option<usize> {
    let bytes = hay.as_bytes();
    let (mut i, mut quote) = (start, None);
    while i < bytes.len() {
        let c = bytes[i];
        match quote {
            Some(q) if c == q => quote = None,
            Some(_) => {}
            None if c == b'"' || c == b'\'' => quote = Some(c),
            None if c == b'>' => return Some(i + 1),
            None => {}
        }
        i += 1;
    }
    None
}

fn split_tag_body(body: &str) -> (String, &str) {
    let b = body.as_bytes();
    if b.is_empty() || !b[0].is_ascii_alphabetic() { return (String::new(), body); }
    let mut n = 1;
    while n < b.len() && (b[n].is_ascii_alphanumeric() || b[n] == b'-') { n += 1; }
    (body[..n].to_ascii_lowercase(), &body[n..])
}

fn find_close_tag(hay: &str, from: usize, tag: &str) -> Option<usize> {
    let needle = format!("</{}", tag);
    let (nb, bytes) = (needle.as_bytes(), hay.as_bytes());
    let mut i = from;
    while i + nb.len() <= bytes.len() {
        if bytes[i] == b'<' && bytes[i..i + nb.len()].eq_ignore_ascii_case(nb) { return find_tag_gt(hay, i); }
        i += 1;
    }
    None
}

/// Inner HTML of the element whose open tag ends at `from` (same-tag nesting counted).
fn extract_inner(hay: &str, from: usize, tag: &str) -> String {
    let (bytes, mut i, mut depth) = (hay.as_bytes(), from, 1usize);
    while i < bytes.len() {
        if bytes[i] != b'<' { i += 1; continue; }
        if hay[i..].starts_with("<!--") {
            i = match hay[i + 4..].find("-->") { Some(off) => i + 4 + off + 3, None => return hay[from..].to_string() };
            continue;
        }
        let Some(end) = find_tag_gt(hay, i) else { break };
        if i + 1 < bytes.len() && bytes[i + 1] == b'/' {
            let name: String = hay[i + 2..end - 1].trim().chars().take_while(|c| c.is_ascii_alphanumeric() || *c == '-').collect();
            if name.eq_ignore_ascii_case(tag) {
                depth -= 1;
                if depth == 0 { return hay[from..i].to_string(); }
            }
        } else if i + 1 < bytes.len() && bytes[i + 1].is_ascii_alphabetic() {
            let (name, rest) = split_tag_body(&hay[i + 1..end - 1]);
            if name == tag && !rest.trim_end().ends_with('/') { depth += 1; }
        }
        i = end;
    }
    hay[from..].to_string()
}

fn strip_tags(s: &str) -> String {
    let (mut out, bytes, mut i) = (String::with_capacity(s.len()), s.as_bytes(), 0);
    while i < bytes.len() {
        if bytes[i] == b'<' {
            match find_tag_gt(s, i) { Some(e) => { i = e; out.push(' '); continue; } None => break }
        }
        let ch = s[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

/// Cleaned text of the first element with data-testid="testid" (scripts/styles skipped).
fn find_testid_text(raw_html: &str, testid: &str) -> Option<String> {
    let (bytes, mut i) = (raw_html.as_bytes(), 0);
    while i < bytes.len() {
        if bytes[i] != b'<' { i += 1; continue; }
        if raw_html[i..].starts_with("<!--") {
            i = match raw_html[i + 4..].find("-->") { Some(off) => i + 4 + off + 3, None => return None };
            continue;
        }
        let open_end = find_tag_gt(raw_html, i)?;
        let body = &raw_html[i + 1..open_end - 1];
        if body.starts_with('/') || body.starts_with('!') || body.starts_with('?') {
            i = open_end;
            continue;
        }
        let (name, attrs) = split_tag_body(body);
        if name == "script" || name == "style" || name == "noscript" {
            i = find_close_tag(raw_html, open_end, &name).unwrap_or(raw_html.len());
            continue;
        }
        if !name.is_empty() && html_attr(attrs, "data-testid") == testid {
            if VOID_TAGS.contains(&name.as_str()) { return Some(String::new()); }
            return Some(clean_text(&strip_tags(&extract_inner(raw_html, open_end, &name))));
        }
        i = open_end;
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn state_html(state: &Value) -> String {
        // double-encoded: JS string literal holding JSON text
        let inner = serde_json::to_string(state).unwrap();
        format!("<script>window.__PRERENDERED_STATE__ = {};</script>", serde_json::to_string(&inner).unwrap())
    }

    fn jsonld_html(ld: &Value) -> String {
        format!("<script type=\"application/ld+json\">{}</script>", ld)
    }

    fn seller<'a>(extras: &'a DetailExtras) -> &'a Map<String, Value> {
        let m = extras.seller.as_ref().expect("seller present").as_object().expect("seller object");
        assert_eq!(m.len(), 6, "seller must have exactly 6 keys");
        for k in ["name", "rating", "reviews", "registered", "ads_count", "verified"] {
            assert!(m.contains_key(k), "missing seller key {k}");
        }
        m
    }

    #[test]
    fn r1_01_inline_detail_fixture() {
        // Self-contained replica of the OLX detail page shape (double-encoded
        // __PRERENDERED_STATE__ plus data-testid markup): the old file-based fixture
        // (../proto/fixtures/olx_detail_sample.html) is absent in this worktree/CI.
        let state = json!({"ad": {"ad": {
            "id": 930611484,
            "title": "AMD Ryzen 5 5600 новий",
            "createdTime": "2026-08-01T21:06:08+03:00",
            "lastRefreshTime": "2026-12-01T00:18:24+02:00",
            "itemCondition": "Нове",
            "params": [
                {"key": "subcategory", "name": "Типи комплектуючих", "type": "select",
                 "value": "Процесори", "normalizedValue": "protsessory"},
                {"key": "state", "name": "Стан", "type": "select",
                 "value": "Нове", "normalizedValue": "new"}
            ],
            "user": {
                "id": 123503400,
                "name": "Володимир",
                "created": "2018-01-03T12:32:38+02:00",
                "otherAdsEnabled": true
            }
        }}});
        let html = format!(
            "<!doctype html><html data-platform=\"desktop\" lang=\"uk\"><body>\
             <h4 data-testid=\"user-profile-user-name\" data-nx-name=\"H4\" class=\"css-14tb3q5\">Інше ім'я</h4>\
             <p data-testid=\"member-since\" data-nx-name=\"P3\" class=\"css-1qpj1ga\">на OLX з <span>січень 2018 р.</span></p>\
             {}</body></html>",
            state_html(&state)
        );
        let ex = extract_detail_extras(&html);
        let m = seller(&ex);
        assert_eq!(m["name"], json!("Володимир")); // state wins over HTML fallback
        assert_eq!(m["registered"], json!("2018-01-03")); // full date from state, not "2018-01"
        assert!(m["rating"].is_null() && m["reviews"].is_null());
        assert!(m["ads_count"].is_null() && m["verified"].is_null());
        assert_eq!(ex.date, "2026-08-01");
        assert_eq!(ex.condition, "new");
    }

    #[test]
    fn r1_02_other_seller_antihardcode() {
        let state = json!({"ad": {"ad": {"user": {"name": "Олена", "created": "2021-03-05T14:00:00+02:00"}}}});
        let ld = json!({
            "@type": "Product", "datePublished": "2026-10-12T09:30:00+03:00",
            "itemCondition": "https://schema.org/UsedCondition"
        });
        let ex = extract_detail_extras(&format!("{}{}", state_html(&state), jsonld_html(&ld)));
        let m = seller(&ex);
        assert_eq!(m["name"], json!("Олена"));
        assert_eq!(m["registered"], json!("2021-03-05"));
        assert!(m["rating"].is_null() && m["reviews"].is_null());
        assert!(m["ads_count"].is_null() && m["verified"].is_null());
        assert_eq!(ex.date, "2026-10-12");
        assert_eq!(ex.condition, "used");
    }

    #[test]
    fn r1_03_date_priority() {
        let full = json!({"ad": {"ad": {
            "createdTime": "2026-07-10T10:00:00+03:00", "lastRefreshTime": "2026-07-15T10:00:00+03:00"
        }}});
        let ld = json!({"@type": "Product", "datePublished": "2026-08-01T12:00:00+03:00"});
        assert_eq!(extract_detail_extras(&format!("{}{}", state_html(&full), jsonld_html(&ld))).date, "2026-08-01");
        assert_eq!(extract_detail_extras(&state_html(&full)).date, "2026-07-10");
        let refresh = json!({"ad": {"ad": {"lastRefreshTime": "2026-07-15T10:00:00+03:00"}}});
        assert_eq!(extract_detail_extras(&state_html(&refresh)).date, "2026-07-15");
        let ld_offer = json!({"@type": "Product", "offers": {"datePublished": "2026-09-09T10:00:00Z"}});
        assert_eq!(extract_detail_extras(&jsonld_html(&ld_offer)).date, "2026-09-09");
        let ld_offer_list = json!({"@type": "Product", "offers": [{"datePublished": "2026-09-11T10:00:00Z"}]});
        assert_eq!(extract_detail_extras(&jsonld_html(&ld_offer_list)).date, "2026-09-11");
        let bad_state = json!({"ad": {"ad": {"createdTime": "not-a-date", "lastRefreshTime": "2026-13-99T10:00:00+03:00"}}});
        let bad_ld = json!({"@type": "Product", "datePublished": "nope"});
        let html = format!("{}{}", state_html(&bad_state), jsonld_html(&bad_ld));
        assert_eq!(extract_detail_extras(&html).date, "");
    }

    #[test]
    fn r1_04_condition_priority() {
        for (v, want) in [
            (json!("NewCondition"), "new"), (json!("https://schema.org/NewCondition"), "new"),
            (json!("UsedCondition"), "used"), (json!("https://schema.org/UsedCondition"), "used"),
        ] {
            let html = jsonld_html(&json!({"@type": "Product", "itemCondition": v}));
            assert_eq!(extract_detail_extras(&html).condition, want);
        }
        let offers = |o: Value| extract_detail_extras(&jsonld_html(&json!({"@type": "Product", "offers": o}))).condition;
        assert_eq!(offers(json!({"itemCondition": "https://schema.org/NewCondition"})), "new");
        assert_eq!(offers(json!([{"itemCondition": "UsedCondition"}])), "used");
        let with_param = |norm: &str, ic: Option<&str>| {
            let mut ad = json!({"params": [{"key": "state", "normalizedValue": norm}]});
            if let Some(ic) = ic { ad["itemCondition"] = json!(ic); }
            extract_detail_extras(&state_html(&json!({"ad": {"ad": ad}}))).condition
        };
        assert_eq!(with_param("new", None), "new");
        assert_eq!(with_param("used", None), "used");
        assert_eq!(with_param("broken", Some("Нове")), "new"); // unknown normalizedValue ignored
        assert_eq!(with_param("broken", None), "");
        let with_ic = |ic: &str| extract_detail_extras(&state_html(&json!({"ad": {"ad": {"itemCondition": ic}}}))).condition;
        assert_eq!(with_ic("Нове"), "new");
        assert_eq!(with_ic("Вживане"), "used");
        assert_eq!(with_ic("Б/у"), "used");
        assert_eq!(with_ic("Щось інше"), "");
        assert_eq!(extract_detail_extras(&state_html(&json!({"ad": {"ad": {}}}))).condition, "");
    }

    #[test]
    fn r1_05_html_fallback() {
        let html = r#"<div><h4 data-testid="user-profile-user-name">  Володимир  </h4>
            <p data-testid="member-since">на OLX з <span>січень 2018 р.</span></p></div>"#;
        let ex = extract_detail_extras(html);
        let m = seller(&ex);
        assert_eq!(m["name"], json!("Володимир"));
        assert_eq!(m["registered"], json!("2018-01"));
        assert!(m["rating"].is_null() && m["reviews"].is_null());
        assert!(m["ads_count"].is_null() && m["verified"].is_null());
        assert_eq!(ex.date, "");
        assert_eq!(ex.condition, "");
        let html2 = r#"<h4 data-testid="user-profile-user-name">Ірина</h4>
            <p data-testid="member-since">на OLX з <span>грудень 2023 р.</span></p>"#;
        let ex2 = extract_detail_extras(html2);
        assert_eq!(seller(&ex2)["registered"], json!("2023-12"));
    }

    #[test]
    fn r1_06_merge_state_and_html() {
        let state = json!({"ad": {"ad": {"user": {"name": "Іван", "created": "2019-05-14T08:00:00+03:00"}}}});
        let html = format!("{}<p data-testid=\"member-since\">на OLX з травень 2019 р.</p>", state_html(&state));
        let ex = extract_detail_extras(&html);
        let m = seller(&ex);
        assert_eq!(m["name"], json!("Іван"));
        assert_eq!(m["registered"], json!("2019-05-14")); // state date not overwritten by YYYY-MM
        let state2 = json!({"ad": {"ad": {"user": {"name": "Іван"}}}});
        let html2 = format!(
            "{}<h4 data-testid=\"user-profile-user-name\">Інший</h4>\
             <p data-testid=\"member-since\">на OLX з травень 2019 р.</p>", state_html(&state2)
        );
        let ex2 = extract_detail_extras(&html2);
        let m2 = seller(&ex2);
        assert_eq!(m2["name"], json!("Іван")); // state priority
        assert_eq!(m2["registered"], json!("2019-05"));
    }

    #[test]
    fn r1_07_invalid_registered_dates() {
        let state = json!({"ad": {"ad": {"user": {"name": "Оксана", "created": "березень 2021"}}}});
        let ex = extract_detail_extras(&state_html(&state));
        let m = seller(&ex);
        assert_eq!(m["name"], json!("Оксана"));
        assert!(m["registered"].is_null());
        let html = r#"<h4 data-testid="user-profile-user-name">Оксана</h4>
            <p data-testid="member-since">давно на сайті</p>"#;
        let ex2 = extract_detail_extras(html);
        let m2 = seller(&ex2);
        assert_eq!(m2["name"], json!("Оксана"));
        assert!(m2["registered"].is_null());
    }

    #[test]
    fn r1_08_blank_name() {
        for bad in [json!(""), json!("   "), Value::Null] {
            let state = json!({"ad": {"ad": {"user": {"name": bad, "created": "2020-02-03T10:00:00+02:00"}}}});
            assert!(extract_detail_extras(&state_html(&state)).seller.is_none());
        }
        let html = r#"<h4 data-testid="user-profile-user-name">   </h4>
            <p data-testid="member-since">на OLX з січень 2018 р.</p>"#;
        assert!(extract_detail_extras(html).seller.is_none());
    }

    #[test]
    fn r1_09_missing_seller_removed() {
        for html in ["", "<html><body><h1>OLX</h1></body></html>", "<p>Це оголошення більше не доступне</p>"] {
            let ex = extract_detail_extras(html);
            assert!(ex.seller.is_none());
            assert_eq!(ex.date, "");
            assert_eq!(ex.condition, "");
        }
    }

    #[test]
    fn r1_10_broken_json() {
        let state = json!({"ad": {"ad": {
            "user": {"name": "Іван", "created": "2023-04-05T10:00:00+03:00"},
            "createdTime": "2026-02-03T10:00:00+03:00"
        }}});
        let html = format!("<script type=\"application/ld+json\">{{broken</script>{}", state_html(&state));
        let ex = extract_detail_extras(&html);
        let m = seller(&ex);
        assert_eq!(m["name"], json!("Іван"));
        assert_eq!(m["registered"], json!("2023-04-05"));
        assert_eq!(ex.date, "2026-02-03");
        let ld = json!({
            "@type": "Product", "datePublished": "2026-03-04T10:00:00+03:00",
            "itemCondition": "https://schema.org/UsedCondition"
        });
        let html2 = format!("<script>window.__PRERENDERED_STATE__ = \"{{broken\";</script>{}", jsonld_html(&ld));
        let ex2 = extract_detail_extras(&html2);
        assert!(ex2.seller.is_none());
        assert_eq!(ex2.date, "2026-03-04");
        assert_eq!(ex2.condition, "used");
        // not double encoded (raw object literal) -> state ignored, JSON-LD still parsed
        let html3 = format!(
            "<script>window.__PRERENDERED_STATE__ = {{\"ad\":{{\"ad\":{{\"user\":{{\"name\":\"X\"}}}}}}}};</script>{}",
            jsonld_html(&ld)
        );
        let ex3 = extract_detail_extras(&html3);
        assert!(ex3.seller.is_none());
        assert_eq!(ex3.date, "2026-03-04");
        assert_eq!(ex3.condition, "used");
    }

    #[test]
    fn r1_11_numeric_invariants() {
        let html = r#"<h4 data-testid="user-profile-user-name">Марія</h4>
            <span data-testid="seller-rating">4,8</span>
            <span data-testid="reviews-count">17</span>
            <span data-testid="ads-count">5</span>
            <span data-testid="verified-badge">Так</span>"#;
        let ex = extract_detail_extras(html);
        let m = seller(&ex);
        assert_eq!(m["name"], json!("Марія"));
        assert!(m["rating"].is_f64() && m["rating"].as_f64().unwrap() >= 0.0 && m["rating"].as_f64().unwrap() <= 5.0);
        assert!((m["rating"].as_f64().unwrap() - 4.8).abs() < 1e-9);
        assert!(m["reviews"].is_i64() && m["reviews"].as_i64().unwrap() == 17);
        assert!(m["ads_count"].is_i64() && m["ads_count"].as_i64().unwrap() == 5);
        assert!(m["verified"].is_boolean() && m["verified"].as_bool().unwrap());
        // missing markup -> strictly null (not 0/false)
        let ex2 = extract_detail_extras(r#"<h4 data-testid="user-profile-user-name">Марія</h4>"#);
        let m2 = seller(&ex2);
        assert!(m2["rating"].is_null() && m2["reviews"].is_null());
        assert!(m2["ads_count"].is_null() && m2["verified"].is_null());
        // out-of-range / negative values rejected
        let ex3 = extract_detail_extras(r#"<h4 data-testid="user-profile-user-name">Марія</h4>
               <span data-testid="seller-rating">7,5</span>
               <span data-testid="reviews-count">-3</span>"#);
        let m3 = seller(&ex3);
        assert!(m3["rating"].is_null() && m3["reviews"].is_null());
        let state = json!({"ad": {"ad": {"user": {"name": "Марія", "rating": 9.0, "reviews": -1, "verified": "yes"}}}});
        let ex4 = extract_detail_extras(&state_html(&state));
        let m4 = seller(&ex4);
        assert!(m4["rating"].is_null() && m4["reviews"].is_null() && m4["verified"].is_null());
    }
}
