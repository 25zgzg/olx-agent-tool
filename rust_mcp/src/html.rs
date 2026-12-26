// HTML layer: hand-rolled tokenizer + port of _CleanHTMLParser / parse_html /
// extract_offers_from_html_links / _extract_json_ld_objects / _extract_prerendered_state
// from web_agent_tool.py. No regex crate and no html5ever: tags, attrs, script/style
// raw text and comments are scanned directly.
//
// Simplifications vs Python (documented in rust_mcp/README.md):
// - text data is NOT entity-unescaped at tokenize time; _clean_text unescapes once
//   (Python does it twice via convert_charrefs + _clean_text — only double-escaped
//   entities behave differently, which does not occur on OLX pages);
// - synthetic row ids in fallback tiers use FNV-1a instead of md5 (no cross-language
//   id match needed).

use std::collections::HashMap;
use std::sync::OnceLock;
use crate::html_entities::{HTML5_ENTITIES, INVALID_CHARREFS, INVALID_CODEPOINTS};
use crate::urls::normalize_url;

// ---------------------------------------------------------------------------
// Entities & text cleaning
// ---------------------------------------------------------------------------

fn entity_table() -> &'static HashMap<&'static str, &'static str> {
    static TABLE: OnceLock<HashMap<&'static str, &'static str>> = OnceLock::new();
    TABLE.get_or_init(|| HTML5_ENTITIES.iter().copied().collect())
}

fn charref_table() -> &'static HashMap<u32, char> {
    static TABLE: OnceLock<HashMap<u32, char>> = OnceLock::new();
    TABLE.get_or_init(|| INVALID_CHARREFS.iter().map(|(cp, s)| (*cp, s.chars().next().unwrap())).collect())
}

fn invalid_codepoints() -> &'static std::collections::HashSet<u32> {
    static SET: OnceLock<std::collections::HashSet<u32>> = OnceLock::new();
    SET.get_or_init(|| INVALID_CODEPOINTS.iter().copied().collect())
}

/// Decode a numeric character reference body (digits after '#', optionally
/// after an x/X prefix) like Python's html.unescape: bare refs (no ';') are
/// decoded too; lone surrogates and >0x10FFFF (and u64 overflow) become U+FFFD;
/// _invalid_charrefs / _invalid_codepoints tables are honoured.
fn decode_numeric(digits: &[u8], radix: u32) -> String {
    let mut v: u64 = 0;
    let mut overflow = false;
    for &c in digits {
        let d = match char::from(c).to_digit(radix) {
            Some(d) => d,
            None => {
                overflow = true;
                break;
            }
        };
        let mul = v.checked_mul(radix as u64);
        let Some(mul) = mul else {
            overflow = true;
            break;
        };
        let add = mul.checked_add(d as u64);
        match add {
            Some(x) => v = x,
            None => {
                overflow = true;
                break;
            }
        }
    }
    if overflow {
        return "\u{FFFD}".to_string();
    }
    if v > 0x10FFFF {
        return "\u{FFFD}".to_string();
    }
    if let Some(ch) = charref_table().get(&(v as u32)) {
        return ch.to_string();
    }
    if v >= 0xD800 && v <= 0xDFFF {
        // lone surrogate: U+FFFD (Python does NOT fold surrogate pairs here)
        return "\u{FFFD}".to_string();
    }
    if invalid_codepoints().contains(&(v as u32)) {
        return String::new();
    }
    match char::from_u32(v as u32) {
        Some(ch) => ch.to_string(),
        None => "\u{FFFD}".to_string(),
    }
}

/// html.unescape: named entities (case-sensitive exact lookup of the full
/// captured name, then longest 2..=len-1 prefix fallback) + numeric refs
/// (decimal & hex, with or without the trailing ';'). Regex equivalent:
/// &(#[0-9]+;?|#[xX][0-9a-fA-F]+;?|[^\t\n\f <&#;]{1,32};?).
pub fn unescape_entities(s: &str) -> String {
    if !s.contains('&') {
        return s.to_string();
    }
    let mut out = String::with_capacity(s.len());
    let bytes = s.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] != b'&' {
            let c = s[i..].chars().next().unwrap();
            out.push(c);
            i += c.len_utf8();
            continue;
        }
        let mut j = i + 1;
        let mut end: Option<usize> = None;
        let mut replacement: Option<String> = None;
        if j < bytes.len() && bytes[j] == b'#' {
            // numeric reference: #[0-9]+;? or #[xX][0-9a-fA-F]+;?
            let mut k = j + 1;
            let mut radix: u32 = 10;
            if k < bytes.len() && (bytes[k] == b'x' || bytes[k] == b'X') {
                radix = 16;
                k += 1;
            }
            let start = k;
            while k < bytes.len() && char::from(bytes[k]).to_digit(radix).is_some() {
                k += 1;
            }
            if k > start {
                let digits = &bytes[start..k];
                if k < bytes.len() && bytes[k] == b';' {
                    k += 1;
                }
                end = Some(k);
                replacement = Some(decode_numeric(digits, radix));
            }
        } else {
            // named reference: [^\t\n\f <&#;]{1,32};?
            let start = j;
            while j < bytes.len() && j - start < 32 && !matches!(bytes[j], b'\t' | b'\n' | b'\x0c' | b' ' | b'<' | b'&' | b'#' | b';') {
                j += 1;
            }
            if j > start {
                if j < bytes.len() && bytes[j] == b';' {
                    j += 1;
                }
                let captured = &s[start..j];
                let table = entity_table();
                if let Some(rep) = table.get(captured) {
                    end = Some(j);
                    replacement = Some((*rep).to_string());
                } else {
                    // longest prefix of length len-1..=2 in the table
                    let mut hit = None;
                    let mut plen = captured.len().saturating_sub(1);
                    while plen >= 2 && hit.is_none() {
                        if let Some(rep) = table.get(&captured[..plen]) {
                            hit = Some((*rep).to_string() + &captured[plen..]);
                        }
                        plen -= 1;
                    }
                    end = Some(j);
                    // no table hit at any prefix: Python returns '&' + captured
                    replacement = Some(hit.unwrap_or_else(|| format!("&{}", captured)));
                }
            }
        }
        match (end, replacement) {
            (Some(e), Some(rep)) => {
                out.push_str(&rep);
                i = e;
            }
            _ => {
                out.push('&');
                i += 1;
            }
        }
    }
    out
}

