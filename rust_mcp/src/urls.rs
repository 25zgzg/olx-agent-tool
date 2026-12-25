// URL helpers: port of extract_short_id / short_id_search_url / normalize_olx_url /
// clean_olx_url / _url_is_promoted / _slug_from_olx_url / OLX host rules from web_agent_tool.py.
// No `regex` crate (not in allowed deps): short-id and slug patterns are hand-scanned.

use url::Url;

pub const OLX_API_BASE: &str = "https://www.olx.ua/api/v1/offers";

const TRACKING_PARAMS: &[&str] = &[
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "search_reason",
    "ref",
    "referrer",
    "fbclid",
    "gclid",
    "context",
    "reason",
];

/// Python's normalize_url: strip, join with base, lowercase scheme+host, drop default ports
/// and the fragment, empty path -> "/". Rust `url` crate handles port/path normalization itself.
/// Returns "" when the input cannot be parsed (Python raises ValueError; callers treat "" as failure).
pub fn normalize_url(raw_url: &str, base_url: Option<&str>) -> String {
    let raw = raw_url.trim();
    if raw.is_empty() {
        return String::new();
    }
    let joined = match base_url {
        Some(base) if !base.trim().is_empty() => match Url::parse(base.trim()) {
            Ok(bu) => match bu.join(raw) {
                Ok(u) => u,
                Err(_) => return String::new(),
            },
            Err(_) => return String::new(),
        },
        _ => match Url::parse(raw) {
            Ok(u) => u,
            Err(_) => return String::new(),
        },
    };
    let mut u = joined;
    // url crate already lowercases scheme/host and drops default ports; just ensure the fragment is gone.
    u.set_fragment(None);
    // Empty-path URLs serialize as "/" by the url crate; ensure a trailing slash for bare hosts.
    if u.path().is_empty() {
        u.set_path("/");
    }
    u.as_str().to_string()
}

/// Python's urllib.parse.unquote_plus: '+' -> space, then percent-decode.
fn decode_plus(s: &str) -> String {
    match urlencoding::decode(&s.replace('+', " ")) {
        Ok(c) => c.into_owned(),
        Err(_) => s.to_string(),
    }
}

/// -SHORT_ID_RE: -(ID[A-Za-z0-9]+)\.html, case-insensitive. Returns the ID run as-is.
pub fn extract_short_id(url: &str) -> Option<String> {
    let lower = url.to_ascii_lowercase();
    let b = lower.as_bytes();
    let mut i = 0;
    while i + 3 < b.len() {
        if b[i] == b'-' && b[i + 1] == b'i' && b[i + 2] == b'd' {
            // greedy [A-Za-z0-9]+ then backtrack until ".html" follows
            let mut run = i + 3;
            while run < b.len() && (b[run].is_ascii_alphanumeric()) {
                run += 1;
            }
            while run > i + 3 {
                let tail = &lower[run..];
                if tail.starts_with(".html") {
                    // Python group(1) = "ID" + alphanumeric run (the '-' stays outside)
                    return Some(url[i + 1..run].to_string());
                }
                run -= 1;
            }
        }
        i += 1;
    }
    None
}

/// _SLUG_RE: /([a-z0-9][a-z0-9\-]+?)-ID[A-Za-z0-9]+\.html, case-insensitive.
/// Returns the slug with '-' replaced by spaces, stripped.
/// The slug needs at least 2 chars (Python's `[a-z0-9][a-z0-9\-]+?` group).
pub fn slug_from_olx_url(url: &str) -> String {
    let lower = url.to_ascii_lowercase();
    let b = lower.as_bytes();
    let mut i = 0;
    while i < b.len() {
        if b[i] == b'/' && i + 1 < b.len() && (b[i + 1] as char).is_ascii_alphanumeric() {
            // find earliest "-id" ahead such that all chars between are [a-z0-9-]
            let mut k = i + 1;
            let mut found = None;
            while k + 3 <= b.len() {
                if b[k] == b'-' && b[k + 1] == b'i' && b[k + 2] == b'd' {
                    let between = &lower[i + 1..k];
                    if between.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-') && between.len() >= 2 {
                        // after -id: [A-Za-z0-9]+ then ".html"
                        let mut run = k + 3;
                        while run < b.len() && b[run].is_ascii_alphanumeric() {
                            run += 1;
                        }
                        let tail = &lower[run..];
                        if run > k + 3 && tail.starts_with(".html") {
                            // preserve original case (Python returns m.group(1) as matched)
                            found = Some((url[i + 1..k].to_string(), run));
                            break;
                        }
                    }
                    k += 1;
                    continue;
                }
                let c = b[k] as char;
                if !(c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-') {
                    break;
                }
                k += 1;
            }
            if let Some((slug, _)) = found {
                return slug.replace('-', " ").trim().to_string();
            }
            // restart scan past this '/' (no valid match here)
            i += 1;
            continue;
        }
        i += 1;
    }
    String::new()
}

