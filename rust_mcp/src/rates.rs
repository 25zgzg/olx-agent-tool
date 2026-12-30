// NBU daily FX rates (UAH per 1 USD/EUR) with env override, memory cache, disk cache
// and offline fallback. Rates are UAH per 1 unit of currency; empty currency is UAH.

use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use crate::fetch::fetch_url_allowed;

const NBU_URL: &str = "https://bank.gov.ua/NBUStatService/v1/statdirectory/exchange?json";
const NBU_HOST: &str = "bank.gov.ua";
const TTL_SECS: u64 = 6 * 3600;
const FETCH_TIMEOUT_SECS: u64 = 8;
const FETCH_MAX_BYTES: usize = 512 * 1024;
/// After a failed NBU fetch, skip network for this long (stale disk cache still served).
const FETCH_FAIL_BACKOFF_SECS: u64 = 60;

/// Monotonic suffix for tmp cache file names so concurrent in-process writes don't collide.
static TMP_SEQ: AtomicU64 = AtomicU64::new(0);

#[derive(Debug, Clone, PartialEq)]
pub struct FxRates {
    pub usd: Option<f64>,
    pub eur: Option<f64>,
    pub source: String,
    pub date: String,
}

impl FxRates {
    /// UAH per 1 unit of `cur`. Empty/whitespace is treated as UAH.
    pub fn rate_to_uah(&self, cur: &str) -> Option<f64> {
        match cur.trim().to_ascii_uppercase().as_str() {
            "" | "UAH" => Some(1.0),
            "USD" => self.usd,
            "EUR" => self.eur,
            _ => None,
        }
    }

    /// Convert `amount` from `from` to `to` (integer result, rounded half away from zero).
    /// Empty/whitespace currency codes are treated as UAH.
    pub fn convert(&self, amount: i64, from: &str, to: &str) -> Option<i64> {
        let from = from.trim().to_ascii_uppercase();
        let to = to.trim().to_ascii_uppercase();
        let from = if from.is_empty() { "UAH".to_string() } else { from };
        let to = if to.is_empty() { "UAH".to_string() } else { to };
        if from == to {
            return Some(amount);
        }
        let r_from = self.rate_to_uah(&from)?;
        let r_to = self.rate_to_uah(&to)?;
        if !(r_from > 0.0 && r_to > 0.0 && r_from.is_finite() && r_to.is_finite()) {
            return None;
        }
        Some((amount as f64 * r_from / r_to).round() as i64)
    }
}

/// Parse `normalize_currency` tool argument: None/empty -> Some("UAH");
/// `none` -> Ok(None); UAH/USD/EUR -> Ok(Some(code)); anything else -> Err.
pub fn parse_normalize_currency(raw: Option<&str>) -> Result<Option<String>, String> {
    let s = raw.unwrap_or("").trim().to_ascii_uppercase();
    if s.is_empty() {
        return Ok(Some("UAH".to_string()));
    }
    if s == "NONE" {
        return Ok(None);
    }
    if s == "UAH" || s == "USD" || s == "EUR" {
        return Ok(Some(s));
    }
    Err(format!(
        "invalid normalize_currency '{}': expected UAH, USD, EUR or none",
        raw.unwrap_or("")
    ))
}

fn valid_rate(v: f64) -> bool {
    v > 0.0 && v.is_finite()
}

/// Parse NBU `exchange?json` response. Returns None when no usable USD/EUR rate.
pub fn parse_nbu_rates(json: &str) -> Option<FxRates> {
    let parsed: serde_json::Value = serde_json::from_str(json).ok()?;
    let arr = parsed.as_array()?;
    let mut usd: Option<f64> = None;
    let mut eur: Option<f64> = None;
    let mut date = String::new();
    for entry in arr {
        let obj = match entry.as_object() {
            Some(o) => o,
            None => continue,
        };
        let cc = match obj.get("cc").and_then(|v| v.as_str()) {
            Some(s) => s.trim().to_ascii_uppercase(),
            None => continue,
        };
        let rate = match obj.get("rate").and_then(|v| v.as_f64()) {
            Some(r) if valid_rate(r) => r,
            _ => continue,
        };
        let slot = match cc.as_str() {
            "USD" => &mut usd,
            "EUR" => &mut eur,
            _ => continue,
        };
        if slot.is_some() {
            continue;
        }
        *slot = Some(rate);
        if date.is_empty() {
            if let Some(d) = obj.get("exchangedate").and_then(|v| v.as_str()) {
                date = d.trim().to_string();
            }
        }
    }
    if usd.is_none() && eur.is_none() {
        return None;
    }
    Some(FxRates { usd, eur, source: "nbu".to_string(), date })
}