/// _clean_text: re.sub(r"\s+", " ", html.unescape(s)).strip()
pub fn clean_text(s: &str) -> String {
    let unescaped = unescape_entities(s);
    let mut out = String::with_capacity(unescaped.len());
    let mut prev_space = true; // leading whitespace collapses to a single space, then trimmed
    for ch in unescaped.chars() {
        if ch.is_whitespace() {
            prev_space = true;
        } else if prev_space && !out.is_empty() {
            out.push(' ');
            out.push(ch);
            prev_space = false;
        } else {
            out.push(ch);
            prev_space = false;
        }
    }
    // The loop above already drops leading/trailing whitespace and collapses
    // internal runs to single spaces (Python: re.sub(r"\s+", " ", s).strip()).
    out.trim().to_string()
}

/// AD_HINT_RE: (?:^|[-_\s])(ad|ads|advert|banner|cookie|consent|popup|modal|sidebar|share|social|promo|newsletter)(?:$|[-_\s])
const AD_HINTS: &[&str] = &[
    "ad",
    "ads",
    "advert",
    "banner",
    "cookie",
    "consent",
    "popup",
    "modal",
    "sidebar",
    "share",
    "social",
    "promo",
    "newsletter",
];

pub fn ad_hint(s: &str) -> bool {
    let lower = s.to_ascii_lowercase();
    for hint in AD_HINTS {
        let mut from = 0;
        while let Some(idx) = lower[from..].find(hint) {
            let start = from + idx;
            let end = start + hint.len();
            let before_ok = start == 0 || is_delim(lower.as_bytes()[start - 1]);
            let after_ok = end == lower.len() || is_delim(lower.as_bytes()[end]);
            if before_ok && after_ok {
                return true;
            }
            from = start + 1;
        }
    }
    false
}

fn is_delim(b: u8) -> bool {
    matches!(b, b'-' | b'_' | b' ')
}

/// _html_attr: read one attribute value (case-insensitive name), unescaped.
/// attrs: raw attribute string of a tag (between "<tag" and the closing ">").
pub fn html_attr(attrs: &str, name: &str) -> String {
    let target = name.to_ascii_lowercase();
    let mut i = 0;
    let b = attrs.as_bytes();
    while i < b.len() {
        // find an attribute name
        while i < b.len() && !(b[i].is_ascii_alphabetic() || b[i] == b'_' || b[i] == b':') {
            i += 1;
        }
        if i >= b.len() {
            return String::new();
        }
        let name_start = i;
        while i < b.len() && (b[i].is_ascii_alphanumeric() || b[i] == b'_' || b[i] == b':' || b[i] == b'.' || b[i] == b'-') {
            i += 1;
        }
        let fname = &attrs[name_start..i];
        // optional = value
        while i < b.len() && (b[i] == b' ' || b[i] == b'\t' || b[i] == b'\n' || b[i] == b'\r') {
            i += 1;
        }
        if i >= b.len() || b[i] != b'=' {
            i = name_start + 1; // bare attribute: keep scanning
            continue;
        }
        i += 1;
        while i < b.len() && (b[i] == b' ' || b[i] == b'\t' || b[i] == b'\n' || b[i] == b'\r') {
            i += 1;
        }
        let mut val = String::new();
        if i < b.len() && (b[i] == b'"' || b[i] == b'\'') {
            let q = b[i];
            i += 1;
            let val_start = i;
            while i < b.len() && b[i] != q {
                i += 1;
            }
            val.push_str(&attrs[val_start..i]);
            if i < b.len() {
                i += 1; // closing quote (or EOF)
            }
        } else {
            let val_start = i;
            while i < b.len() && !(b[i].is_ascii_whitespace() || b[i] == b'"' || b[i] == b'\'') {
                i += 1;
            }
            val.push_str(&attrs[val_start..i]);
        }
        if fname.to_ascii_lowercase() == target {
            return unescape_entities(&val);
        }
    }
    String::new()
}

/// Strip HTML comments, then <script>...</script> and <style>...</style> blocks.
pub fn strip_scripts_styles_comments(html: &str) -> String {
    let mut out = String::with_capacity(html.len());
    let mut i = 0;
    let b = html.as_bytes();
    while i < b.len() {
        if b[i] == b'<' {
            if starts_with_ci(html, i, b"<!--") {
                // skip to -->
                if let Some(end) = find_ci(html, i, b"-->") {
                    i = end + 3;
                    continue;
                }
            } else if starts_with_ci(html, i, b"<script") {
                if let Some(end) = find_tag_close(html, i, b"script") {
                    i = end;
                    continue;
                }
            } else if starts_with_ci(html, i, b"<style") {
                if let Some(end) = find_tag_close(html, i, b"style") {
                    i = end;
                    continue;
                }
            }
        }
        out.push(html[i..].chars().next().unwrap());
        i += html[i..].chars().next().unwrap().len_utf8();
    }
    out
}