/// _OLX_LOCALE_PATH_RE on the path: ^/d/([A-Za-z]{2})/obyavlenie(/.*)?$ (case-insensitive).
/// normalize_olx_url: /d/<locale>/obyavlenie/... -> /<locale>/obyavlenie/... (olx.ua hosts only).
pub fn normalize_olx_url(url: &str) -> String {
    if url.is_empty() {
        return String::new();
    }
    let mut parts = match Url::parse(url) {
        Ok(u) => u,
        Err(_) => return url.to_string(),
    };
    let host = parts.host_str().unwrap_or("").to_ascii_lowercase();
    if host != "olx.ua" && !host.ends_with(".olx.ua") {
        return url.to_string();
    }
    let path = parts.path().to_string();
    let lower = path.to_ascii_lowercase();
    if !lower.starts_with("/d/") {
        return url.to_string();
    }
    let rest = &path[3..];
    // <locale: 2 alpha>/<rest...> where rest starts with "/obyavlenie"
    if rest.len() < 2 || !rest[..2].chars().all(|c| c.is_ascii_alphabetic()) {
        return url.to_string();
    }
    let after_locale = &rest[2..];
    // "/obyavlenie" must be case-insensitive AND a path boundary (Python regex (/.*))
    match after_locale.get(..11) {
        Some(seg) if seg.eq_ignore_ascii_case("/obyavlenie") => {}
        _ => return url.to_string(),
    }
    let tail = &after_locale[11..];
    if !tail.is_empty() && !tail.starts_with('/') {
        return url.to_string();
    }
    let locale = rest[..2].to_ascii_lowercase();
    let new_path = format!("/{}/obyavlenie{}", locale, tail);
    parts.set_path(&new_path);
    parts.as_str().to_string()
}

/// clean_olx_url: drop tracking query params and the fragment; kept query bytes untouched.
pub fn clean_olx_url(url: &str) -> String {
    if url.is_empty() {
        return String::new();
    }
    let mut parts = match Url::parse(url) {
        Ok(u) => u,
        Err(_) => return url.to_string(),
    };
    let mut kept: Vec<String> = Vec::new();
    if let Some(q) = parts.query() {
        for seg in q.split('&') {
            if seg.is_empty() {
                continue;
            }
            let key_raw = seg.split('=').next().unwrap_or("");
            let key = decode_plus(key_raw).to_ascii_lowercase();
            if TRACKING_PARAMS.contains(&key.as_str()) {
                continue;
            }
            kept.push(seg.to_string());
        }
    }
    parts.set_fragment(None);
    if !kept.is_empty() {
        // re-attach filtered query (url crate may have re-encoded; splice raw kept segments)
        return format!("{}?{}", strip_query(parts.as_str()), kept.join("&"));
    }
    if parts.query().is_some() {
        // every param was tracking → drop the query entirely
        parts.set_query(None);
    }
    parts.as_str().to_string()
}

fn strip_query(url: &str) -> String {
    match url.find('?') {
        Some(i) => url[..i].to_string(),
        None => url.to_string(),
    }
}

/// _url_is_promoted: search_reason query value contains a `promoted` token (split on | / space).
pub fn url_is_promoted(url: &str) -> bool {
    let parts = match Url::parse(url) {
        Ok(u) => u,
        Err(_) => return false,
    };
    let query = match parts.query() {
        Some(q) => q,
        None => return false,
    };
    for seg in query.split('&') {
        let (k, v) = match seg.split_once('=') {
            Some((k, v)) => (k, v),
            None => (seg, ""),
        };
        let key = decode_plus(k);
        if !key.eq_ignore_ascii_case("search_reason") {
            continue;
        }
        let val = decode_plus(v).to_ascii_lowercase();
        let tokens: Vec<&str> = val.split(|c: char| c == '|' || c.is_whitespace()).filter(|t| !t.is_empty()).collect();
        if tokens.contains(&"promoted") {
            return true;
        }
    }
    false
}

/// True for http(s) URLs whose host is olx.ua or a *.olx.ua subdomain.
pub fn is_olx_url(url: &str) -> bool {
    match Url::parse(url) {
        Ok(u) => {
            let scheme = u.scheme();
            let host = u.host_str().unwrap_or("").to_ascii_lowercase();
            (scheme == "http" || scheme == "https") && (host == "olx.ua" || host.ends_with(".olx.ua"))
        }
        Err(_) => false,
    }
}

