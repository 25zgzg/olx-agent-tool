// HTTP layer: port of fetch_url / FetchResponse / _charset_from_headers from web_agent_tool.py.
// ureq handles gzip + redirects + TLS; the Python urllib-specific pieces (custom redirect
// handler, manual decompression, charset sniffing) are simplified: bodies are decoded as
// UTF-8 with replacement, charset is taken from the Content-Type header only.

use std::io::Read;
use std::time::{Duration, Instant};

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

#[derive(Debug)]
pub struct FetchError {
    pub code: String, // ToolError code: BOT_BLOCKED / HTTP_403 / HTTP_429 / HTTP_<n> / NETWORK_ERROR / RESPONSE_TOO_LARGE / BAD_URL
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

fn retry_delay_ms(attempt: i32) -> Duration {
    // time.sleep(min(0.4 * (attempt + 1), 3.0))
    let d = 0.4 * (attempt as f64 + 1.0);
    Duration::from_secs_f64(d.min(3.0))
}

fn make_agent(timeout_secs: u64) -> ureq::Agent {
    ureq::AgentBuilder::new()
        .timeout_connect(Duration::from_secs(timeout_secs))
        .timeout_read(Duration::from_secs(timeout_secs))
        .redirects(5)
        .build()
}

/// Port of fetch_url: GET with DEFAULT_HEADERS, retries on 429/5xx/network errors,
/// 5 MB body cap, anti-bot detection on 2xx HTML bodies and on error responses.
pub fn fetch_url(url: &str, timeout_secs: u64, retries: i32, max_bytes: usize) -> Result<FetchResponse, FetchError> {
    if url.is_empty() {
        return Err(FetchError::new("BAD_URL", "empty url", None));
    }
    let retries = retries.max(0) as i32;
    let agent = make_agent(timeout_secs);
    let mut last_err: Option<FetchError> = None;

    for attempt in 0..=retries {
        let t0 = Instant::now();
        let req = agent.get(url).set("User-Agent", DEFAULT_UA).set("Accept", DEFAULT_ACCEPT).set("Accept-Language", DEFAULT_ACCEPT_LANGUAGE);

        match req.call() {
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
                    std::thread::sleep(retry_delay_ms(attempt));
                    continue;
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
                    std::thread::sleep(retry_delay_ms(attempt));
                    continue;
                }
                return Err(last_err.unwrap());
            }
        }
    }
    Err(last_err.unwrap_or_else(|| FetchError::new("NETWORK_ERROR", format!("Request failed after retries: {}", url), None)))
}