fn starts_with_ci(hay: &str, pos: usize, needle: &[u8]) -> bool {
    let nb = needle.len();
    if pos + nb > hay.len() {
        return false;
    }
    // Byte-wise compare: slicing &str at arbitrary offsets panics on
    // multi-byte UTF-8 (Cyrillic bodies are common on OLX).
    hay.as_bytes()[pos..pos + nb].eq_ignore_ascii_case(needle)
}

fn find_ci(hay: &str, from: usize, needle: &[u8]) -> Option<usize> {
    let nb = needle.len();
    let bytes = hay.as_bytes();
    let mut i = from;
    while i + nb <= bytes.len() {
        if bytes[i..i + nb].eq_ignore_ascii_case(needle) {
            return Some(i);
        }
        i += 1;
    }
    None
}

/// Find the index just past the matching </tag> for a <tag ...> starting at `start`.
fn find_tag_close(hay: &str, start: usize, tag: &[u8]) -> Option<usize> {
    // skip to the '>' that ends the open tag (respecting quotes)
    let mut i = start;
    let mut quote: Option<u8> = None;
    while i < hay.len() {
        let c = hay.as_bytes()[i];
        if let Some(q) = quote {
            if c == q {
                quote = None;
            }
        } else if c == b'"' || c == b'\'' {
            quote = Some(c);
        } else if c == b'>' {
            i += 1;
            break;
        }
        i += 1;
    }
    find_ci(hay, i, format!("</{}", std::str::from_utf8(tag).unwrap()).as_bytes())
}

// ---------------------------------------------------------------------------
// parse_html — port of _CleanHTMLParser / parse_html
// ---------------------------------------------------------------------------

const SKIP_TAGS: &[&str] = &["script", "style", "noscript", "svg", "template", "iframe"];
const CHROME_TAGS: &[&str] = &["nav", "footer", "aside"];
const VOID_TAGS: &[&str] = &[
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
    "source", "track", "wbr",
];

pub struct HtmlLink {
    pub text: String,
    pub url: String,
}

pub struct HtmlImage {
    pub src: String,
    pub alt: String,
}

pub struct ParsedHtml {
    pub title: String,
    pub meta: HashMap<String, String>,
    pub headings: Vec<String>,
    pub text: String,
    pub lists: Vec<String>,
    pub tables: Vec<Vec<Vec<String>>>,
    pub links: Vec<HtmlLink>,
    pub images: Vec<HtmlImage>,
    pub json_ld: Vec<serde_json::Value>,
}

fn in_set(tags: &[&str], t: &str) -> bool {
    tags.iter().any(|x| *x == t)
}
fn flush_para(target: &mut Vec<String>, buf: &mut String) {
    let t = clean_text(buf);
    buf.clear();
    if !t.is_empty() {
        target.push(t);
    }
}


fn dedup_keep_order(items: Vec<String>) -> Vec<String> {
    let mut seen = std::collections::HashSet::new();
    let mut out = Vec::new();
    for it in items {
        if seen.insert(it.clone()) {
            out.push(it);
        }
    }
    out
}

struct Parser<'a> {
    base_url: &'a str,
    stack: Vec<(String, bool)>,
    in_title: bool,
    in_heading: Option<String>,
    in_json_ld: bool,
    in_link: Option<String>,
    in_table_cell: bool,
    in_table_row: bool,
    in_list_item: bool,
    in_main: usize,
    title_buf: String,
    heading_buf: String,
    link_buf: String,
    json_ld_buf: String,
    text_buf: String,
    main_text_buf: String,
    cell_buf: String,
    li_buf: String,
    meta: HashMap<String, String>,
    headings: Vec<String>,
    paragraphs: Vec<String>,
    main_paragraphs: Vec<String>,
    links: Vec<HtmlLink>,
    images: Vec<HtmlImage>,
    lists: Vec<String>,
    tables: Vec<Vec<Vec<String>>>,
    json_ld: Vec<serde_json::Value>,
    current_table: Vec<Vec<String>>,
    current_row: Vec<String>,
}

impl<'a> Parser<'a> {
    fn new(base_url: &'a str) -> Self {
        Self {
            base_url,
            stack: Vec::new(),
            in_title: false,
            in_heading: None,
            in_json_ld: false,
            in_link: None,
            in_table_cell: false,
            in_table_row: false,
            in_list_item: false,
            in_main: 0,
            title_buf: String::new(),
            heading_buf: String::new(),
            link_buf: String::new(),
            json_ld_buf: String::new(),
            text_buf: String::new(),
            main_text_buf: String::new(),
            cell_buf: String::new(),
            li_buf: String::new(),
            meta: HashMap::new(),
            headings: Vec::new(),
            paragraphs: Vec::new(),
            main_paragraphs: Vec::new(),
            links: Vec::new(),
            images: Vec::new(),
            lists: Vec::new(),
            tables: Vec::new(),
            json_ld: Vec::new(),
            current_table: Vec::new(),
            current_row: Vec::new(),
        }
    }

    fn is_skipped(&self) -> bool {
        self.stack.iter().any(|(_, s)| *s)
    }