fn memory_cache() -> &'static Mutex<Option<(Instant, FxRates)>> {
    static CACHE: OnceLock<Mutex<Option<(Instant, FxRates)>>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(None))
}

fn cache_lookup() -> Option<FxRates> {
    let guard = memory_cache().lock().unwrap_or_else(|e| e.into_inner());
    let (at, rates) = guard.as_ref()?;
    if at.elapsed() < Duration::from_secs(TTL_SECS) {
        Some(rates.clone())
    } else {
        None
    }
}

fn cache_store(rates: &FxRates) {
    let mut guard = memory_cache().lock().unwrap_or_else(|e| e.into_inner());
    *guard = Some((Instant::now(), rates.clone()));
}

fn last_fetch_failure() -> &'static Mutex<Option<Instant>> {
    static FAIL: OnceLock<Mutex<Option<Instant>>> = OnceLock::new();
    FAIL.get_or_init(|| Mutex::new(None))
}

/// True when the NBU network attempt is allowed after `last_failure` seen at `now`.
fn should_try_network(last_failure: Option<Instant>, now: Instant) -> bool {
    match last_failure {
        Some(at) => now.saturating_duration_since(at) >= Duration::from_secs(FETCH_FAIL_BACKOFF_SECS),
        None => true,
    }
}

fn network_allowed() -> bool {
    let guard = last_fetch_failure().lock().unwrap_or_else(|e| e.into_inner());
    should_try_network(*guard, Instant::now())
}

fn record_fetch_failure() {
    let mut guard = last_fetch_failure().lock().unwrap_or_else(|e| e.into_inner());
    *guard = Some(Instant::now());
}

fn clear_fetch_failure() {
    let mut guard = last_fetch_failure().lock().unwrap_or_else(|e| e.into_inner());
    *guard = None;
}

fn env_rate(name: &str) -> Option<f64> {
    let raw = std::env::var(name).ok()?;
    let v: f64 = raw.trim().parse().ok()?;
    if valid_rate(v) {
        Some(v)
    } else {
        None
    }
}

/// Resolve the disk cache path from env: OLX_MCP_FX_CACHE -> XDG_CACHE_HOME ->
/// HOME -> LOCALAPPDATA -> USERPROFILE. Unexpanded env loader is injectable for tests.
fn pick_cache_path(env: impl Fn(&str) -> Option<String>) -> Option<PathBuf> {
    let get = |name: &str| env(name).map(|v| v.trim().to_string()).filter(|v| !v.is_empty());
    if let Some(p) = get("OLX_MCP_FX_CACHE") {
        return Some(PathBuf::from(p));
    }
    if let Some(p) = get("XDG_CACHE_HOME") {
        return Some(PathBuf::from(p).join("olx-mcp").join("fx-rates.json"));
    }
    if let Some(h) = get("HOME") {
        return Some(PathBuf::from(h).join(".cache").join("olx-mcp").join("fx-rates.json"));
    }
    if let Some(p) = get("LOCALAPPDATA") {
        return Some(PathBuf::from(p).join("olx-mcp").join("fx-rates.json"));
    }
    if let Some(h) = get("USERPROFILE") {
        return Some(PathBuf::from(h).join(".cache").join("olx-mcp").join("fx-rates.json"));
    }
    None
}

fn disk_cache_path() -> Option<PathBuf> {
    pick_cache_path(|name| std::env::var(name).ok())
}

fn now_unix_secs() -> i64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs() as i64).unwrap_or(0)
}

