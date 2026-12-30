// R2: search order/truncate helpers (Phase 3 worker fills this).

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Order {
    PriceAsc,
    PriceDesc,
    Newest,
    Relevance,
}

impl Order {
    /// None or Some("relevance") -> Relevance; "price_asc"/"price_desc"/"newest" -> variants;
    /// anything else (including "", "cheapest", "price:asc", wrong case) -> Err(message)
    pub fn parse(raw: Option<&str>) -> Result<Order, String> {
        match raw {
            None | Some("relevance") => Ok(Order::Relevance),
            Some("price_asc") => Ok(Order::PriceAsc),
            Some("price_desc") => Ok(Order::PriceDesc),
            Some("newest") => Ok(Order::Newest),
            Some(other) => Err(format!(
                "invalid order '{}': expected price_asc, price_desc, newest or relevance",
                other
            )),
        }
    }

    pub fn as_str(&self) -> &'static str {
        match self {
            Order::PriceAsc => "price_asc",
            Order::PriceDesc => "price_desc",
            Order::Newest => "newest",
            Order::Relevance => "relevance",
        }
    }

    /// true only for PriceAsc, PriceDesc, Newest
    pub fn sorted_locally(&self) -> bool {
        !matches!(self, Order::Relevance)
    }
}

pub trait SortableRow {
    fn price(&self) -> Option<i64>;
    fn date(&self) -> &str;
}

