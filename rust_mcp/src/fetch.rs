// HTTP layer: port of fetch_url / FetchResponse / _charset_from_headers / validate_url /
// _SafeRedirectHandler / _is_forbidden_ip from web_agent_tool.py.
// ureq handles gzip + TLS; bodies are decoded as UTF-8 with replacement, charset is taken
// from the Content-Type header only. Redirects are followed manually (agent is built with
// redirects(0)) so every hop passes the SSRF gate: http/https scheme only, olx.ua / *.olx.ua
// allowlist, no embedded credentials, and no private/loopback/link-local/multicast/
// unspecified/CGNAT/IPv4-mapped IPs (checked after DNS resolution for hostnames).
// Retries honor the server's Retry-After header (integer seconds, capped at
// RETRY_AFTER_MAX_SECS). Python ignores Retry-After; honoring it is a
// deliberate Rust-only behavior. ureq agents are cached per timeout so
// TCP/TLS connections are reused across requests instead of handshaking a
// fresh connection for every fetch.

use std::collections::{HashMap, HashSet};
use std::io::Read;
use std::net::{IpAddr, ToSocketAddrs};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};
use url::Url;

pub const DEFAULT_UA: &str = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";
const DEFAULT_ACCEPT: &str = "text/html,application/xhtml+xml,application/json,application/xml;q=0.9,*/*;q=0.8";
const DEFAULT_ACCEPT_LANGUAGE: &str = "uk-UA,uk;q=0.9,en-US;q=0.8,en;q=0.7";

// BOT_CHALLENGE_RE (lowercased substrings): cf-browser-verification | challenge-platform |
// "just a moment..." | g-recaptcha | hcaptcha
const BOT_CHALLENGE_TOKENS: &[&str] = &[
    "cf-browser-verification",
    "challenge-platform",
    "just a moment...",
    "g-recaptcha",
    "hcaptcha",
];

/// Max redirects followed per request (Python `max_redirects=5`).
const MAX_REDIRECTS: u32 = 5;

#[derive(Debug)]
pub struct FetchError {
    pub code: String, // ToolError code: BOT_BLOCKED / HTTP_403 / HTTP_429 / HTTP_<n> / NETWORK_ERROR / RESPONSE_TOO_LARGE / BAD_URL / INVALID_URL / INVALID_SCHEME / SSRF_BLOCKED / DNS_ERROR / TOO_MANY_REDIRECTS / REDIRECT_LOOP
    pub message: String,
    pub status: Option<u16>,
}

impl FetchError {
    pub fn new(code: &str, message: impl Into<String>, status: Option<u16>) -> Self {
        Self { code: code.to_string(), message: message.into(), status }
    }
    pub fn is_bot_blocked(&self) -> bool {
        self.code == "BOT_BLOCKED"
    }
    pub fn is_403(&self) -> bool {
        self.code == "HTTP_403" || self.status == Some(403)
    }
}

impl std::fmt::Display for FetchError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}: {}", self.code, self.message)
    }
}

impl std::error::Error for FetchError {}

pub struct FetchResponse {
    pub url: String,
    pub final_url: String,
    pub status: u16,
    pub content_type: String,
    pub body: String, // utf-8 with replacement (Python _decode_body fallback tier)
    pub elapsed_ms: f64,
    pub charset: String,
}

fn charset_from_content_type(ctype: &str) -> String {
    // _META_CHARSET_RE: charset\s*=\s*["']?\s*([A-Za-z0-9_\-:.]+), case-insensitive
    let lower = ctype.to_ascii_lowercase();
    let idx = match lower.find("charset") {
        Some(i) => i,
        None => return String::new(),
    };
    let rest = &lower[idx + "charset".len()..];
    let rest = rest.trim_start_matches(['=', ' ', '\t', '"', '\'']);
    let mut out = String::new();
    for ch in rest.chars() {
        if ch.is_ascii_alphanumeric() || ch == '-' || ch == '_' || ch == ':' || ch == '.' {
            out.push(ch);
        } else {
            break;
        }
    }
    out
}

fn bot_blocked_in_sample(sample: &str) -> bool {
    let lower = sample.to_ascii_lowercase();
    BOT_CHALLENGE_TOKENS.iter().any(|t| lower.contains(t))
}

// Upper bound (seconds) for a server-provided Retry-After. The stdio loop is
// single-threaded, so a long server-supplied sleep stalls every other request:
// 5s keeps that bounded (a request retries at most once, so the worst case is
// ~5s instead of ~60s). Deliberate Rust-only behavior: Python ignores
// Retry-After entirely.
const RETRY_AFTER_MAX_SECS: u64 = 5;

/// Parse a Retry-After header value. Only the integer-seconds form is
/// supported (the HTTP-date form gives None); values are clamped to
/// RETRY_AFTER_MAX_SECS. Missing, empty, non-numeric, negative and overflowed
/// values give None.
fn retry_after_secs(header: Option<&str>) -> Option<u64> {
    let v = header?.trim();
    if v.is_empty() {
        return None;
    }
    let secs: u64 = v.parse().ok()?;
    Some(secs.min(RETRY_AFTER_MAX_SECS))
}

fn retry_delay_ms(attempt: i32, retry_after: Option<u64>) -> Duration {
    // Linear backoff, unchanged from the Python port:
    // time.sleep(min(0.4 * (attempt + 1), 3.0)), clamped at 0 for safety.
    let linear = Duration::from_secs_f64((0.4 * (attempt as f64 + 1.0)).clamp(0.0, 3.0));
    match retry_after {
        // A server-specified wait wins when it is longer than the linear
        // backoff; otherwise the linear schedule applies.
        Some(secs) => linear.max(Duration::from_secs(secs)),
        None => linear,
    }
}