/// Read the disk cache. Returns (rates, age_secs); age is saturated to i64.
fn read_disk_cache(path: &PathBuf) -> Option<(FxRates, i64)> {
    let raw = std::fs::read_to_string(path).ok()?;
    let v: serde_json::Value = serde_json::from_str(&raw).ok()?;
    let fetched_at = v.get("fetched_at").and_then(|x| x.as_i64())?;
    let usd = v.get("usd").and_then(|x| x.as_f64()).filter(|r| valid_rate(*r));
    let eur = v.get("eur").and_then(|x| x.as_f64()).filter(|r| valid_rate(*r));
    if usd.is_none() && eur.is_none() {
        return None;
    }
    let date = v.get("date").and_then(|x| x.as_str()).unwrap_or("").to_string();
    let age = now_unix_secs().saturating_sub(fetched_at);
    Some((FxRates { usd, eur, source: "disk".to_string(), date }, age))
}

/// Best-effort disk cache write (create dirs, write tmp + rename; ignore errors).
fn write_disk_cache(path: &PathBuf, rates: &FxRates) {
    let Some(parent) = path.parent() else { return };
    if std::fs::create_dir_all(parent).is_err() {
        return;
    }
    let payload = serde_json::json!({
        "fetched_at": now_unix_secs(),
        "usd": rates.usd,
        "eur": rates.eur,
        "date": rates.date,
    });
    let body = match serde_json::to_string(&payload) {
        Ok(b) => b,
        Err(_) => return,
    };
    let seq = TMP_SEQ.fetch_add(1, Ordering::Relaxed);
    let tmp = path.with_extension(format!("json.tmp.{}.{}", std::process::id(), seq));
    if std::fs::write(&tmp, body).is_err() {
        let _ = std::fs::remove_file(&tmp);
        return;
    }
    if std::fs::rename(&tmp, path).is_err() {
        let _ = std::fs::remove_file(&tmp);
    }
}

/// Merge per-currency env overrides with rates resolved from the normal chain.
/// Env wins per currency; source is "env" when only env values remain, otherwise
/// the resolved layer's source (it supplied the missing currency).
fn merge_env(env_usd: Option<f64>, env_eur: Option<f64>, resolved: Option<FxRates>) -> Option<FxRates> {
    match (env_usd, env_eur) {
        (None, None) => resolved,
        (Some(usd), Some(eur)) => Some(FxRates {
            usd: Some(usd),
            eur: Some(eur),
            source: "env".to_string(),
            date: String::new(),
        }),
        _ => {
            // Which currency is missing from env and must come from the resolved layer.
            let need_usd = env_usd.is_none();
            let supplied = resolved.as_ref().map_or(false, |r| {
                if need_usd { r.usd.is_some() } else { r.eur.is_some() }
            });
            let usd = env_usd.or_else(|| resolved.as_ref().and_then(|r| r.usd));
            let eur = env_eur.or_else(|| resolved.as_ref().and_then(|r| r.eur));
            if !supplied {
                return Some(FxRates { usd, eur, source: "env".to_string(), date: String::new() });
            }
            let r = resolved.expect("supplied implies resolved");
            Some(FxRates { usd, eur, source: r.source, date: r.date })
        }
    }
}

/// Resolve rates through the chain: memory cache -> fresh disk cache -> NBU network
/// -> stale disk fallback. A failed network fetch is backed off for FETCH_FAIL_BACKOFF_SECS.
fn resolve_rates() -> Option<FxRates> {
    // 1. in-process cache
    if let Some(hit) = cache_lookup() {
        return Some(hit);
    }

    // 2. disk cache
    let disk_path = disk_cache_path();
    let mut stale: Option<FxRates> = None;
    if let Some(path) = &disk_path {
        if let Some((rates, age)) = read_disk_cache(path) {
            if age < TTL_SECS as i64 {
                cache_store(&rates);
                return Some(rates);
            }
            stale = Some(rates);
        }
    }

    // 3. network (skipped during the failure backoff window)
    if network_allowed() {
        let fetched = fetch_url_allowed(NBU_URL, &[NBU_HOST], FETCH_TIMEOUT_SECS, 0, FETCH_MAX_BYTES)
            .ok()
            .and_then(|resp| parse_nbu_rates(&resp.body));
        match fetched {
            Some(rates) => {
                clear_fetch_failure();
                cache_store(&rates);
                if let Some(path) = &disk_path {
                    write_disk_cache(path, &rates);
                }
                return Some(rates);
            }
            None => record_fetch_failure(),
        }
    }

    // 4. stale disk fallback
    stale
}

