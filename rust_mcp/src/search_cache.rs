// R3: in-process search cache key/TTL (Phase 3).
// Deterministic cache key over all search params that affect the result,
// cache-bypass rule (state_file / only_new) and a TTL map with injectable clock.

use std::collections::HashMap;

/// Default cache TTL in seconds (contract: 180).
pub const TTL_SECONDS: u64 = 180;

/// Hard cap on entries kept in the map; overflow evicts the oldest `stored_at`.
pub const MAX_ENTRIES: usize = 256;

/// All `olx_search` params that influence the search result and therefore the cache key.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct CacheParams {
    pub query: Option<String>,
    pub exclude_words: Option<Vec<String>>,
    pub limit: Option<i64>,
    pub pages: Option<i64>,
    pub offset: Option<i64>,
    pub currency: Option<String>,
    pub min_price: Option<i64>,
    pub max_price: Option<i64>,
    pub category_id: Option<i64>,
    pub city_id: Option<i64>,
    pub region_id: Option<i64>,
    pub sort: Option<String>,
    pub skip_promoted: Option<bool>,
    pub order: Option<String>,
    pub normalize_currency: Option<String>,
    pub truncate: Option<bool>,
}

/// Deterministic key over exactly the 16 fields above (missing = None; explicit None same as unset).
/// Built as a canonical serde_json object (fixed key order, `null` for None) so struct
/// construction order and field-name casing do not affect the key.
pub fn make_cache_key(params: &CacheParams) -> String {
    let value = serde_json::json!({
        "category_id": &params.category_id,
        "city_id": &params.city_id,
        "currency": &params.currency,
        "exclude_words": &params.exclude_words,
        "limit": &params.limit,
        "max_price": &params.max_price,
        "min_price": &params.min_price,
        "normalize_currency": &params.normalize_currency,
        "offset": &params.offset,
        "order": &params.order,
        "pages": &params.pages,
        "query": &params.query,
        "region_id": &params.region_id,
        "skip_promoted": &params.skip_promoted,
        "sort": &params.sort,
        "truncate": &params.truncate,
    });
    serde_json::to_string(&value).unwrap_or_default()
}

/// Cache is disabled (neither read nor written) when `only_new` is true or
/// `state_file` is Some(non-empty after trim). Empty/whitespace state_file counts as absent.
pub fn cache_bypass(state_file: Option<&str>, only_new: bool) -> bool {
    if only_new {
        return true;
    }
    matches!(state_file, Some(s) if !s.trim().is_empty())
}

struct Entry<V> {
    stored_at: u64,
    value: V,
}

/// In-process TTL cache keyed by `make_cache_key` output.
pub struct SearchCache<V> {
    entries: HashMap<String, Entry<V>>,
    ttl_seconds: u64,
}

impl<V> SearchCache<V> {
    /// Cache with default TTL (180s).
    pub fn new() -> Self {
        Self::with_ttl(TTL_SECONDS)
    }

    pub fn with_ttl(ttl_seconds: u64) -> Self {
        Self {
            entries: HashMap::new(),
            ttl_seconds,
        }
    }

    pub fn ttl_seconds(&self) -> u64 {
        self.ttl_seconds
    }

    /// None if missing or expired. Expired when `now.saturating_sub(stored_at) >= ttl`.
    /// Expired entries are removed. Clock rollback (now < stored_at) gives age 0 => hit.
    pub fn get_at(&mut self, key: &str, now: u64) -> Option<V> {
        let expired = match self.entries.get(key) {
            Some(entry) => now.saturating_sub(entry.stored_at) >= self.ttl_seconds,
            None => return None,
        };
        if expired {
            self.entries.remove(key);
            return None;
        }
        self.entries.remove(key).map(|entry| entry.value)
    }

    /// Insert/overwrite. Expired entries (same rule as `get_at`) are pruned first, then
    /// the oldest entries are evicted to keep `len() <= MAX_ENTRIES`.
    pub fn put_at(&mut self, key: &str, value: V, now: u64) {
        let ttl = self.ttl_seconds;
        self.entries.retain(|_, e| now.saturating_sub(e.stored_at) < ttl);
        self.entries.insert(
            key.to_string(),
            Entry {
                stored_at: now,
                value,
            },
        );
        while self.entries.len() > MAX_ENTRIES {
            let oldest = self
                .entries
                .iter()
                .min_by_key(|(_, e)| e.stored_at)
                .map(|(k, _)| k.clone());
            match oldest {
                Some(k) => {
                    self.entries.remove(&k);
                }
                None => break,
            }
        }
    }

    pub fn clear(&mut self) {
        self.entries.clear();
    }