fn make_agent(timeout_secs: u64) -> ureq::Agent {
    ureq::AgentBuilder::new()
        .timeout_connect(Duration::from_secs(timeout_secs))
        .timeout_read(Duration::from_secs(timeout_secs))
        .redirects(0) // redirects are followed manually (see redirect_hop) so each hop
                      // can pass the SSRF validation
        .build()
}

// Shared agents: the server process is long-lived, so keep one ureq::Agent
// (and its connection pool) per distinct timeout_secs instead of handshaking
// a new TLS connection for every request. ureq::Agent shares its config and
// state through Arc internally, so every handle from this cache hits the same
// pool. The mutex poison is intentionally recovered (into_inner): a panicking
// request must not disable HTTP for the rest of the server's life.
fn agent_cache() -> &'static Mutex<HashMap<u64, Arc<ureq::Agent>>> {
    static CACHE: OnceLock<Mutex<HashMap<u64, Arc<ureq::Agent>>>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(HashMap::new()))
}

/// Agent for `timeout_secs`, cached per timeout value (see agent_cache).
fn agent_for(timeout_secs: u64) -> Arc<ureq::Agent> {
    let mut cache = agent_cache().lock().unwrap_or_else(|e| e.into_inner());
    cache
        .entry(timeout_secs)
        .or_insert_with(|| Arc::new(make_agent(timeout_secs)))
        .clone()
}

/// Number of distinct cached agents (test hook for the cache behaviour).
#[cfg(test)]
fn cached_agent_count() -> usize {
    agent_cache().lock().unwrap_or_else(|e| e.into_inner()).len()
}

// ---------------------------------------------------------------------------
// SSRF protection (port of _is_forbidden_ip / validate_url from web_agent_tool.py)
// ---------------------------------------------------------------------------

// Networks from the Python 3.14 ipaddress constants (_private_networks, _loopback_network,
// _linklocal_network, _multicast_network, _reserved_network) verified with python3; the only
// deviation from _is_forbidden_ip is 100.64.0.0/10 (CGNAT), blocked per task requirement
// (Python allows it). All literals generated from verified ipaddress output — no hand math.
const V4_FORBIDDEN: &[(u32, u8)] = &[
    (0x00000000, 8),  // 0.0.0.0/8
    (0x0a000000, 8),  // 10.0.0.0/8
    (0x64400000, 10), // 100.64.0.0/10 (CGNAT; user override, Python allows)
    (0x7f000000, 8),  // 127.0.0.0/8
    (0xa9fe0000, 16), // 169.254.0.0/16
    (0xac100000, 12), // 172.16.0.0/12
    (0xc0000000, 24), // 192.0.0.0/24
    (0xc00000aa, 31), // 192.0.0.170/31
    (0xc0000200, 24), // 192.0.2.0/24
    (0xc0a80000, 16), // 192.168.0.0/16
    (0xc6120000, 15), // 198.18.0.0/15
    (0xc6336400, 24), // 198.51.100.0/24
    (0xcb007100, 24), // 203.0.113.0/24
    (0xe0000000, 4),  // 224.0.0.0/4
    (0xf0000000, 4),  // 240.0.0.0/4
    (0xffffffff, 32), // 255.255.255.255/32
];

const V4_EXCEPT: &[(u32, u8)] = &[
    (0xc0000009, 32), // 192.0.0.9/32
    (0xc000000a, 32), // 192.0.0.10/32
];

// V6 networks from the Python 3.14 ipaddress constants (_private_networks, _linklocal_network,
// _multicast_network, _reserved_network) plus ::1/128, verified with python3. The ::ffff:0:0/96
// entry (listed by Python as ::ffff:0.0.0.0/96 in _private_networks) is enforced unconditionally:
// IPv4-mapped addresses are rejected without delegating to the mapped v4 (task requirement).
const V6_FORBIDDEN: &[(u128, u8)] = &[
    (0x00000000000000000000000000000000, 8),   // ::/8
    (0x00000000000000000000000000000000, 128), // ::/128
    (0x00000000000000000000000000000001, 128), // ::1/128
    (0x00000000000000000000ffff00000000, 96),  // ::ffff:0:0/96 (IPv4-mapped; rejected
                                              // unconditionally, no v4 delegation)
    (0x0064ff9b000100000000000000000000, 48),  // 64:ff9b:1::/48
    (0x01000000000000000000000000000000, 8),   // 100::/8
    (0x01000000000000000000000000000000, 64),  // 100::/64
    (0x02000000000000000000000000000000, 7),   // 200::/7
    (0x04000000000000000000000000000000, 6),   // 400::/6
    (0x08000000000000000000000000000000, 5),   // 800::/5
    (0x10000000000000000000000000000000, 4),   // 1000::/4
    (0x20010000000000000000000000000000, 23),  // 2001::/23
    (0x20010db8000000000000000000000000, 32),  // 2001:db8::/32
    (0x20020000000000000000000000000000, 16),  // 2002::/16
    (0x3fff0000000000000000000000000000, 20),  // 3fff::/20
    (0x40000000000000000000000000000000, 3),   // 4000::/3
    (0x60000000000000000000000000000000, 3),   // 6000::/3
    (0x80000000000000000000000000000000, 3),   // 8000::/3
    (0xa0000000000000000000000000000000, 3),   // a000::/3
    (0xc0000000000000000000000000000000, 3),   // c000::/3
    (0xe0000000000000000000000000000000, 4),   // e000::/4
    (0xf0000000000000000000000000000000, 5),   // f000::/5
    (0xf8000000000000000000000000000000, 6),   // f800::/6
    (0xfc000000000000000000000000000000, 7),   // fc00::/7
    (0xfe000000000000000000000000000000, 9),   // fe00::/9
    (0xfe800000000000000000000000000000, 10),  // fe80::/10
    (0xff000000000000000000000000000000, 8),   // ff00::/8
];