/// Load rates: env overrides (per currency) -> memory cache -> disk cache -> NBU network
/// -> disk fallback. When only one env var is set, the other currency is resolved normally.
pub fn load_rates() -> Option<FxRates> {
    let env_usd = env_rate("OLX_MCP_FX_USD");
    let env_eur = env_rate("OLX_MCP_FX_EUR");
    if env_usd.is_some() && env_eur.is_some() {
        return merge_env(env_usd, env_eur, None);
    }
    let resolved = resolve_rates();
    merge_env(env_usd, env_eur, resolved)
}

#[cfg(test)]
mod tests {
    use super::*;

    const NBU_FIXTURE: &str = r#"[
        {"r030":840,"txt":"Долар США","rate":41.5,"cc":"USD","exchangedate":"12.12.2024"},
        {"r030":978,"txt":"Євро","rate":44.25,"cc":"EUR","exchangedate":"12.12.2024"},
        {"r030":985,"txt":"Злотий","rate":10.1,"cc":"PLN","exchangedate":"12.12.2024"}
    ]"#;

    #[test]
    fn parse_nbu_valid_both() {
        let r = parse_nbu_rates(NBU_FIXTURE).unwrap();
        assert_eq!(r.usd, Some(41.5));
        assert_eq!(r.eur, Some(44.25));
        assert_eq!(r.source, "nbu");
        assert_eq!(r.date, "12.12.2024");
    }

    #[test]
    fn parse_nbu_partial_one_currency() {
        let json = r#"[
            {"r030":978,"txt":"Євро","rate":44.25,"cc":"EUR","exchangedate":"13.12.2024"}
        ]"#;
        let r = parse_nbu_rates(json).unwrap();
        assert_eq!(r.usd, None);
        assert_eq!(r.eur, Some(44.25));
        assert_eq!(r.date, "13.12.2024");
        assert_eq!(r.source, "nbu");
    }

    #[test]
    fn parse_nbu_invalid_and_empty() {
        assert_eq!(parse_nbu_rates(""), None);
        assert_eq!(parse_nbu_rates("[]"), None);
        assert_eq!(parse_nbu_rates("not json"), None);
        assert_eq!(parse_nbu_rates("{\"usd\": 41.5}"), None);
        // non-positive rate is ignored
        let zero = r#"[{"rate":0,"cc":"USD","exchangedate":"01.01.2025"}]"#;
        assert_eq!(parse_nbu_rates(zero), None);
        let negative = r#"[{"rate":-5,"cc":"USD","exchangedate":"01.01.2025"}]"#;
        assert_eq!(parse_nbu_rates(negative), None);
        // missing fields are skipped without panicking
        let broken = r#"[{"cc":"USD"},{"rate":41.5},{"cc":"EUR","rate":"44.25"}]"#;
        assert_eq!(parse_nbu_rates(broken), None);
    }

    #[test]
    fn convert_and_rounding() {
        let r = FxRates { usd: Some(41.5), eur: Some(44.25), source: "nbu".into(), date: "12.12.2024".into() };
        // same currency, including empty shorthand for UAH
        assert_eq!(r.convert(123, "USD", "USD"), Some(123));
        assert_eq!(r.convert(500, "", "UAH"), Some(500));
        // USD -> UAH: 1 * 41.5 = 41.5 -> rounds away from zero to 42
        assert_eq!(r.convert(1, "USD", "UAH"), Some(42));
        // UAH -> USD: 1000 / 41.5 = 24.096... -> 24
        assert_eq!(r.convert(1000, "UAH", "USD"), Some(24));
        // empty currency treated as UAH
        assert_eq!(r.convert(1000, "", "USD"), Some(24));
        // cross currency: 100 USD -> EUR = 100 * 41.5 / 44.25 = 93.785... -> 94
        assert_eq!(r.convert(100, "USD", "EUR"), Some(94));
        // unknown currency -> None
        assert_eq!(r.convert(100, "GBP", "UAH"), None);
        // rate/method edge cases
        assert_eq!(r.rate_to_uah("uah"), Some(1.0));
        assert_eq!(r.rate_to_uah(" "), Some(1.0));
        assert_eq!(r.rate_to_uah("usd"), Some(41.5));
        assert_eq!(r.rate_to_uah("GBP"), None);
    }

    #[test]
    fn convert_missing_or_invalid_rate() {
        let r = FxRates { usd: None, eur: Some(44.25), source: "nbu".into(), date: String::new() };
        assert_eq!(r.convert(100, "USD", "UAH"), None);
        assert_eq!(r.convert(100, "UAH", "USD"), None);
        assert_eq!(r.convert(100, "USD", "USD"), Some(100));
        assert_eq!(r.convert(100, "EUR", "USD"), None);

        let bad = FxRates { usd: Some(0.0), eur: Some(f64::INFINITY), source: "env".into(), date: String::new() };
        assert_eq!(bad.convert(100, "USD", "UAH"), None);
        assert_eq!(bad.convert(100, "EUR", "UAH"), None);
    }

    #[test]
    fn normalize_currency_parsing() {
        assert_eq!(parse_normalize_currency(None), Ok(Some("UAH".to_string())));
        assert_eq!(parse_normalize_currency(Some("")), Ok(Some("UAH".to_string())));
        assert_eq!(parse_normalize_currency(Some(" uah ")), Ok(Some("UAH".to_string())));
        assert_eq!(parse_normalize_currency(Some("usd")), Ok(Some("USD".to_string())));
        assert_eq!(parse_normalize_currency(Some("eur")), Ok(Some("EUR".to_string())));
        assert_eq!(parse_normalize_currency(Some("none")), Ok(None));
        assert_eq!(parse_normalize_currency(Some("NONE")), Ok(None));
        let err = parse_normalize_currency(Some("GBP")).unwrap_err();
        assert!(err.contains("GBP"), "error should mention value: {}", err);
    }

    #[test]
    fn merge_env_both_overrides() {
        let r = merge_env(Some(41.5), Some(44.25), None).unwrap();
        assert_eq!(r.usd, Some(41.5));
        assert_eq!(r.eur, Some(44.25));
        assert_eq!(r.source, "env");
        assert_eq!(r.date, "");
        // resolved layer is ignored when both env values are valid
        let resolved = FxRates { usd: Some(1.0), eur: Some(2.0), source: "nbu".into(), date: "01.01.2025".into() };
        let r2 = merge_env(Some(41.5), Some(44.25), Some(resolved)).unwrap();
        assert_eq!(r2, FxRates { usd: Some(41.5), eur: Some(44.25), source: "env".into(), date: String::new() });
    }

    #[test]
    fn merge_env_partial_uses_resolved_missing_currency() {
        let resolved = FxRates { usd: Some(41.5), eur: Some(44.25), source: "nbu".into(), date: "12.12.2024".into() };
        // only USD from env -> EUR from resolved, resolved source/date kept
        let r = merge_env(Some(40.0), None, Some(resolved.clone())).unwrap();
        assert_eq!(r.usd, Some(40.0));
        assert_eq!(r.eur, Some(44.25));
        assert_eq!(r.source, "nbu");
        assert_eq!(r.date, "12.12.2024");
        // only EUR from env -> USD from resolved
        let r = merge_env(None, Some(45.0), Some(resolved.clone())).unwrap();
        assert_eq!(r.usd, Some(41.5));
        assert_eq!(r.eur, Some(45.0));
        assert_eq!(r.source, "nbu");
        // disk source is preserved too
        let disk = FxRates { usd: Some(41.0), eur: Some(44.0), source: "disk".into(), date: "11.12.2024".into() };
        let r = merge_env(Some(40.0), None, Some(disk)).unwrap();
        assert_eq!((r.usd, r.eur), (Some(40.0), Some(44.0)));
        assert_eq!(r.source, "disk");
    }

    #[test]
    fn merge_env_partial_without_resolved_missing_currency() {
        // nothing resolved at all -> env value kept, other currency None, source "env"
        let r = merge_env(Some(40.0), None, None).unwrap();
        assert_eq!(r.usd, Some(40.0));
        assert_eq!(r.eur, None);
        assert_eq!(r.source, "env");
        assert_eq!(r.date, "");
        let r = merge_env(None, Some(45.0), None).unwrap();
        assert_eq!(r.usd, None);
        assert_eq!(r.eur, Some(45.0));
        assert_eq!(r.source, "env");
        // resolved lacks the missing currency -> only env value survives, source "env"
        let only_usd = FxRates { usd: Some(41.5), eur: None, source: "nbu".into(), date: "12.12.2024".into() };
        let r = merge_env(Some(40.0), None, Some(only_usd)).unwrap();
        assert_eq!(r.usd, Some(40.0));
        assert_eq!(r.eur, None);
        assert_eq!(r.source, "env");
        assert_eq!(r.date, "");
    }

    #[test]
    fn merge_env_none_returns_resolved() {
        assert_eq!(merge_env(None, None, None), None);
        let resolved = FxRates { usd: Some(41.5), eur: None, source: "disk".into(), date: String::new() };
        assert_eq!(merge_env(None, None, Some(resolved.clone())), Some(resolved));
    }

    #[test]
    fn nbu_failure_backoff_window() {
        let now = Instant::now();
        assert!(should_try_network(None, now));
        let failed = now;
        assert!(!should_try_network(Some(failed), now)); // just failed
        assert!(!should_try_network(Some(failed), now + Duration::from_secs(59)));
        assert!(should_try_network(Some(failed), now + Duration::from_secs(FETCH_FAIL_BACKOFF_SECS)));
        assert!(should_try_network(Some(failed), now + Duration::from_secs(3600)));
        // clock weirdness (failure "in the future") -> age saturates to 0 -> still backing off
        assert!(!should_try_network(Some(now + Duration::from_secs(10)), now));
    }

    #[test]
    fn disk_cache_path_priority_and_windows_fallbacks() {
        let env_map = |pairs: &'static [(&'static str, &'static str)]| {
            move |k: &str| {
                pairs.iter().find(|(n, _)| *n == k).map(|(_, v)| v.to_string())
            }
        };
        // full precedence: OLX_MCP_FX_CACHE -> XDG_CACHE_HOME -> HOME -> LOCALAPPDATA -> USERPROFILE
        let all = env_map(&[
            ("OLX_MCP_FX_CACHE", "/custom/rates.json"),
            ("XDG_CACHE_HOME", "/xdg"),
            ("HOME", "/home/u"),
            ("LOCALAPPDATA", "C:/Users/u/AppData/Local"),
            ("USERPROFILE", "C:/Users/u"),
        ]);
        assert_eq!(pick_cache_path(&all), Some(PathBuf::from("/custom/rates.json")));
        let rest = env_map(&[
            ("XDG_CACHE_HOME", "/xdg"),
            ("HOME", "/home/u"),
            ("LOCALAPPDATA", "C:/Users/u/AppData/Local"),
            ("USERPROFILE", "C:/Users/u"),
        ]);
        assert_eq!(pick_cache_path(&rest), Some(PathBuf::from("/xdg/olx-mcp/fx-rates.json")));
        let home_and_win = env_map(&[
            ("HOME", "/home/u"),
            ("LOCALAPPDATA", "C:/Users/u/AppData/Local"),
            ("USERPROFILE", "C:/Users/u"),
        ]);
        assert_eq!(pick_cache_path(&home_and_win), Some(PathBuf::from("/home/u/.cache/olx-mcp/fx-rates.json")));
        let win = env_map(&[
            ("LOCALAPPDATA", "C:/Users/u/AppData/Local"),
            ("USERPROFILE", "C:/Users/u"),
        ]);
        assert_eq!(pick_cache_path(&win), Some(PathBuf::from("C:/Users/u/AppData/Local/olx-mcp/fx-rates.json")));
        let profile_only = env_map(&[("USERPROFILE", "C:/Users/u")]);
        assert_eq!(pick_cache_path(&profile_only), Some(PathBuf::from("C:/Users/u/.cache/olx-mcp/fx-rates.json")));
        // blank values are ignored
        let blanks = env_map(&[("OLX_MCP_FX_CACHE", "  "), ("HOME", " "), ("LOCALAPPDATA", "")]);
        assert_eq!(pick_cache_path(&blanks), None);
    }
}