    fn handle_data(&mut self, data: &str) {
        if self.in_json_ld {
            self.json_ld_buf.push_str(data);
            return;
        }
        if self.in_title {
            self.title_buf.push_str(data);
            return;
        }
        if self.is_skipped() {
            return;
        }
        if self.in_heading.is_some() {
            self.heading_buf.push_str(data);
        }
        if self.in_link.is_some() {
            self.link_buf.push_str(data);
        }
        if self.in_table_cell {
            self.cell_buf.push_str(data);
        }
        if self.in_list_item {
            self.li_buf.push_str(data);
        }
        if self.in_main > 0 {
            self.main_text_buf.push_str(data);
        }
        self.text_buf.push_str(data);
    }

    fn handle_start(&mut self, t: &str, attrs: &str) {
        let t = t.to_ascii_lowercase();
        let t_static: &'static str = match t.as_str() {
            "script" => "script",
            "style" => "style",
            "noscript" => "noscript",
            "svg" => "svg",
            "template" => "template",
            "iframe" => "iframe",
            "nav" => "nav",
            "footer" => "footer",
            "aside" => "aside",
            "meta" => "meta",
            "link" => "link",
            "title" => "title",
            "img" => "img",
            "a" => "a",
            "h1" => "h1",
            "h2" => "h2",
            "h3" => "h3",
            "main" => "main",
            "article" => "article",
            "table" => "table",
            "tr" => "tr",
            "td" => "td",
            "th" => "th",
            "li" => "li",
            "p" => "p",
            "div" => "div",
            "br" => "br",
            "section" => "section",
            _ => "",
        };
        let td = if t_static.is_empty() { t.as_str() } else { t_static };

        let ad_class = html_attr(attrs, "class");
        let ad_id = html_attr(attrs, "id");

        // script with JSON-LD type
        if t == "script" && html_attr(attrs, "type").to_ascii_lowercase().starts_with("application/ld+json") {
            self.in_json_ld = true;
            self.json_ld_buf.clear();
            self.stack.push(("script".to_string(), true));
            return;
        }

        let mut skip_here = in_set(SKIP_TAGS, td) || in_set(CHROME_TAGS, td);
        if !skip_here && !in_set(&["html", "head", "body", "main", "article"], td) {
            let cls_id = format!("{} {}", ad_class, ad_id);
            if !cls_id.trim().is_empty() && ad_hint(&cls_id) {
                skip_here = true;
            }
        }

        if t == "meta" && !self.is_skipped() {
            let mut name = html_attr(attrs, "name").to_ascii_lowercase();
            if name.is_empty() {
                name = html_attr(attrs, "property").to_ascii_lowercase();
            }
            let content = html_attr(attrs, "content");
            if in_set(&["description", "og:title", "og:description", "keywords"], &name)
                && !content.trim().is_empty()
            {
                self.meta.insert(name, clean_text(&content));
            }
            return;
        }

        if t == "link" && html_attr(attrs, "rel").to_ascii_lowercase() == "canonical" {
            let href = html_attr(attrs, "href");
            if !href.is_empty() {
                let n = normalize_url(&href, Some(self.base_url));
                if !n.is_empty() {
                    self.meta.insert("canonical".to_string(), n);
                }
            }
            return;
        }

        if t == "title" && !self.is_skipped() {
            self.in_title = true;
        }

        if in_set(VOID_TAGS, td) {
            if skip_here || self.is_skipped() {
                return;
            }
        } else {
            self.stack.push((td.to_string(), skip_here));
            if self.is_skipped() {
                return;
            }
        }

        if self.in_heading.is_some()
            && in_set(&["p", "div", "section", "article", "main", "h1", "h2", "h3", "ul", "ol", "table"], td)
        {
            let ht = clean_text(&self.heading_buf);
            self.heading_buf.clear();
            if !ht.is_empty() {
                self.headings.push(ht);
            }
            self.in_heading = None;
        }