// Private-network exceptions from the Python 3.14 ipaddress constants
// (_private_networks_exceptions), verified with python3: these addresses inside
// 2001::/23 stay reachable.
const V6_EXCEPT: &[(u128, u8)] = &[
    (0x20010001000000000000000000000001, 128), // 2001:1::1/128
    (0x20010001000000000000000000000002, 128), // 2001:1::2/128
    (0x20010003000000000000000000000000, 32),  // 2001:3::/32
    (0x20010004011200000000000000000000, 48),  // 2001:4:112::/48
    (0x20010020000000000000000000000000, 28),  // 2001:20::/28
    (0x20010030000000000000000000000000, 28),  // 2001:30::/28
];

fn contains_v4(addr: u32, table: &[(u32, u8)]) -> bool {
    table.iter().any(|&(net, prefix)| (addr >> (32 - prefix)) == (net >> (32 - prefix)))
}

fn contains_v6(addr: u128, table: &[(u128, u8)]) -> bool {
    table.iter().any(|&(net, prefix)| (addr >> (128 - prefix)) == (net >> (128 - prefix)))
}

/// True for IPs that must never be requested: private, loopback, link-local, multicast,
/// unspecified, CGNAT, and IPv4-mapped ::ffff:0:0/96 addresses.
pub fn is_forbidden_ip(ip: &IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => contains_v4(u32::from(*v4), V4_FORBIDDEN) && !contains_v4(u32::from(*v4), V4_EXCEPT),
        IpAddr::V6(v6) => contains_v6(u128::from(*v6), V6_FORBIDDEN) && !contains_v6(u128::from(*v6), V6_EXCEPT),
    }
}

/// True for http(s) hosts olx.ua or a *.olx.ua subdomain (same rule as urls::is_olx_url).
fn is_olx_host(host: &str) -> bool {
    let h = host.to_ascii_lowercase();
    h == "olx.ua" || h.ends_with(".olx.ua")
}

/// True when the lowercased host is an exact, case-insensitive match for one of the
/// extra allowlisted hosts (no wildcards, no implicit subdomains).
fn is_extra_host(host_l: &str, extra_hosts: &[&str]) -> bool {
    extra_hosts.iter().any(|e| e.trim().eq_ignore_ascii_case(host_l))
}

/// Human-readable description of the effective allowlist for error messages.
fn allowlist_desc(extra_hosts: &[&str]) -> String {
    let extras: Vec<&str> = extra_hosts.iter().map(|e| e.trim()).filter(|e| !e.is_empty()).collect();
    if extras.is_empty() {
        "olx.ua / *.olx.ua only".to_string()
    } else {
        format!("olx.ua / *.olx.ua or extra hosts: {}", extras.join(", "))
    }
}

/// Full URL validation except DNS resolution. Returns the normalized URL (scheme and host
/// lowercased, default port and fragment stripped) plus the (host, port) pair that still
/// needs a DNS lookup, or None when the host is an IP literal.
/// Port of validate_url from web_agent_tool.py + the olx.ua host allowlist.
fn validate_url_host(url: &str) -> Result<(String, Option<(String, u16)>), FetchError> {
    validate_url_host_allowed(url, &[])
}

/// Like validate_url_host, but additionally allows the exact hosts in `extra_hosts`.
fn validate_url_host_allowed(url: &str, extra_hosts: &[&str]) -> Result<(String, Option<(String, u16)>), FetchError> {
    let trimmed = url.trim();
    if trimmed.is_empty() {
        return Err(FetchError::new("INVALID_URL", "URL is empty", None));
    }
    let lower = trimmed.to_ascii_lowercase();
    if !lower.starts_with("http://") && !lower.starts_with("https://") {
        return Err(FetchError::new("INVALID_SCHEME", format!("Unsupported URL scheme: {}", trimmed), None));
    }
    let parsed = Url::parse(trimmed)
        .map_err(|e| FetchError::new("INVALID_URL", format!("Malformed URL {}: {}", trimmed, e), None))?;
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err(FetchError::new("INVALID_URL", "Embedded credentials in URL are not allowed", None));
    }
    let host = parsed.host_str().unwrap_or("");
    if host.is_empty() {
        return Err(FetchError::new("INVALID_URL", format!("Missing hostname in URL: {}", trimmed), None));
    }
    let host_l = host.to_ascii_lowercase();
    if !is_olx_host(&host_l) && !is_extra_host(&host_l, extra_hosts) {
        return Err(FetchError::new(
            "SSRF_BLOCKED",
            format!("Host {} is not allowed ({})", host_l, allowlist_desc(extra_hosts)),
            None,
        ));
    }
    if host_l == "localhost" || host_l == "localhost.localdomain" || host_l.ends_with(".local") {
        return Err(FetchError::new("SSRF_BLOCKED", format!("Blocked local hostname: {}", host_l), None));
    }
    let port = parsed.port_or_known_default().unwrap_or(if parsed.scheme() == "https" { 443 } else { 80 });
    // normalize: url crate already lowercases scheme/host and strips default ports; drop fragment
    let mut out = parsed.to_string();
    if let Some(i) = out.find('#') {
        out.truncate(i);
    }
    // IP-literal hosts are checked directly, without DNS
    if let Ok(ip) = host_l.parse::<IpAddr>() {
        if is_forbidden_ip(&ip) {
            return Err(FetchError::new("SSRF_BLOCKED", format!("Blocked non-public IP: {}", ip), None));
        }
        return Ok((out, None));
    }
    Ok((out, Some((host_l, port))))
}

