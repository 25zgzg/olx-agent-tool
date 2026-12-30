// R4: mixed-categories warning and currency notice.

use serde_json::{json, Value};

/// Hint text used by the MIXED_CATEGORIES warning.
pub const MIXED_CATEGORIES_HINT: &str = "Search results mix several OLX categories, so stats may be skewed. Narrow the query with category_id (counts per category: use olx_facets).";

/// Returns Some(json!({"code":"MIXED_CATEGORIES","hint": HINT})) when count > 0 AND
/// (cats has more than 1 distinct category OR top/count < 0.60 strictly).
/// None when count == 0, or cats empty, or single category with share >= 60%.
/// Every element in cats is treated as a category entry: (key, count).
pub fn mixed_categories_warning(count: usize, cats: &[(&str, usize)]) -> Option<Value> {
    if count == 0 || cats.is_empty() {
        return None;
    }
    let top = cats.iter().map(|(_, n)| *n).max().unwrap_or(0);
    let ratio = top as f64 / count as f64;
    if cats.len() > 1 || ratio < 0.60 {
        Some(json!({
            "code": "MIXED_CATEGORIES",
            "hint": MIXED_CATEGORIES_HINT,
        }))
    } else {
        None
    }
}

/// Appends a note to `base_notice` when `currency` is set and is not UAH
/// (after trim + uppercase). Empty/whitespace currency is treated as UAH.
pub fn currency_notice(base_notice: &str, currency: &str) -> String {
    let cur = currency.trim().to_uppercase();
    if cur.is_empty() || cur == "UAH" {
        return base_notice.to_string();
    }
    format!(
        "{base_notice} Note: currency '{cur}' is requested, but OLX prices are returned in UAH and are not converted."
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    fn assert_mixed(value: Option<Value>) {
        let v = value.expect("expected MIXED_CATEGORIES warning");
        let obj = v.as_object().expect("warning must be a JSON object");
        assert_eq!(obj.len(), 2, "warning must have exactly code and hint, got {:?}", obj.keys().collect::<Vec<_>>());
        assert_eq!(obj.get("code").and_then(|c| c.as_str()), Some("MIXED_CATEGORIES"));
        let hint = obj.get("hint").and_then(|h| h.as_str()).expect("hint must be a string");
        assert!(!hint.is_empty(), "hint must be non-empty");
        assert!(hint.contains("category_id"), "hint must mention category_id");
        assert!(hint.contains("olx_facets"), "hint must mention olx_facets");
        assert!(!obj.contains_key("id"), "warning must not have id");
    }

    #[test]
    fn r4_01_mixed_categories_ryzen() {
        let cats: Vec<(&str, usize)> = vec![("78", 14), ("80", 9), ("458", 3)];
        let cats_clone = cats.clone();
        let count = 26usize;
        assert_mixed(mixed_categories_warning(count, &cats));
        assert_eq!(cats, cats_clone, "input cats must not be mutated");
        assert_eq!(count, 26);
    }

    #[test]
    fn r4_02_single_category_100pct() {
        let cats: Vec<(&str, usize)> = vec![("458", 26)];
        assert!(mixed_categories_warning(26, &cats).is_none());
        let cats: Vec<(&str, usize)> = vec![("458", 12)];
        assert!(mixed_categories_warning(12, &cats).is_none());
    }

    #[test]
    fn r4_03_exact_60pct_boundary() {
        let exact: Vec<(&str, usize)> = vec![("1", 6)];
        assert!(mixed_categories_warning(10, &exact).is_none(), "exact 60% single category must not warn");
        let below: Vec<(&str, usize)> = vec![("1", 5)];
        assert_mixed(mixed_categories_warning(10, &below));
    }

    #[test]
    fn r4_04_multiple_cats_top_70pct() {
        let cats: Vec<(&str, usize)> = vec![("1", 7), ("2", 3)];
        assert_mixed(mixed_categories_warning(10, &cats));
    }

    #[test]
    fn r4_05_empty_sample() {
        assert!(mixed_categories_warning(0, &[]).is_none());
        let zero: Vec<(&str, usize)> = vec![("458", 0)];
        assert!(mixed_categories_warning(0, &zero).is_none());
        assert!(mixed_categories_warning(5, &[]).is_none());
        assert!(mixed_categories_warning(10, &[]).is_none());
    }

    #[test]
    fn r4_06_currency_notice_uah() {
        assert_eq!(currency_notice("BASE NOTICE", "UAH"), "BASE NOTICE");
        assert_eq!(currency_notice("BASE NOTICE", "uah"), "BASE NOTICE");
        assert_eq!(currency_notice("BASE NOTICE", " UAH "), "BASE NOTICE");
        assert_eq!(currency_notice("BASE NOTICE", ""), "BASE NOTICE");
        assert_eq!(currency_notice("BASE NOTICE", "   "), "BASE NOTICE");
    }

    #[test]
    fn r4_07_currency_notice_non_uah() {
        let usd = currency_notice("BASE NOTICE", "USD");
        let suffix_usd = " Note: currency 'USD' is requested, but OLX prices are returned in UAH and are not converted.";
        assert!(usd.starts_with("BASE NOTICE"), "base notice must be preserved as prefix");
        assert!(usd.contains("USD"));
        assert!(usd.contains(suffix_usd));
        assert_eq!(usd, format!("BASE NOTICE{}", suffix_usd));

        let eur = currency_notice("BASE NOTICE", " eur ");
        let suffix_eur = " Note: currency 'EUR' is requested, but OLX prices are returned in UAH and are not converted.";
        assert_eq!(eur, format!("BASE NOTICE{}", suffix_eur));
        assert!(!eur.contains("eur"), "currency code must be uppercase");
    }
}