        match td {
            "main" | "article" => self.in_main += 1,
            "h1" | "h2" | "h3" => {
                self.in_heading = Some(td.to_string());
                self.heading_buf.clear();
            }
            "a" => {
                let href = html_attr(attrs, "href").trim().to_string();
                if !href.is_empty()
                    && !href.to_ascii_lowercase().starts_with("javascript:")
                    && !href.to_ascii_lowercase().starts_with("mailto:")
                    && !href.to_ascii_lowercase().starts_with("tel:")
                    && !href.starts_with('#')
                {
                    let n = normalize_url(&href, Some(self.base_url));
                    self.in_link = if n.is_empty() { None } else { Some(n) };
                    self.link_buf.clear();
                }
            }
            "img" => {
                let src_attr = html_attr(attrs, "src");
                let src = normalize_url(&src_attr, Some(self.base_url));
                if !src.is_empty() {
                    let alt = clean_text(&html_attr(attrs, "alt"));
                    self.images.push(HtmlImage { src, alt });
                }
            }
            "table" => self.current_table = Vec::new(),
            "tr" => {
                self.in_table_row = true;
                self.current_row = Vec::new();
            }
            "td" | "th" => {
                self.in_table_cell = true;
                self.cell_buf.clear();
            }
            "li" => {
                self.in_list_item = true;
                self.li_buf.clear();
            }
            "p" | "div" | "br" | "section" => {
                if self.in_main > 0 {
                    let mut buf = std::mem::take(&mut self.main_text_buf);
                    flush_para(&mut self.main_paragraphs, &mut buf);
                    self.main_text_buf = buf;
                }
                let mut buf = std::mem::take(&mut self.text_buf);
                flush_para(&mut self.paragraphs, &mut buf);
                self.text_buf = buf;
            }
            _ => {}
        }
    }

    fn handle_end(&mut self, t: &str) {
        let t = t.to_ascii_lowercase();
        if t == "script" && self.in_json_ld {
            let raw = self.json_ld_buf.trim().to_string();
            self.json_ld_buf.clear();
            self.in_json_ld = false;
            if !raw.is_empty() {
                if let Ok(v) = serde_json::from_str::<serde_json::Value>(&raw) {
                    self.json_ld.push(v);
                }
            }
            if let Some(last) = self.stack.last() {
                if last.0 == "script" {
                    self.stack.pop();
                }
            }
            return;
        }

        if t == "title" {
            self.in_title = false;
        }
        if !self.is_skipped() {
            match t.as_str() {
                "h1" | "h2" | "h3" if self.in_heading.as_deref() == Some(t.as_str()) => {
                    let ht = clean_text(&self.heading_buf);
                    self.heading_buf.clear();
                    if !ht.is_empty() {
                        self.headings.push(ht);
                    }
                    self.in_heading = None;
                }
                "a" if self.in_link.is_some() => {
                    let lt = clean_text(&self.link_buf);
                    let url = self.in_link.take().unwrap_or_default();
                    self.links.push(HtmlLink { text: lt, url });
                }
                "td" | "th" if self.in_table_cell => {
                    let ct = clean_text(&self.cell_buf);
                    self.cell_buf.clear();
                    self.current_row.push(ct);
                    self.in_table_cell = false;
                }
                "tr" if self.in_table_row => {
                    if self.current_row.iter().any(|c| !c.is_empty()) {
                        self.current_table.push(self.current_row.clone());
                    }
                    self.current_row.clear();
                    self.in_table_row = false;
                }
                "table" => {
                    if !self.current_table.is_empty() {
                        self.tables.push(self.current_table.clone());
                    }
                    self.current_table.clear();
                }
                "li" if self.in_list_item => {
                    let lit = clean_text(&self.li_buf);
                    self.li_buf.clear();
                    if !lit.is_empty() {
                        self.lists.push(lit);
                    }
                    self.in_list_item = false;
                }
                "p" | "div" | "section" | "article" | "main" => {
                    if self.in_main > 0 {
                        let mut buf = std::mem::take(&mut self.main_text_buf);
                        flush_para(&mut self.main_paragraphs, &mut buf);
                        self.main_text_buf = buf;
                    }
                    let mut buf = std::mem::take(&mut self.text_buf);
                    flush_para(&mut self.paragraphs, &mut buf);
                    self.text_buf = buf;
                    if self.in_main > 0 && (t == "main" || t == "article") {
                        self.in_main -= 1;
                    }
                }
                _ => {}
            }
        }

        // Tolerant pop for malformed HTML: drop from the last matching tag onward.
        for i in (0..self.stack.len()).rev() {
            if self.stack[i].0 == t {
                self.stack.truncate(i);
                break;
            }
        }
    }

    fn finalize(mut self) -> ParsedHtml {
        if self.in_heading.is_some() {
            let ht = clean_text(&self.heading_buf);
            self.heading_buf.clear();
            if !ht.is_empty() {
                self.headings.push(ht);
            }
            self.in_heading = None;
        }
        if self.in_list_item {
            let lit = clean_text(&self.li_buf);
            self.li_buf.clear();
            if !lit.is_empty() {
                self.lists.push(lit);
            }
            self.in_list_item = false;
        }
        if self.in_table_cell {
            let ct = clean_text(&self.cell_buf);
            self.cell_buf.clear();
            self.current_row.push(ct);
            self.in_table_cell = false;
        }
        if self.in_table_row && self.current_row.iter().any(|c| !c.is_empty()) {
            self.current_table.push(self.current_row.clone());
            self.current_row.clear();
            self.in_table_row = false;
        }
        if !self.current_table.is_empty() {
            self.tables.push(self.current_table.clone());
            self.current_table.clear();
        }
        let mut buf = std::mem::take(&mut self.main_text_buf);
        flush_para(&mut self.main_paragraphs, &mut buf);
        self.main_text_buf = buf;
        buf = std::mem::take(&mut self.text_buf);
        flush_para(&mut self.paragraphs, &mut buf);
        self.text_buf = buf;

        let title = {
            let t = clean_text(&self.title_buf);
            if t.is_empty() {
                self.meta.get("og:title").cloned().unwrap_or_default()
            } else {
                t
            }
        };
        let chosen = if self.main_paragraphs.is_empty() {
            &self.paragraphs
        } else {
            &self.main_paragraphs
        };
        let text = dedup_keep_order(chosen.clone()).join("\n");

        // Deduplicate links by url
        let mut seen_urls = std::collections::HashSet::new();
        let mut uniq_links: Vec<HtmlLink> = Vec::new();
        for ln in self.links {
            if seen_urls.insert(ln.url.clone()) {
                uniq_links.push(ln);
            }
        }

        ParsedHtml {
            title,
            meta: self.meta,
            headings: dedup_keep_order(self.headings),
            text,
            lists: dedup_keep_order(self.lists),
            tables: self.tables,
            links: uniq_links,
            images: self.images,
            json_ld: self.json_ld,
        }
    }
}