/// Validate a URL and resolve its host. Returns the normalized URL on success.
/// Hostnames are resolved via std ToSocketAddrs and rejected when any resolved IP is
/// forbidden (SSRF_BLOCKED); resolution failures give DNS_ERROR.
pub fn validate_url(url: &str) -> Result<String, FetchError> {
    validate_url_allowed(url, &[])
}

/// Like validate_url, but additionally allows the exact hosts in `extra_hosts`
/// (case-insensitive; no wildcards/subdomains unless explicitly listed).
fn validate_url_allowed(url: &str, extra_hosts: &[&str]) -> Result<String, FetchError> {
    let (normalized, dns_target) = if extra_hosts.is_empty() {
        validate_url_host(url)?
    } else {
        validate_url_host_allowed(url, extra_hosts)?
    };
    if let Some((host, port)) = dns_target {
        let addrs = (host.as_str(), port)
            .to_socket_addrs()
            .map_err(|e| FetchError::new("DNS_ERROR", format!("Cannot resolve host {}: {}", host, e), None))?;
        for a in addrs {
            let ip = a.ip();
            if is_forbidden_ip(&ip) {
                return Err(FetchError::new("SSRF_BLOCKED", format!("Host {} resolved to forbidden IP {}", host, ip), None));
            }
        }
    }
    Ok(normalized)
}

/// One redirect hop: cap, Location join, per-hop validation, loop detection.
/// `hops` is the number of redirects already followed on this chain; `validate` is the
/// validation function applied to the resolved target (validate_url in production,
/// validate_url_host-based wrapper in offline tests).
fn redirect_hop(
    current_url: &str,
    location: &str,
    hops: u32,
    status: u16,
    visited: &mut HashSet<String>,
    validate: &dyn Fn(&str) -> Result<String, FetchError>,
) -> Result<String, FetchError> {
    if hops >= MAX_REDIRECTS {
        return Err(FetchError::new("TOO_MANY_REDIRECTS", format!("Exceeded {} redirects", MAX_REDIRECTS), Some(status)));
    }
    let joined = Url::parse(current_url)
        .and_then(|u| u.join(location.trim()))
        .map_err(|e| FetchError::new("INVALID_URL", format!("Malformed redirect Location {:?}: {}", location, e), None))?;
    let target = validate(&joined.to_string())?;
    if visited.contains(&target) {
        return Err(FetchError::new("REDIRECT_LOOP", format!("Redirect loop detected at {}", target), Some(status)));
    }
    visited.insert(target.clone());
    Ok(target)
}

/// Port of fetch_url: GET with DEFAULT_HEADERS, retries on 429/5xx/network errors,
/// 5 MB body cap, anti-bot detection on 2xx HTML bodies and on error responses.
/// SSRF-guarded: the URL is validated before the first request and every redirect hop
/// is validated before it is followed (see validate_url / redirect_hop).
pub fn fetch_url(url: &str, timeout_secs: u64, retries: i32, max_bytes: usize) -> Result<FetchResponse, FetchError> {
    fetch_url_allowed(url, &[], timeout_secs, retries, max_bytes)
}