    pub fn len(&self) -> usize {
        self.entries.len()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[derive(Debug, Clone, PartialEq)]
    struct Val(String);

    fn val(s: &str) -> Val {
        Val(s.to_string())
    }

    fn full_params() -> CacheParams {
        CacheParams {
            query: Some("iphone".to_string()),
            exclude_words: Some(vec!["case".to_string(), "broken".to_string()]),
            limit: Some(25),
            pages: Some(2),
            offset: Some(10),
            currency: Some("UAH".to_string()),
            min_price: Some(100),
            max_price: Some(5000),
            category_id: Some(7),
            city_id: Some(1),
            region_id: Some(2),
            sort: Some("created_at:desc".to_string()),
            skip_promoted: Some(true),
            order: Some("asc".to_string()),
            normalize_currency: Some("UAH".to_string()),
            truncate: Some(true),
        }
    }

    fn edit(base: &CacheParams, f: impl FnOnce(&mut CacheParams)) -> CacheParams {
        let mut p = base.clone();
        f(&mut p);
        p
    }

    #[test]
    fn r3_01_default_ttl_constant() {
        assert_eq!(TTL_SECONDS, 180);
        assert_eq!(SearchCache::<Val>::new().ttl_seconds(), 180);
    }

    #[test]
    fn r3_02_deterministic_key_none_equals_unset() {
        let a = CacheParams {
            query: Some("x".to_string()),
            limit: Some(10),
            ..Default::default()
        };
        let b = CacheParams {
            query: Some("x".to_string()),
            exclude_words: None,
            limit: Some(10),
            pages: None,
            offset: None,
            currency: None,
            min_price: None,
            max_price: None,
            category_id: None,
            city_id: None,
            region_id: None,
            sort: None,
            skip_promoted: None,
            order: None,
            normalize_currency: None,
            truncate: None,
        };
        assert_eq!(make_cache_key(&a), make_cache_key(&b));
        assert_eq!(make_cache_key(&a), make_cache_key(&a.clone()));
    }

    #[test]
    fn r3_03_every_param_changes_key() {
        let base = full_params();
        let base_key = make_cache_key(&base);

        let variants = [
            (
                "query",
                edit(&base, |p| p.query = Some("samsung".to_string())),
            ),
            (
                "exclude_words",
                edit(&base, |p| {
                    p.exclude_words = Some(vec!["broken".to_string(), "case".to_string()])
                }),
            ),
            ("limit", edit(&base, |p| p.limit = Some(50))),
            ("pages", edit(&base, |p| p.pages = Some(1))),
            ("offset", edit(&base, |p| p.offset = Some(20))),
            (
                "currency",
                edit(&base, |p| p.currency = Some("USD".to_string())),
            ),
            ("min_price", edit(&base, |p| p.min_price = Some(200))),
            ("max_price", edit(&base, |p| p.max_price = Some(9000))),
            ("category_id", edit(&base, |p| p.category_id = Some(8))),
            ("city_id", edit(&base, |p| p.city_id = Some(3))),
            ("region_id", edit(&base, |p| p.region_id = Some(4))),
            (
                "sort",
                edit(&base, |p| p.sort = Some("price:asc".to_string())),
            ),
            ("skip_promoted", edit(&base, |p| p.skip_promoted = Some(false))),
            (
                "order",
                edit(&base, |p| p.order = Some("desc".to_string())),
            ),
            (
                "normalize_currency",
                edit(&base, |p| p.normalize_currency = Some("USD".to_string())),
            ),
            ("truncate", edit(&base, |p| p.truncate = Some(false))),
        ];

        let mut distinct = std::collections::HashSet::new();
        for (name, variant) in &variants {
            let key = make_cache_key(variant);
            assert_ne!(key, base_key, "changing {name} must change the cache key");
            assert!(
                distinct.insert(key),
                "changing {name} produced a duplicate key"
            );
        }
        assert_eq!(variants.len(), 16);
        assert_eq!(distinct.len(), 16);
        assert!(!distinct.contains(&base_key));
    }

    #[test]
    fn r3_04_state_file_only_new_not_in_key() {
        let params = CacheParams {
            query: Some("x".to_string()),
            limit: Some(10),
            ..Default::default()
        };
        let key = make_cache_key(&params);

        // Bypass switches live outside CacheParams: the key is the same either way.
        let with_file = (cache_bypass(Some("/tmp/state.json"), false), &params);
        let with_new = (cache_bypass(None, true), &params);
        assert!(with_file.0);
        assert!(with_new.0);
        assert_eq!(key, make_cache_key(with_file.1));
        assert_eq!(key, make_cache_key(with_new.1));
        assert!(!cache_bypass(None, false));
    }

    #[test]
    fn r3_05_cache_bypass_logic() {
        assert!(cache_bypass(Some("/tmp/state.json"), false));
        assert!(cache_bypass(None, true));
        assert!(cache_bypass(Some("/tmp/state.json"), true));
        assert!(!cache_bypass(None, false));
        assert!(!cache_bypass(Some(""), false));
        assert!(!cache_bypass(Some("   "), false));
        assert!(!cache_bypass(None, false));
    }

    #[test]
    fn r3_06_hit_miss_exact_ttl_boundary_no_sleep() {
        let mut cache: SearchCache<Val> = SearchCache::new();
        assert_eq!(cache.get_at("missing", 100), None);

        cache.put_at("k", val("v"), 100);
        assert_eq!(cache.get_at("k", 100), Some(val("v")));
        cache.put_at("k", val("v"), 100);
        assert_eq!(cache.get_at("k", 279), Some(val("v"))); // 179s => hit
        cache.put_at("k", val("v"), 100);
        assert_eq!(cache.get_at("k", 280), None); // 180s => expired
        cache.put_at("k", val("v"), 100);
        assert_eq!(cache.get_at("k", 500), None);
        assert_eq!(cache.len(), 0);
    }

    #[test]
    fn r3_07_overwrite_refreshes_value_and_timestamp() {
        let mut cache: SearchCache<Val> = SearchCache::new();
        cache.put_at("k", val("v1"), 100);
        cache.put_at("k", val("v2"), 300);
        assert_eq!(cache.len(), 1);
        assert_eq!(cache.get_at("k", 479), Some(val("v2"))); // 179s after 300
        cache.put_at("k", val("v2"), 300);
        assert_eq!(cache.get_at("k", 480), None); // 180s after 300
    }

    #[test]
    fn r3_08_clock_rollback_no_panic() {
        let mut cache: SearchCache<Val> = SearchCache::new();
        cache.put_at("k", val("v"), 200);
        let got = cache.get_at("k", 150); // now < stored_at => age 0 => hit
        assert_eq!(got, Some(val("v")));
        assert_eq!(cache.len(), 0);
    }

    #[test]
    fn r3_09_custom_ttl_and_key_isolation() {
        let mut cache: SearchCache<Val> = SearchCache::with_ttl(10);
        assert_eq!(cache.ttl_seconds(), 10);

        cache.put_at("x", val("vx"), 50);
        assert_eq!(cache.get_at("x", 59), Some(val("vx"))); // 9s => hit
        cache.put_at("x", val("vx"), 50);
        assert_eq!(cache.get_at("x", 60), None); // 10s => expired

        cache.put_at("a", val("va"), 0);
        cache.put_at("b", val("vb"), 0);
        assert_eq!(cache.len(), 2);
        assert_eq!(cache.get_at("a", 5), Some(val("va")));
        assert_eq!(cache.get_at("b", 5), Some(val("vb")));

        cache.clear();
        assert_eq!(cache.len(), 0);
        assert_eq!(cache.get_at("a", 5), None);
    }

    #[test]
    fn r3_10_put_prunes_expired_entries() {
        let mut cache: SearchCache<Val> = SearchCache::with_ttl(10);
        for i in 0..50 {
            cache.put_at(&format!("old{i}"), val("x"), 0);
        }
        assert_eq!(cache.len(), 50);
        // at now=10 every old entry is expired (age 10 >= ttl 10) -> pruned on put
        cache.put_at("fresh", val("fresh"), 10);
        assert_eq!(cache.len(), 1);
        assert_eq!(cache.get_at("fresh", 10), Some(val("fresh")));
        assert_eq!(cache.get_at("old0", 10), None);
    }

    #[test]
    fn r3_11_capacity_cap_evicts_oldest() {
        let mut cache: SearchCache<Val> = SearchCache::with_ttl(100_000);
        for i in 0..MAX_ENTRIES {
            cache.put_at(&format!("k{i}"), val("v"), i as u64);
        }
        assert_eq!(cache.len(), MAX_ENTRIES);
        cache.put_at("newest", val("n"), MAX_ENTRIES as u64 + 1);
        assert_eq!(cache.len(), MAX_ENTRIES);
        // the oldest entry (k0, stored_at 0) is gone; newest and second-oldest remain
        assert_eq!(cache.get_at("newest", MAX_ENTRIES as u64 + 1), Some(val("n")));
        cache.put_at("newest", val("n"), MAX_ENTRIES as u64 + 1);
        assert_eq!(cache.get_at("k0", MAX_ENTRIES as u64 + 1), None);
        assert_eq!(cache.get_at("k1", MAX_ENTRIES as u64 + 1), Some(val("v")));
    }
}