/// parse_html: single-pass linear tokenizer + _CleanHTMLParser state machine.
/// Mirrors Python HTMLParser event order: text runs -> handle_data,
/// <tag attrs> -> handle_start, </tag> -> handle_end. Comments, DOCTYPE/CDATA/PI
/// and non-JSON-LD script/style/noscript content are dropped (CDATA semantics).
pub fn parse_html(raw_html: &str, base_url: &str, max_chars: usize) -> ParsedHtml {
    let mut parser = Parser::new(base_url);
    let bytes = raw_html.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] != b'<' {
            // text run until the next '<'
            let start = i;
            while i < bytes.len() && bytes[i] != b'<' {
                i += 1;
            }
            parser.handle_data(&raw_html[start..i]);
            continue;
        }
        if i + 1 >= bytes.len() {
            parser.handle_data("<");
            i += 1;
            continue;
        }
        let c1 = bytes[i + 1];
        if !(c1.is_ascii_alphabetic() || c1 == b'/' || c1 == b'!' || c1 == b'?') {
            // '<' not followed by a tag char: emit as text (HTMLParser behavior)
            parser.handle_data("<");
            i += 1;
            continue;
        }
        if starts_with_ci(raw_html, i, b"<!--") {
            match find_ci(raw_html, i, b"-->") {
                Some(e) => i = e + 3,
                None => i = raw_html.len(),
            }
            continue;
        }
        if c1 == b'!' || c1 == b'?' {
            // DOCTYPE / CDATA / processing instruction: skip to '>'
            match raw_html[i..].find('>') {
                Some(off) => i += off + 1,
                None => i = raw_html.len(),
            }
            continue;
        }
        if starts_with_ci(raw_html, i, b"<script") {
            let open_end = match find_open_tag_end(raw_html, i) {
                Some(e) => e,
                None => {
                    i = raw_html.len();
                    continue;
                }
            };
            let tag_body = &raw_html[i + 1..open_end];
            let (name, attrs) = split_tag(tag_body);
            let is_jsonld =
                name == "script"
                    && html_attr(&attrs, "type").to_ascii_lowercase().starts_with("application/ld+json");
            if is_jsonld {
                parser.handle_start("script", &attrs);
                // raw text until </script (CDATA semantics)
                let mut j = open_end;
                while j < bytes.len() && !starts_with_ci(raw_html, j, b"</script") {
                    j += 1;
                }
                if j < bytes.len() {
                    parser.handle_data(&raw_html[open_end..j]);
                    i = match find_ci(raw_html, j, b">") {
                        Some(g) => g + 1,
                        None => raw_html.len(),
                    };
                } else {
                    i = raw_html.len();
                }
                parser.handle_end("script");
            } else {
                // plain script: drop content entirely
                i = match find_tag_close(raw_html, i, b"script") {
                    Some(c) => c,
                    None => raw_html.len(),
                };
            }
            continue;
        }
        if starts_with_ci(raw_html, i, b"<style") || starts_with_ci(raw_html, i, b"<noscript") {
            let tag: &[u8] = if starts_with_ci(raw_html, i, b"<style") {
                b"style"
            } else {
                b"noscript"
            };
            i = match find_tag_close(raw_html, i, tag) {
                Some(c) => c,
                None => raw_html.len(),
            };
            continue;
        }
        // regular tag
        let open_end = match find_open_tag_end(raw_html, i) {
            Some(e) => e,
            None => {
                i = raw_html.len();
                continue;
            }
        };
        let tag_body = &raw_html[i + 1..open_end];
        if tag_body.starts_with('/') {
            // closing tag
            let (name, _) = split_tag(&tag_body[1..]);
            if !name.is_empty() {
                parser.handle_end(&name);
            }
            i = open_end;
            continue;
        }
        let (name, attrs) = split_tag(tag_body);
        if name.is_empty() {
            i = open_end;
            continue;
        }
        parser.handle_start(&name, &attrs);
        // element content (if any) is processed by the main loop; nesting
        // works naturally because closing tags emit their own handle_end.
        i = open_end;
    }
    let mut doc = parser.finalize();
    // max_chars truncation on text
    let mut text = std::mem::take(&mut doc.text);
    if max_chars > 0 && text.chars().count() > max_chars {
        let mut trimmed: String = text.chars().take(max_chars - 1).collect();
        trimmed = trimmed.trim_end().to_string();
        text = format!("{}\u{2026}", trimmed);
    }
    doc.text = text;
    doc
}
/// Split a tag body (text between '<' and '>') into a lowercase tag name
/// and the attribute string. Tag name is [a-zA-Z][a-zA-Z0-9]* (HTML spec):
/// the old scan stopped at the first non-letter, so "<h1>" parsed as tag "h".
fn split_tag(tag_body: &str) -> (String, String) {
    let tb = tag_body.as_bytes();
    let mut name_end = 0;
    if tb.first().map_or(false, |b| b.is_ascii_alphabetic()) {
        name_end = 1;
        while name_end < tb.len() && tb[name_end].is_ascii_alphanumeric() {
            name_end += 1;
        }
    }
    (tag_body[..name_end].to_ascii_lowercase(), tag_body[name_end..].to_string())
}
/// Find the index just past the '>' that closes the open tag starting at `start` (quote-aware).
fn find_open_tag_end(hay: &str, start: usize) -> Option<usize> {
    let mut i = start;
    let mut quote: Option<u8> = None;
    while i < hay.len() {
        let c = hay.as_bytes()[i];
        if let Some(q) = quote {
            if c == q {
                quote = None;
            }
        } else if c == b'"' || c == b'\'' {
            quote = Some(c);
        } else if c == b'>' {
            return Some(i + 1);
        }
        i += 1;
    }
    None
}