/// Like fetch_url, but additionally allows the exact hosts in `extra_hosts`
/// (case-insensitive; no wildcards). Redirect hops use the same extended allowlist.
pub fn fetch_url_allowed(url: &str, extra_hosts: &[&str], timeout_secs: u64, retries: i32, max_bytes: usize) -> Result<FetchResponse, FetchError> {
    if url.is_empty() {
        return Err(FetchError::new("BAD_URL", "empty url", None));
    }
    let clean_url = validate_url_allowed(url, extra_hosts)?;
    let validate_hop = |u: &str| validate_url_allowed(u, extra_hosts);
    let retries = retries.max(0) as i32;
    let agent = agent_for(timeout_secs);
    let mut last_err: Option<FetchError> = None;
    'attempt: for attempt in 0..=retries {
        let t0 = Instant::now();
        // Fresh redirect-chain state per attempt, like Python's _SafeRedirectHandler:
        // visited is seeded with the validated start URL.
        let mut current_url = clean_url.clone();
        let mut visited: HashSet<String> = HashSet::new();
        visited.insert(clean_url.clone());
        let mut hops: u32 = 0;
        loop {
            let req = agent.get(&current_url).set("User-Agent", DEFAULT_UA).set("Accept", DEFAULT_ACCEPT).set("Accept-Language", DEFAULT_ACCEPT_LANGUAGE);
            match req.call() {
                Ok(resp) if (300..399).contains(&resp.status()) => {
                    // redirects(0): a 3xx comes back here; follow it manually after validation
                    let location = match resp.header("Location") {
                        Some(l) => l.to_string(),
                        None => {
                            // 3xx without Location: treat as a plain error status
                            let code = resp.status();
                            return Err(FetchError::new(&format!("HTTP_{}", code), format!("HTTP {} at {} (redirect without Location)", code, current_url), Some(code)));
                        }
                    };
                    current_url = redirect_hop(&current_url, &location, hops, resp.status(), &mut visited, &validate_hop)?;
                    hops += 1;
                }
                Ok(resp) => {
                    let status = resp.status();
                    let ctype_full = resp.header("Content-Type").unwrap_or("").to_string();
                    let cf_mitigated = resp.header("cf-mitigated").map(|v| v.eq_ignore_ascii_case("challenge")).unwrap_or(false);
                    let final_url = resp.get_url().to_string();
                    let mut limited = resp.into_reader().take((max_bytes + 1) as u64);
                    let mut raw: Vec<u8> = Vec::new();
                    if let Err(e) = limited.read_to_end(&mut raw) {
                        return Err(FetchError::new("NETWORK_ERROR", format!("failed reading body for {}: {}", url, e), None));
                    }
                    if raw.len() > max_bytes {
                        return Err(FetchError::new("RESPONSE_TOO_LARGE", format!("Response exceeded max_bytes={}", max_bytes), Some(status)));
                    }
                    let ctype = ctype_full.split(';').next().unwrap_or("").trim().to_ascii_lowercase();
                    let charset = charset_from_content_type(&ctype_full);
                    let elapsed_ms = t0.elapsed().as_secs_f64() * 1000.0;
                    // Anti-bot challenge check on HTML bodies (2xx path)
                    if ctype.is_empty() || ctype == "text/html" || ctype == "application/xhtml+xml" {
                        let sample = String::from_utf8_lossy(&raw[..raw.len().min(4096)]).to_string();
                        if cf_mitigated || bot_blocked_in_sample(&sample) {
                            return Err(FetchError::new("BOT_BLOCKED", "Anti-bot/CAPTCHA/Cloudflare challenge detected", Some(status)));
                        }
                    }
                    let body = String::from_utf8_lossy(&raw).to_string();
                    return Ok(FetchResponse {
                        url: url.to_string(),
                        final_url,
                        status,
                        content_type: ctype,
                        body,
                        elapsed_ms: (elapsed_ms * 100.0).round() / 100.0,
                        charset,
                    });
                }
                Err(ureq::Error::Status(code, resp)) => {
                    last_err = Some(FetchError::new("HTTP_ERROR", format!("HTTP {} at {}", code, url), Some(code)));
                    if matches!(code, 429 | 500 | 502 | 503 | 504) && attempt < retries {
                        let retry_after = retry_after_secs(resp.header("Retry-After"));
                        std::thread::sleep(retry_delay_ms(attempt, retry_after));
                        continue 'attempt;
                    }
                    // read up to 2048 bytes of the error body for bot detection
                    let cf_challenge = resp.header("cf-mitigated").map(|v| v.eq_ignore_ascii_case("challenge")).unwrap_or(false);
                    let mut sample = String::new();
                    {
                        let mut limited = resp.into_reader().take(2048);
                        let mut buf: Vec<u8> = Vec::new();
                        if limited.read_to_end(&mut buf).is_ok() {
                            sample = String::from_utf8_lossy(&buf).to_string();
                        }
                    }
                    let captcha_hint = matches!(code, 403 | 429 | 503) && sample.to_ascii_lowercase().contains("captcha");
                    if cf_challenge || captcha_hint || (code == 403 && bot_blocked_in_sample(&sample)) {
                        return Err(FetchError::new("BOT_BLOCKED", format!("HTTP {} bot/Cloudflare block at {}", code, url), Some(code)));
                    }
                    if code == 403 {
                        return Err(FetchError::new("HTTP_403", format!("Access denied (HTTP 403) at {}", url), Some(403)));
                    }
                    if code == 429 {
                        return Err(FetchError::new("HTTP_429", format!("Rate limited (HTTP 429) at {}", url), Some(429)));
                    }
                    return Err(FetchError::new(&format!("HTTP_{}", code), format!("HTTP {} at {}", code, url), Some(code)));
                }
                Err(e) => {
                    // Transport error (connect/read/timeout/cert)
                    last_err = Some(FetchError::new("NETWORK_ERROR", format!("Request failed for {}: {}", url, e), None));
                    if attempt < retries {
                        std::thread::sleep(retry_delay_ms(attempt, None));
                        continue 'attempt;
                    }
                    return Err(last_err.unwrap());
                }
            }
        }
    }
    Err(last_err.unwrap_or_else(|| FetchError::new("NETWORK_ERROR", format!("Request failed after retries: {}", url), None)))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// No-DNS validation wrapper for offline tests.
    fn validate_no_dns(url: &str) -> Result<String, FetchError> {
        validate_url_host(url).map(|(normalized, _)| normalized)
    }

    #[test]
    fn forbidden_ipv4() {
        for s in ["10.1.2.3", "172.16.0.1", "172.31.255.255", "192.168.1.1", "127.0.0.1",
                  "169.254.10.20", "224.0.0.1", "239.255.255.255", "240.0.0.1", "255.255.255.255",
                  "0.0.0.0", "100.64.0.1", "100.127.255.255", "198.18.0.1", "198.19.255.255",
                  "198.51.100.1", "203.0.113.5", "192.0.2.1", "192.0.0.1", "169.254.0.1"] {
            assert!(is_forbidden_ip(&s.parse().unwrap()), "{} should be forbidden", s);
        }
        for s in ["1.1.1.1", "8.8.8.8", "93.184.216.34", "172.15.255.255", "172.32.0.1",
                  "100.63.255.255", "100.128.0.1", "192.0.0.9", "192.0.0.10", "192.0.1.1",
                  "198.17.0.1", "198.20.0.1", "198.51.101.1", "203.0.112.255", "223.255.255.254"] {
            assert!(!is_forbidden_ip(&s.parse().unwrap()), "{} should be allowed", s);
        }
    }

    #[test]
    fn forbidden_ipv6() {
        for s in ["::", "::1", "fe80::1", "fc00::1", "fd00::1", "ff02::1", "2001:db8::1", "2002::1",
                  "3fff::1", "64:ff9b::1", "64:ff9b:1::1", "100::1", "2001::1", "2001:10::1",
                  "fe00::1", "f800::1", "4000::1"] {
            assert!(is_forbidden_ip(&s.parse().unwrap()), "{} should be forbidden", s);
        }
        // IPv4-mapped is rejected unconditionally, even when the mapped v4 is public
        for s in ["::ffff:1.1.1.1", "::ffff:8.8.8.8", "::ffff:10.0.0.1", "::ffff:127.0.0.1"] {
            assert!(is_forbidden_ip(&s.parse().unwrap()), "{} should be forbidden", s);
        }
        // 2001::/23 minus the V6_EXCEPT ranges: in-range addresses stay blocked...
        for s in ["2001:10::1", "2001:1f::1", "2001:2::1"] {
            assert!(is_forbidden_ip(&s.parse().unwrap()), "{} should be forbidden", s);
        }
        // ...while the exception ranges are reachable, incl. the top of 2001:20::/28
        for s in ["2001:4860:4860::8888", "2606:4700::1", "2a00:1450::1", "2001:4860::1",
                  "2001:20::1", "2001:1::1", "2001:1::2", "2001:3::1", "2001:4:112::1", "2001:30::1",
                  "2001:20:ffff:ffff:ffff:ffff:ffff:ffff"] {
            assert!(!is_forbidden_ip(&s.parse().unwrap()), "{} should be allowed", s);
        }
    }

    #[test]
    fn validate_scheme() {
        for u in ["ftp://olx.ua/x", "//olx.ua/x", "olx.ua/x", "file:///etc/passwd"] {
            assert_eq!(validate_url_host(u).unwrap_err().code, "INVALID_SCHEME", "for {}", u);
        }
        assert!(validate_url_host("http://olx.ua/x").is_ok());
        assert!(validate_url_host("HTTPS://WWW.OLX.UA/x").is_ok());
    }

    #[test]
    fn validate_credentials_rejected() {
        for u in ["http://user:pass@olx.ua/x", "http://user@olx.ua/x", "https://user:pass@m.olx.ua/d/"] {
            assert_eq!(validate_url_host(u).unwrap_err().code, "INVALID_URL", "for {}", u);
        }
    }

    #[test]
    fn validate_allowlist() {
        for u in ["http://evil.com/x", "https://olx.ua.evil.com/x", "http://notolx.ua/x", "https://olx.ua.org/x"] {
            assert_eq!(validate_url_host(u).unwrap_err().code, "SSRF_BLOCKED", "for {}", u);
        }
        for u in ["http://olx.ua/x", "https://www.olx.ua/x", "https://m.olx.ua/d/obyavlenie/"] {
            assert!(validate_url_host(u).is_ok(), "for {}", u);
        }
    }

    #[test]
    fn validate_local_names_blocked() {
        for u in ["http://localhost/x", "http://localhost.localdomain/x", "http://intranet.local/x"] {
            assert_eq!(validate_url_host(u).unwrap_err().code, "SSRF_BLOCKED", "for {}", u);
        }
    }

    #[test]
    fn validate_normalizes() {
        let (u, dns) = validate_url_host("https://www.olx.ua:443/d/x#frag").unwrap();
        assert_eq!(u, "https://www.olx.ua/d/x");
        assert!(dns.is_some()); // hostname still needs DNS
        let (u, _) = validate_url_host("http://olx.ua:80/").unwrap();
        assert_eq!(u, "http://olx.ua/");
        let (u, _) = validate_url_host("HTTPS://M.OLX.UA/D/?q=1").unwrap();
        assert_eq!(u, "https://m.olx.ua/D/?q=1");
        assert_eq!(validate_url_host("   ").unwrap_err().code, "INVALID_URL");
    }

    #[test]
    fn redirect_hop_rules() {
        let mut visited: HashSet<String> = HashSet::new();
        visited.insert("https://www.olx.ua/uk/list/q-test/".to_string());
        // relative target within the allowlist
        assert_eq!(redirect_hop("https://www.olx.ua/uk/list/q-test/", "/d/x", 0, 302, &mut visited, &validate_no_dns).unwrap(),
                   "https://www.olx.ua/d/x");
        // loop back to the seeded start URL
        assert_eq!(redirect_hop("https://www.olx.ua/d/x", "https://www.olx.ua/uk/list/q-test/", 1, 301, &mut visited, &validate_no_dns).unwrap_err().code,
                   "REDIRECT_LOOP");
        // empty Location resolves to the current URL -> loop
        visited.insert("https://www.olx.ua/self".to_string());
        assert_eq!(redirect_hop("https://www.olx.ua/self", "", 0, 302, &mut visited, &validate_no_dns).unwrap_err().code,
                   "REDIRECT_LOOP");
        // hop cap: MAX_REDIRECTS allowed to be reached, one more is refused
        assert!(redirect_hop("https://www.olx.ua/x", "/y", MAX_REDIRECTS - 1, 302, &mut visited, &validate_no_dns).is_ok());
        assert_eq!(redirect_hop("https://www.olx.ua/y", "/z", MAX_REDIRECTS, 302, &mut visited, &validate_no_dns).unwrap_err().code,
                   "TOO_MANY_REDIRECTS");
        // off-allowlist target
        assert_eq!(redirect_hop("https://www.olx.ua/x", "http://evil.com/", 0, 302, &mut visited, &validate_no_dns).unwrap_err().code,
                   "SSRF_BLOCKED");
        // non-http scheme target
        assert_eq!(redirect_hop("https://www.olx.ua/x", "ftp://olx.ua/x", 0, 302, &mut visited, &validate_no_dns).unwrap_err().code,
                   "INVALID_SCHEME");
        // credentials in target
        assert_eq!(redirect_hop("https://www.olx.ua/x", "https://user:pass@olx.ua/y", 0, 302, &mut visited, &validate_no_dns).unwrap_err().code,
                   "INVALID_URL");
        // protocol-relative Location inherits the scheme (fresh path: /y is already visited)
        assert_eq!(redirect_hop("https://www.olx.ua/x", "//www.olx.ua/prec", 0, 302, &mut visited, &validate_no_dns).unwrap(),
                   "https://www.olx.ua/prec");
    }

    #[test]
    fn retry_after_parses_integer_seconds_and_clamps() {
        assert_eq!(retry_after_secs(None), None);
        assert_eq!(retry_after_secs(Some("5")), Some(5)); // exact cap
        assert_eq!(retry_after_secs(Some(" 7 ")), Some(5)); // clamped
        assert_eq!(retry_after_secs(Some("0")), Some(0));
        assert_eq!(retry_after_secs(Some("007")), Some(5)); // clamped
        assert_eq!(retry_after_secs(Some("30")), Some(5)); // clamped
        assert_eq!(retry_after_secs(Some("31")), Some(5)); // clamped
        assert_eq!(retry_after_secs(Some("99999")), Some(5)); // clamped
        assert_eq!(retry_after_secs(Some("99999999999999999999")), None); // overflow -> parse error
        assert_eq!(retry_after_secs(Some("-3")), None);
        assert_eq!(retry_after_secs(Some("1.5")), None);
        // u64::from_str accepts a leading '+': tolerate it like the stdlib does
        assert_eq!(retry_after_secs(Some("+5")), Some(5));
        assert_eq!(retry_after_secs(Some("")), None);
        assert_eq!(retry_after_secs(Some("   ")), None);
        assert_eq!(retry_after_secs(Some("1 2")), None);
        // HTTP-date form is not supported -> None
        assert_eq!(retry_after_secs(Some("Wed, 21 Oct 2015 07:28:00 GMT")), None);
        assert_eq!(retry_after_secs(Some("abc")), None);
    }

    #[test]
    fn retry_delay_linear_backoff_unchanged() {
        assert_eq!(retry_delay_ms(0, None), Duration::from_millis(400));
        assert_eq!(retry_delay_ms(1, None), Duration::from_millis(800));
        assert_eq!(retry_delay_ms(6, None), Duration::from_millis(2800));
        assert_eq!(retry_delay_ms(10, None), Duration::from_secs(3)); // 3.0s cap
        assert_eq!(retry_delay_ms(1000, None), Duration::from_secs(3)); // cap holds
        assert_eq!(retry_delay_ms(-5, None), Duration::from_secs(0)); // clamped at 0
    }

    #[test]
    fn retry_delay_uses_server_retry_after_when_longer() {
        assert_eq!(retry_delay_ms(0, Some(5)), Duration::from_secs(5));
        assert_eq!(retry_delay_ms(2, Some(4)), Duration::from_secs(4));
        // the cap is the longest server wait that can reach retry_delay_ms
        assert_eq!(retry_delay_ms(0, Some(RETRY_AFTER_MAX_SECS)), Duration::from_secs(5));
        // linear backoff wins when the server value is shorter
        assert_eq!(retry_delay_ms(10, Some(1)), Duration::from_secs(3));
        assert_eq!(retry_delay_ms(0, Some(0)), Duration::from_millis(400));
    }

    #[test]
    fn retry_after_unicode_and_whitespace_edges() {
        // Arabic-Indic five (U+0665): u64 parsing accepts ASCII digits only.
        assert_eq!(retry_after_secs(Some("\u{0665}")), None);
        assert_eq!(retry_after_secs(Some("\u{0665}\u{0665}")), None);
        // U+00A0 (NBSP) has the White_Space property, so str::trim removes
        // it and the remaining digits parse normally.
        assert_eq!(retry_after_secs(Some("5\u{00A0}")), Some(5));
        assert_eq!(retry_after_secs(Some("\u{00A0}5")), Some(5));
    }

    #[test]
    fn retry_after_zero_padding_u64_max_and_negative_zero() {
        // leading zeros parse like the stdlib does
        assert_eq!(retry_after_secs(Some("00005")), Some(5));
        // u64::MAX parses, then clamps to the 5s cap
        assert_eq!(retry_after_secs(Some("18446744073709551615")), Some(5));
        // "-0": u64 parsing rejects the minus sign -> parse error -> None
        assert_eq!(retry_after_secs(Some("-0")), None);
    }

    #[test]
    fn retry_delay_i32_max_does_not_overflow() {
        // 0.4 * (i32::MAX + 1) is plain f64 math (no overflow) and the 3.0s
        // cap keeps the delay exact.
        assert_eq!(retry_delay_ms(i32::MAX, None), Duration::from_secs(3));
    }

    #[test]
    fn retry_delay_server_wait_and_linear_cap_interaction() {
        // the full server wait wins over the first linear step
        assert_eq!(retry_delay_ms(0, Some(5)), Duration::from_secs(5));
        // linear 0.4*8 = 3.2 -> clamped to 3.0s, which beats the server's 2s
        assert_eq!(retry_delay_ms(7, Some(2)), Duration::from_secs(3));
    }

    #[test]
    fn retry_after_max_secs_constant_is_5() {
        assert_eq!(RETRY_AFTER_MAX_SECS, 5);
    }

    #[test]
    fn agent_for_caches_one_agent_per_timeout() {
        let a1 = agent_for(15);
        let a2 = agent_for(15);
        assert!(Arc::ptr_eq(&a1, &a2), "same timeout must reuse the cached agent");
        let b = agent_for(20);
        assert!(!Arc::ptr_eq(&a1, &b), "different timeouts get different agents");
        // The cache is process-global and tests run in parallel threads, so
        // only a lower bound is assertable; identity proves reuse.
        assert!(cached_agent_count() >= 2);
        let a3 = agent_for(15);
        assert!(Arc::ptr_eq(&a1, &a3), "cache hit keeps the very same agent");
    }

    #[test]
    fn agent_cache_recovers_from_poison() {
        // Poison the cache mutex from a panicking thread; agent_for must still
        // work afterwards (into_inner recovery), never deadlock or panic.
        let _ = std::panic::catch_unwind(|| {
            let mut c = agent_cache().lock().unwrap();
            c.insert(999, Arc::new(make_agent(999)));
            panic!("poison the cache");
        });
        let a = agent_for(999);
        let b = agent_for(999);
        assert!(Arc::ptr_eq(&a, &b), "poisoned cache still serves the same cached agent");
        assert!(cached_agent_count() >= 1);
    }

    #[test]
    fn agent_for_zero_timeout_is_cached() {
        // Edge timeout: the cache must treat 0 like any other key.
        let a1 = agent_for(0);
        let a2 = agent_for(0);
        assert!(Arc::ptr_eq(&a1, &a2), "timeout 0 is cached and reused");
    }

    #[test]
    fn agent_for_concurrent_same_timeout_shares_one_agent() {
        // 8 threads race through a barrier into agent_for(42): no deadlock or
        // panic, and every handle is the very same cached Arc.
        let collected = Arc::new(Mutex::new(Vec::<Arc<ureq::Agent>>::new()));
        let barrier = Arc::new(std::sync::Barrier::new(8));
        std::thread::scope(|scope| {
            for _ in 0..8 {
                let collected = collected.clone();
                let barrier = barrier.clone();
                scope.spawn(move || {
                    barrier.wait();
                    let a = agent_for(42);
                    collected.lock().unwrap().push(a);
                });
            }
        });
        let agents = collected.lock().unwrap();
        assert_eq!(agents.len(), 8, "every thread got a handle");
        for a in agents.iter().skip(1) {
            assert!(Arc::ptr_eq(&agents[0], a), "concurrent agent_for(42) shares one cached agent");
        }
    }

    #[test]
    fn agent_cache_repeated_hit_does_not_grow_for_key() {
        // Repeated hits on one key must not re-create the agent. The total
        // count is process-global and other tests insert in parallel, so the
        // robust check is pointer identity; the count itself can only grow
        // (entries are never removed, and key 77 is unique to this test, so
        // the first call must add at least one entry).
        let before = cached_agent_count();
        let first = agent_for(77);
        for _ in 1..5 {
            let again = agent_for(77);
            assert!(Arc::ptr_eq(&first, &again), "cache hit keeps the very same agent");
        }
        let after = cached_agent_count();
        assert!(
            after >= before + 1,
            "the first call inserted the key-77 entry (before={}, after={})",
            before,
            after
        );
    }

    #[test]
    fn validate_extra_hosts() {
        let extra = ["bank.gov.ua"];
        // exact extra host is allowed (case-insensitive), still validated by SSRF rules
        assert!(validate_url_host_allowed("https://bank.gov.ua/NBUStatService/v1/statdirectory/exchange?json", &extra).is_ok());
        assert!(validate_url_host_allowed("https://BANK.GOV.UA/x", &extra).is_ok());
        // default allowlist is unchanged
        assert_eq!(validate_url_host("https://bank.gov.ua/x").unwrap_err().code, "SSRF_BLOCKED");
        assert_eq!(validate_url_host_allowed("https://bank.gov.ua/x", &[]).unwrap_err().code, "SSRF_BLOCKED");
        // no implicit subdomains or wildcards for extra hosts
        assert_eq!(validate_url_host_allowed("https://www.bank.gov.ua/x", &extra).unwrap_err().code, "SSRF_BLOCKED");
        assert_eq!(validate_url_host_allowed("http://evil.com/x", &extra).unwrap_err().code, "SSRF_BLOCKED");
        // scheme/credentials rules still apply to extra hosts
        assert_eq!(validate_url_host_allowed("ftp://bank.gov.ua/x", &extra).unwrap_err().code, "INVALID_SCHEME");
        assert_eq!(validate_url_host_allowed("https://u:p@bank.gov.ua/x", &extra).unwrap_err().code, "INVALID_URL");
        // olx hosts remain allowed when extra hosts are provided
        assert!(validate_url_host_allowed("https://www.olx.ua/x", &extra).is_ok());
        // blocked-host message reflects the effective allowlist
        let msg = validate_url_host_allowed("http://evil.com/x", &extra).unwrap_err().message;
        assert!(msg.contains("bank.gov.ua"), "message should mention extra host: {}", msg);
        assert!(!msg.contains("only"), "message must not claim olx-only when extras exist: {}", msg);
        let msg = validate_url_host_allowed("http://evil.com/x", &[]).unwrap_err().message;
        assert!(msg.contains("olx.ua / *.olx.ua only"), "default message: {}", msg);
    }
}