/// Stable sort; returns a NEW Vec, does not mutate input.
pub fn sort_rows<T: SortableRow + Clone>(rows: &[T], order: Order) -> Vec<T> {
    if rows.is_empty() || order == Order::Relevance {
        return rows.to_vec();
    }
    let (mut with, without): (Vec<T>, Vec<T>) = match order {
        Order::PriceAsc | Order::PriceDesc => rows.iter().cloned().partition(|r| r.price().is_some()),
        Order::Newest => rows.iter().cloned().partition(|r| !r.date().is_empty()),
        Order::Relevance => unreachable!(),
    };
    match order {
        Order::PriceAsc => with.sort_by(|a, b| a.price().unwrap().cmp(&b.price().unwrap())),
        Order::PriceDesc => with.sort_by(|a, b| b.price().unwrap().cmp(&a.price().unwrap())),
        Order::Newest => with.sort_by(|a, b| b.date().cmp(a.date())),
        Order::Relevance => unreachable!(),
    }
    with.extend(without);
    with
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TruncateMeta {
    pub returned: usize,    // count BEFORE local truncation
    pub items_count: usize, // items.len()
    pub truncated: bool,    // truncate && returned > items_count
    pub pages: i64,
}

/// Sort is done by caller BEFORE this. Truncation only.
/// truncate=true: items = rows[..min(len, max(limit,0))] -> never more than limit even if pages>1.
/// truncate=false: items = all rows (old behavior).
pub fn truncate_rows<T>(
    rows: Vec<T>,
    limit: i64,
    truncate: bool,
    pages: i64,
) -> (Vec<T>, TruncateMeta) {
    let returned = rows.len();
    let items: Vec<T> = if truncate {
        let cap = limit.max(0) as usize;
        rows.into_iter().take(cap).collect()
    } else {
        rows
    };
    let items_count = items.len();
    let meta = TruncateMeta {
        returned,
        items_count,
        truncated: truncate && returned > items_count,
        pages,
    };
    (items, meta)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[derive(Debug, Clone, PartialEq, Eq)]
    struct TestRow {
        id: i32,
        p: Option<i64>,
        d: String,
    }

    impl SortableRow for TestRow {
        fn price(&self) -> Option<i64> {
            self.p
        }
        fn date(&self) -> &str {
            &self.d
        }
    }

    fn row(id: i32, p: Option<i64>, d: &str) -> TestRow {
        TestRow { id, p, d: d.to_string() }
    }

    fn fixture() -> Vec<TestRow> {
        vec![
            row(1, None, "2026-11-02"),
            row(2, Some(5000), "2026-12-01"),
            row(3, Some(3000), "2026-10-15"),
            row(4, Some(3000), "2026-09-01"),
            row(5, Some(1000), ""),
            row(6, None, "2026-12-05"),
        ]
    }

    fn ids(rows: &[TestRow]) -> Vec<i32> {
        rows.iter().map(|r| r.id).collect()
    }

    #[test]
    fn r2_01_parse_order() {
        assert_eq!(Order::parse(None), Ok(Order::Relevance));
        assert_eq!(Order::parse(Some("relevance")), Ok(Order::Relevance));
        assert_eq!(Order::parse(Some("price_asc")), Ok(Order::PriceAsc));
        assert_eq!(Order::parse(Some("price_desc")), Ok(Order::PriceDesc));
        assert_eq!(Order::parse(Some("newest")), Ok(Order::Newest));
        assert_eq!(Order::PriceAsc.as_str(), "price_asc");
        assert_eq!(Order::PriceDesc.as_str(), "price_desc");
        assert_eq!(Order::Newest.as_str(), "newest");
        assert_eq!(Order::Relevance.as_str(), "relevance");
        for bad in ["", "cheapest", "price:asc", "PRICE_ASC", "Newest", "Relevance"] {
            assert!(Order::parse(Some(bad)).is_err(), "expected Err for {:?}", bad);
        }
    }

    #[test]
    fn r2_02_price_asc_stable_nulls_last() {
        let input = fixture();
        let before = input.clone();
        let out = sort_rows(&input, Order::PriceAsc);
        assert_eq!(ids(&out), vec![5, 3, 4, 2, 1, 6]);
        assert_eq!(input, before);
    }

    #[test]
    fn r2_03_price_desc_stable_nulls_last() {
        let input = fixture();
        let out = sort_rows(&input, Order::PriceDesc);
        assert_eq!(ids(&out), vec![2, 3, 4, 5, 1, 6]);
    }

    #[test]
    fn r2_04_newest_empty_last_stable() {
        let out = sort_rows(&fixture(), Order::Newest);
        assert_eq!(ids(&out), vec![6, 2, 1, 3, 4, 5]);

        let rows = vec![
            row(1, None, "2026-12-01"),
            row(2, None, ""),
            row(3, None, "2026-12-01"),
            row(4, None, ""),
        ];
        let out = sort_rows(&rows, Order::Newest);
        assert_eq!(ids(&out), vec![1, 3, 2, 4]);
    }

    #[test]
    fn r2_05_zero_price_not_null() {
        let rows = vec![row(1, None, ""), row(2, Some(0), ""), row(3, Some(500), "")];
        assert_eq!(ids(&sort_rows(&rows, Order::PriceAsc)), vec![2, 3, 1]);
        assert_eq!(ids(&sort_rows(&rows, Order::PriceDesc)), vec![3, 2, 1]);
    }

    #[test]
    fn r2_06_relevance_and_empty() {
        assert_eq!(ids(&sort_rows(&fixture(), Order::Relevance)), vec![1, 2, 3, 4, 5, 6]);
        for order in [Order::PriceAsc, Order::PriceDesc, Order::Newest, Order::Relevance] {
            let empty: Vec<TestRow> = Vec::new();
            assert!(sort_rows(&empty, order).is_empty());
        }
    }

    #[test]
    fn r2_07_sorted_locally_flag() {
        assert!(!Order::Relevance.sorted_locally());
        assert!(Order::PriceAsc.sorted_locally());
        assert!(Order::PriceDesc.sorted_locally());
        assert!(Order::Newest.sorted_locally());
    }

    #[test]
    fn r2_08_truncate_and_meta() {
        let rows: Vec<i32> = (1..=13).collect();
        let (items, m) = truncate_rows(rows.clone(), 10, true, 1);
        assert_eq!(items.len(), 10);
        assert_eq!((m.returned, m.items_count, m.truncated, m.pages), (13, 10, true, 1));
        assert_eq!(m.items_count, items.len());

        let (items, m) = truncate_rows(vec![1, 2, 3, 4, 5], 1, true, 1);
        assert_eq!(items, vec![1]);
        assert_eq!((m.returned, m.items_count, m.truncated), (5, 1, true));

        let rows80: Vec<i32> = (1..=80).collect();
        let (items, m) = truncate_rows(rows80, 50, true, 2);
        assert_eq!(items.len(), 50);
        assert_eq!((m.returned, m.items_count, m.truncated, m.pages), (80, 50, true, 2));

        let (items, m) = truncate_rows(rows.clone(), 10, false, 1);
        assert_eq!(items.len(), 13);
        assert_eq!((m.returned, m.items_count, m.truncated), (13, 13, false));

        let (items, m) = truncate_rows(vec![1, 2, 3, 4, 5], 20, true, 1);
        assert_eq!(items.len(), 5);
        assert_eq!((m.returned, m.items_count, m.truncated), (5, 5, false));

        let (items, m) = truncate_rows(Vec::<i32>::new(), 10, true, 1);
        assert!(items.is_empty());
        assert_eq!((m.returned, m.items_count, m.truncated), (0, 0, false));

        let (items, m) = truncate_rows(vec![1, 2, 3], 0, true, 1);
        assert!(items.is_empty());
        assert_eq!((m.returned, m.items_count, m.truncated), (3, 0, true));
        assert_eq!(m.items_count, items.len());
    }

    #[test]
    fn r2_09_sort_before_truncate() {
        let rows: Vec<TestRow> = (1..=13)
            .map(|i| row(i, Some(1400 - i as i64 * 100), ""))
            .collect();
        let sorted = sort_rows(&rows, Order::PriceAsc);
        let (items, m) = truncate_rows(sorted, 10, true, 1);
        let prices: Vec<i64> = items.iter().map(|r| r.p.unwrap()).collect();
        assert_eq!(prices, (1..=10).map(|i| i * 100).collect::<Vec<i64>>());
        assert_eq!((m.returned, m.items_count, m.truncated), (13, 10, true));
    }
}