// ---------------------------------------------------------------------------
// _extract_json_ld_objects — all <script type="application/ld+json"> payloads,
// flattened (lists recursed, @graph lists recursed, dicts collected).
// ---------------------------------------------------------------------------

fn collect_json_ld(node: &serde_json::Value, objs: &mut Vec<serde_json::Value>) {
    match node {
        serde_json::Value::Array(items) => {
            for x in items {
                collect_json_ld(x, objs);
            }
        }
        serde_json::Value::Object(map) => {
            objs.push(node.clone());
            if let Some(graph) = map.get("@graph") {
                if graph.is_array() {
                    collect_json_ld(graph, objs);
                }
            }
        }
        _ => {}
    }
}

pub fn extract_json_ld_objects(raw_html: &str) -> Vec<serde_json::Value> {
    let mut objs: Vec<serde_json::Value> = Vec::new();
    // strip HTML comments first (commented-out script blocks are not live markup)
    let html = strip_comments_only(raw_html);
    let bytes = html.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'<' && starts_with_ci(&html, i, b"<script") {
            let open_end = match find_open_tag_end(&html, i) {
                Some(e) => e,
                None => break,
            };
            let attrs = &html[i + 7..open_end];
            let is_jsonld = html_attr(attrs, "type").to_ascii_lowercase().starts_with("application/ld+json");
            if is_jsonld {
                // JSON-LD payload lives between the open tag's '>' and </script>
                if let Some(close) = find_ci(&html, open_end, b"</script") {
                    let blob = html[open_end..close].trim();
                    if !blob.is_empty() {
                        if let Ok(data) = serde_json::from_str::<serde_json::Value>(blob) {
                            collect_json_ld(&data, &mut objs);
                        }
                    }
                    i = match find_ci(&html, close, b">") {
                        Some(g) => g + 1,
                        None => close,
                    };
                    continue;
                }
            }
            i = open_end;
            continue;
        }
        i += 1;
    }
    objs
}

/// Strip HTML comments only (no script/style removal) — used by extract_json_ld_objects.
fn strip_comments_only(html: &str) -> String {
    let mut out = String::with_capacity(html.len());
    let mut i = 0;
    let bytes = html.as_bytes();
    while i < bytes.len() {
        if bytes[i] == b'<' && starts_with_ci(html, i, b"<!--") {
            if let Some(end) = find_ci(html, i, b"-->") {
                i = end + 3;
                continue;
            }
            i = html.len();
            continue;
        }
        let c = html[i..].chars().next().unwrap();
        out.push(c);
        i += c.len_utf8();
    }
    out
}

// ---------------------------------------------------------------------------
// _extract_prerendered_state — decode window.__PRERENDERED_STATE__ = "<blob>";
// ---------------------------------------------------------------------------

pub fn extract_prerendered_state(raw_html: &str) -> Option<serde_json::Value> {
    let marker = "window.__PRERENDERED_STATE__";
    let bytes = raw_html.as_bytes();
    let mb = marker.as_bytes();
    let mut i = 0;
    while i + mb.len() <= bytes.len() {
        if bytes[i..i + mb.len()].eq_ignore_ascii_case(mb) {
            // locate '=' after the marker
            let mut j = i + mb.len();
            while j < bytes.len() && (bytes[j] == b' ' || bytes[j] == b'\t' || bytes[j] == b'\n' || bytes[j] == b'\r') {
                j += 1;
            }
            if j >= bytes.len() || bytes[j] != b'=' {
                i += 1;
                continue;
            }
            j += 1;
            while j < bytes.len() && (bytes[j] == b' ' || bytes[j] == b'\t' || bytes[j] == b'\n' || bytes[j] == b'\r') {
                j += 1;
            }
            if j >= bytes.len() || bytes[j] != b'"' {
                i += 1;
                continue;
            }
            // scan the JSON string literal
            let start = j + 1;
            let mut k = start;
            while k < bytes.len() {
                let c = bytes[k];
                if c == b'\\' {
                    k += 2;
                    continue;
                }
                if c == b'"' {
                    break;
                }
                k += 1;
            }
            if k >= bytes.len() {
                return None;
            }
            let blob = &raw_html[start..k];
            // json.loads('"' + blob + '"') -> inner string
            let inner: String = serde_json::from_str(&format!("\"{}\"", blob)).ok()?;
            let state: serde_json::Value = serde_json::from_str(&inner).ok()?;
            if state.is_object() {
                return Some(state);
            }
            return None;
        }
        i += 1;
    }
    None
}