pub fn short_id_search_url(short_id: &str) -> String {
    format!("https://www.olx.ua/uk/list/q-{}/", short_id)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn short_id_extract() {
        assert_eq!(extract_short_id("https://www.olx.ua/uk/obyavlenie/laptop-dell-xps-13-ID11UZjS.html").as_deref(), Some("ID11UZjS"));
        assert_eq!(extract_short_id("https://www.olx.ua/d/uk/obyavlenie/x-IDiw123.html?utm_source=x").as_deref(), Some("IDiw123"));
        // "iw123" is NOT a valid short id (needs ID prefix) → None, same as Python
        assert_eq!(extract_short_id("https://www.olx.ua/d/uk/obyavlenie/x-iw123.html?utm_source=x"), None);
        // case-insensitive: -id123.html
        assert_eq!(extract_short_id("https://olx.ua/i-phone-idabc99.html").as_deref(), Some("idabc99"));
        assert_eq!(extract_short_id("https://example.com/foo.html"), None);
        assert_eq!(extract_short_id(""), None);
    }

    #[test]
    fn slug_extract() {
        assert_eq!(slug_from_olx_url("https://www.olx.ua/uk/obyavlenie/laptop-dell-xps-13-ID11UZjS.html"), "laptop dell xps 13");
        assert_eq!(slug_from_olx_url("https://example.com/nope"), "");
        // slug needs >= 2 chars (Python [a-z0-9][a-z0-9\-]+?); single char and empty don't match
        assert_eq!(slug_from_olx_url("https://www.olx.ua/uk/obyavlenie/a-ID123.html"), "");
        assert_eq!(slug_from_olx_url("https://www.olx.ua/uk/obyavlenie/-ID123.html"), "");
        assert_eq!(slug_from_olx_url("https://www.olx.ua/uk/obyavlenie/ab-ID123.html"), "ab");
        // case-insensitive "-id", original slug case preserved
        assert_eq!(slug_from_olx_url("https://www.olx.ua/uk/obyavlenie/LAPTOP-ID123.html"), "LAPTOP");
        assert_eq!(slug_from_olx_url("https://www.olx.ua/uk/obyavlenie/laptop-id123.html"), "laptop");
    }

    #[test]
    fn normalize_locale_path() {
        assert_eq!(
            normalize_olx_url("https://www.olx.ua/d/uk/obyavlenie/laptop-ID123.html"),
            "https://www.olx.ua/uk/obyavlenie/laptop-ID123.html"
        );
        // case-insensitive "/d" and "/obyavlenie" (Python re.IGNORECASE)
        assert_eq!(
            normalize_olx_url("https://www.olx.ua/D/UK/OBYAVLENIE/laptop-ID123.html"),
            "https://www.olx.ua/uk/obyavlenie/laptop-ID123.html"
        );
        // "/obyavlenie" must be a path segment boundary, not a prefix
        assert_eq!(
            normalize_olx_url("https://www.olx.ua/d/uk/obyavlenieX/ID123.html"),
            "https://www.olx.ua/d/uk/obyavlenieX/ID123.html"
        );
        // bare "/obyavlenie" (no trailing segment) still normalizes
        assert_eq!(
            normalize_olx_url("https://www.olx.ua/d/uk/obyavlenie"),
            "https://www.olx.ua/uk/obyavlenie"
        );
        // 3-letter locale is not a locale → untouched
        assert_eq!(
            normalize_olx_url("https://www.olx.ua/d/ukx/obyavlenie/x-ID1.html"),
            "https://www.olx.ua/d/ukx/obyavlenie/x-ID1.html"
        );
        // typo'd segment untouched
        assert_eq!(
            normalize_olx_url("https://www.olx.ua/d/uk/obavlenie/x-ID1.html"),
            "https://www.olx.ua/d/uk/obavlenie/x-ID1.html"
        );
        // query preserved
        assert_eq!(
            normalize_olx_url("https://www.olx.ua/d/uk/obyavlenie/x-ID1.html?utm_source=y"),
            "https://www.olx.ua/uk/obyavlenie/x-ID1.html?utm_source=y"
        );
        // non-olx host untouched
        assert_eq!(normalize_olx_url("https://example.com/d/uk/obyavlenie/x-ID1.html"), "https://example.com/d/uk/obyavlenie/x-ID1.html");
        // non-locale path untouched
        assert_eq!(normalize_olx_url("https://www.olx.ua/uk/obyavlenie/laptop-ID123.html"), "https://www.olx.ua/uk/obyavlenie/laptop-ID123.html");
    }

    #[test]
    fn clean_tracking_params() {
        let u = "https://www.olx.ua/uk/obyavlenie/x-ID1.html?utm_source=google&search_reason=organic&utm_medium=cpc";
        assert_eq!(clean_olx_url(u), "https://www.olx.ua/uk/obyavlenie/x-ID1.html");
        let u2 = "https://www.olx.ua/uk/list/q-phone/?utm_source=x#frag";
        assert_eq!(clean_olx_url(u2), "https://www.olx.ua/uk/list/q-phone/");
    }

    #[test]
    fn promoted_detection() {
        assert!(url_is_promoted("https://www.olx.ua/x?search_reason=promoted%7Corganic"));
        assert!(url_is_promoted("https://www.olx.ua/x?search_reason=promoted"));
        assert!(!url_is_promoted("https://www.olx.ua/x?search_reason=organic"));
        assert!(!url_is_promoted("https://www.olx.ua/x"));
    }

    #[test]
    fn olx_host_check() {
        assert!(is_olx_url("https://www.olx.ua/uk/list/"));
        assert!(is_olx_url("http://olx.ua/x"));
        assert!(!is_olx_url("https://evil.com/olx.ua"));
        assert!(!is_olx_url("https://olx.ua.evil.com/"));
        assert!(!is_olx_url("ftp://olx.ua/x"));
        assert!(!is_olx_url("not a url"));
    }
}