/// _prerendered_listing_meta: (totalElements, totalPages) or (None, None).
pub fn prerendered_listing_meta(raw_html: &str) -> (Option<i64>, Option<i64>) {
    let state = match extract_prerendered_state(raw_html) {
        Some(s) => s,
        None => return (None, None),
    };
    let listing = state.get("listing").and_then(|l| l.get("listing"));
    let listing = match listing {
        Some(serde_json::Value::Object(map)) => map,
        _ => return (None, None),
    };
    let get_int = |key: &str| -> Option<i64> {
        let v = listing.get(key)?;
        match v {
            serde_json::Value::Number(n) if n.is_i64() => Some(n.as_i64().unwrap()),
            _ => None,
        }
    };
    (get_int("totalElements"), get_int("totalPages"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn multibyte_bodies_do_not_panic() {
        // Live OLX pages are full of Cyrillic; slicing &str at arbitrary byte
        // offsets used to panic on char boundaries here.
        let html = "<div>Привіт світ</div><script>var x = 'тест';</script><style>.a{}</style><!-- коментар -->";
        let stripped = strip_scripts_styles_comments(html);
        assert!(stripped.contains("Привіт світ"));
        assert!(!stripped.contains("тест"));
        assert!(!stripped.contains("коментар"));
        // find_ci / starts_with_ci must not panic when offsets land inside
        // multi-byte characters
        assert!(find_ci(html, 0, b"<DIV").is_some());
        assert_eq!(find_ci("Привіт", 2, "ри".as_bytes()), Some(2));
        assert!(starts_with_ci("Привіт", 0, "Пр".as_bytes()));
        assert!(!starts_with_ci("Привіт", 0, "прив".as_bytes()));
    }

    #[test]
    fn unescape_multibyte_text_is_not_mojibake() {
        // Regression: bytes[i] as char used to push each UTF-8 byte as a
        // Latin-1 char, corrupting non-ASCII text around entities.
        assert_eq!(unescape_entities("&amp;Привіт світ"), "&Привіт світ");
        assert_eq!(unescape_entities("Ціна &amp; 100 ₴"), "Ціна & 100 ₴");
        assert_eq!(clean_text("&nbsp;Привіт&nbsp;"), "Привіт");
        // plain text untouched
        assert_eq!(unescape_entities("Привіт світ 123"), "Привіт світ 123");
    }

    #[test]
    fn unescape_named_refs_match_python() {
        // fixtures verified against python3 html.unescape
        assert_eq!(unescape_entities("&amp;"), "&");
        assert_eq!(unescape_entities("&amp"), "&"); // bare, no ';'
        assert_eq!(unescape_entities("&gt"), ">");
        assert_eq!(unescape_entities("&gtx;"), ">x;"); // longest-prefix fallback
        assert_eq!(unescape_entities("&notanentity;"), "\u{AC}anentity;");
        assert_eq!(unescape_entities("&NotAnEntity;"), "&NotAnEntity;"); // case-sensitive
        assert_eq!(unescape_entities("&a;"), "&a;"); // unknown short ref stays literal
        assert_eq!(unescape_entities("&copy;"), "\u{A9}");
        assert_eq!(unescape_entities("&nbsp;"), "\u{A0}");
        assert_eq!(unescape_entities("AT&T"), "AT&T");
        assert_eq!(unescape_entities("&AT&T;"), "&AT&T;");
    }

    #[test]
    fn unescape_numeric_refs_match_python() {
        assert_eq!(unescape_entities("&#38;"), "&");
        assert_eq!(unescape_entities("&#38"), "&"); // bare decimal decodes too
        assert_eq!(unescape_entities("&#x26;"), "&");
        assert_eq!(unescape_entities("&#x1F600;"), "\u{1F600}");
        assert_eq!(unescape_entities("&#xD83D;"), "\u{FFFD}"); // lone surrogate → U+FFFD, no folding
        assert_eq!(unescape_entities("&#0;"), "\u{FFFD}");
        assert_eq!(unescape_entities("&#13;"), "\r"); // _invalid_charrefs
        assert_eq!(unescape_entities("&#128;"), "\u{20AC}"); // _invalid_charrefs (windows-1252)
        assert_eq!(unescape_entities("&#5;"), ""); // _invalid_codepoints → empty
        assert_eq!(unescape_entities("&#x110000;"), "\u{FFFD}"); // > 0x10FFFF
        assert_eq!(unescape_entities("&#x10FFFF;"), ""); // in _invalid_codepoints
        assert_eq!(unescape_entities("&#99999999999999999999;"), "\u{FFFD}"); // u64 overflow
        assert_eq!(unescape_entities("&#38;abc"), "&abc");
    }

    #[test]
    fn html_attr_multibyte_and_quotes() {
        // Regression: quoted values used to be byte-pushed (mojibake).
        assert_eq!(html_attr("href='Привіт' lang=\"en\"", "href"), "Привіт");
        assert_eq!(html_attr("title=\"it's > ok\" class=\"x\"", "title"), "it's > ok");
        assert_eq!(html_attr("data-x=Привіт", "data-x"), "Привіт");
        assert_eq!(html_attr("", "missing"), "");
    }

    #[test]
    fn split_tag_matches_html_name_pattern() {
        // Regression: "<h1>" used to parse as tag "h" with attrs "1".
        assert_eq!(split_tag("h1"), ("h1".to_string(), String::new()));
        assert_eq!(split_tag("h6 class=\"x\""), ("h6".to_string(), " class=\"x\"".to_string()));
        assert_eq!(split_tag("div"), ("div".to_string(), String::new()));
        assert_eq!(split_tag("img1 src=\"a.png\""), ("img1".to_string(), " src=\"a.png\"".to_string()));
    }

    #[test]
    fn open_tag_end_respects_quoted_gt() {
        // Regression: "<a title=\"it's > ok\">" used to end at the '>' inside
        // the quoted value (quote toggling instead of tracking the opener).
        let html = "<a title=\"it's > ok\">link</a>";
        let end = find_open_tag_end(html, 0).expect("open tag end");
        assert_eq!(&html[..end], "<a title=\"it's > ok\">");
        let html2 = "<div data-html='<b>bold > me</b>'>x</div>";
        let end2 = find_open_tag_end(html2, 0).expect("open tag end");
        assert_eq!(&html2[..end2], "<div data-html='<b>bold > me</b>'>");
    }
}