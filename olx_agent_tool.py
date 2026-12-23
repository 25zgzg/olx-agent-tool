#!/usr/bin/env python3
"""
olx_agent_tool.py — token-efficient OLX.ua CLI parser for AI agents.

Uses only Python standard library so it runs in minimal containers (e.g. Alpine/Podman)
with zero extra dependencies. Built as a clean prototype ready to port to Rust
(`reqwest` + `serde` + `rusqlite` + `clap`).

Subcommands:
  search     Search OLX.ua offers with local filtering & SQLite dedup.
  detail     Fetch a single offer by ID with stripped description text.
  gpu-watch  Run a preset watchlist scan for AI-server GPUs (tiers 1 & 2, blacklist applied).
"""

from __future__ import annotations

import argparse
import dataclasses
import html
import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

API_BASE = "https://www.olx.ua/api/v1/offers"
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "uk-UA,uk;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://www.olx.ua/",
}

# Pre-configured GPU watchlist matching the user's AI-server spec.
GPU_WATCHLIST: list[dict[str, Any]] = [
    # Tier 1: Cheap max VRAM (Linux, headless)
    {"tier": "T1", "query": "Vega Frontier Edition", "max_price": 12000},
    {"tier": "T1", "query": "Radeon Pro WX 9100", "max_price": 15000},
    {"tier": "T1", "query": "Instinct MI25", "max_price": 12000},
    {"tier": "T1", "query": "Tesla P40", "max_price": 20000},
    {"tier": "T1", "query": "Tesla P100", "max_price": 15000},
    {"tier": "T1", "query": "Instinct MI50", "max_price": 22000},
    # Tier 2: Plug-and-play (LLM + Whisper/VoiceStudio)
    {"tier": "T2", "query": "RTX 3060 12GB", "max_price": 14000},
    {"tier": "T2", "query": "RX 6800", "max_price": 18000},
    {"tier": "T2", "query": "RX 6900 XT", "max_price": 24000},
    {"tier": "T2", "query": "RTX 4060 Ti 16GB", "max_price": 26000},
    {"tier": "T2", "query": "RTX 5060 Ti 16GB", "max_price": 32000},
    {"tier": "T2", "query": "RTX 3090", "max_price": 42000},
]

# Reject dead architectures, mining variants, <=8GB cards, broken cards, and accessories.
DEFAULT_BLACKLIST_RE = re.compile(
    r"(?:"
    r"\b(?:k80|m10|m40|m60|grid\s*k[12])\b|"
    r"\b(?:mining|cmp|hx|p106|p104|p102)\b|"
    r"\b(?<![\d.,])[1-8]\s*(?:gb|гб)\b(?!\s*/\s*(?:s|с|сек)\b)|"
    r"\b(?:4060\s*ti|5060\s*ti|3060)\s*8\b|"
    r"коробк|кулер|охлажд|охолодж|водянок|водоблок|backplate|райзер|кабель|"
    r"перехідник|переходник|на\s*запчаст|несправн|не\s*робоч|нерабоч|"
    r"артефакт|відвал|отвал|прогар|під\s*відновл|под\s*восстановл"
    r")",
    re.IGNORECASE,
)

SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
TAG_RE = re.compile(r"<[^>]+>")


@dataclasses.dataclass
class Offer:
    id: int
    title: str
    price: int | None
    currency: str
    city: str
    url: str
    condition: str
    business: bool
    promoted: bool
    created: str
    description: str = ""
    tier: str = ""
    status: str = "new"  # new | drop(...) | seen

    def to_compact_dict(self, include_desc: bool = False) -> dict[str, Any]:
        row: dict[str, Any] = {
            "id": self.id,
            "t": self.title,
            "p": f"{self.price} {self.currency}" if self.price is not None else "n/a",
            "c": self.city,
            "st": self.status,
            "u": self.url,
        }
        if self.tier:
            row["tier"] = self.tier
        if self.condition:
            row["cond"] = self.condition
        if self.business:
            row["biz"] = 1
        if self.created:
            row["d"] = self.created
        if include_desc and self.description:
            row["desc"] = self.description
        return row

    @staticmethod
    def _clean_tsv(val: str) -> str:
        return val.replace("\t", " ").replace("\r", " ").replace("\n", " ").strip()

    def to_tsv_line(self, include_desc: bool = False) -> str:
        price_str = f"{self.price}{self.currency}" if self.price is not None else "n/a"
        flags = []
        if self.tier:
            flags.append(self.tier)
        if self.status != "seen":
            flags.append(self.status)
        if self.condition:
            flags.append(self._clean_tsv(self.condition))
        if self.business:
            flags.append("biz")
        flag_str = ",".join(flags)
        parts = [
            str(self.id),
            price_str,
            flag_str,
            self._clean_tsv(self.city),
            self._clean_tsv(self.title),
            self._clean_tsv(self.url),
        ]
        if include_desc and self.description:
            parts.append(self._clean_tsv(self.description))
        return "\t".join(parts)


def strip_html(raw: str, max_chars: int = 240) -> str:
    if not raw:
        return ""
    text = SCRIPT_STYLE_RE.sub(" ", raw)
    text = re.sub(r"<br\s*/?>", " ", text, flags=re.IGNORECASE)
    text = TAG_RE.sub("", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if max_chars > 0 and len(text) > max_chars:
        return text[: max_chars - 1].rstrip() + "…"
    return text


def http_get_json(url: str, timeout: int = 15, retries: int = 2) -> dict[str, Any]:
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=DEFAULT_HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_body = resp.read()
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            if e.code == 403:
                raise RuntimeError(
                    f"HTTP 403 from OLX API ({url}). Likely Cloudflare/IP block; "
                    "try lower rate, residential IP, or a browser fallback."
                ) from e
            raise RuntimeError(f"HTTP {e.code} from OLX API: {url}") from e
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last_err = e
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise RuntimeError(f"Request failed ({url}): {e}") from e
        # Malformed/empty/undecodable JSON is not transient: fail immediately without retries.
        try:
            body = raw_body.decode("utf-8")
            if not body.strip():
                raise ValueError("Empty response body from OLX API")
            data = json.loads(body)
            if not isinstance(data, dict):
                raise ValueError("Expected JSON object from OLX API")
        except (ValueError, UnicodeDecodeError) as e:
            raise RuntimeError(f"Request failed ({url}): {e}") from e
        return data
    raise RuntimeError(f"Request failed after retries ({url}): {last_err}")


def parse_offer(item: dict[str, Any], max_desc_chars: int = 0) -> Offer:
    if not isinstance(item, dict) or "id" not in item:
        raise ValueError("Offer missing required 'id' field")
    raw_id = item["id"]
    if isinstance(raw_id, bool):
        raise ValueError("Invalid 'id' field")
    try:
        offer_id = int(raw_id)
    except (TypeError, ValueError, OverflowError) as e:
        raise ValueError("Invalid 'id' field") from e
    price_val: int | None = None
    currency = "UAH"
    condition = ""

    for param in item.get("params") or []:
        if not isinstance(param, dict):
            continue
        key = param.get("key")
        val = param.get("value") or {}
        if not isinstance(val, dict):
            continue
        if key == "price":
            raw_v = val.get("value")
            if isinstance(raw_v, (int, float)) and not isinstance(raw_v, bool):
                try:
                    price_val = int(raw_v)
                except (OverflowError, ValueError):
                    price_val = None
            cur = val.get("currency")
            if isinstance(cur, str) and cur:
                currency = cur
        elif key == "state":
            lbl = val.get("label") or val.get("key") or ""
            if isinstance(lbl, str):
                condition = lbl.strip()

    loc = item.get("location") or {}
    city = (loc.get("city") or {}).get("name") or (loc.get("region") or {}).get("name") or ""
    created = str(item.get("last_refresh_time") or item.get("created_time") or "")[:10]
    promo = item.get("promotion") or {}
    promoted = bool(promo.get("highlighted") or promo.get("top_ad") or promo.get("urgent"))
    desc = strip_html(str(item.get("description") or ""), max_desc_chars) if max_desc_chars > 0 else ""

    return Offer(
        id=offer_id,
        title=str(item.get("title") or "").strip(),
        price=price_val,
        currency=currency,
        city=str(city).strip(),
        url=str(item.get("url") or "").strip(),
        condition=condition,
        business=bool(item.get("business")),
        promoted=promoted,
        created=created,
        description=desc,
    )


def fetch_offers(
    query: str,
    limit: int = 20,
    offset: int = 0,
    category_id: int | None = None,
    min_price: int | None = None,
    max_price: int | None = None,
    currency: str = "UAH",
    sort_by: str = "created_at:desc",
    max_desc_chars: int = 0,
) -> list[Offer]:
    params: dict[str, Any] = {
        "query": query,
        "offset": offset,
        "limit": min(max(limit, 1), 50),
        "sort_by": sort_by,
        "currency": currency,
    }
    if category_id is not None:
        params["category_id"] = category_id
    if min_price is not None:
        params["filter_float_price:from"] = min_price
    if max_price is not None:
        params["filter_float_price:to"] = max_price

    url = f"{API_BASE}/?{urllib.parse.urlencode(params)}"
    payload = http_get_json(url)
    items = payload.get("data") or []
    offers: list[Offer] = []
    for item in items:
        try:
            offers.append(parse_offer(item, max_desc_chars=max_desc_chars))
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            print(f"[warn] skipped malformed offer: {e}", file=sys.stderr)
    return offers


def init_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS seen_offers (
            id INTEGER PRIMARY KEY,
            title TEXT NOT NULL,
            last_price INTEGER,
            currency TEXT,
            url TEXT,
            first_seen_ts INTEGER NOT NULL,
            last_seen_ts INTEGER NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def apply_dedup(conn: sqlite3.Connection, offers: list[Offer], only_new: bool) -> list[Offer]:
    now = int(time.time())
    out: list[Offer] = []
    for offer in offers:
        cur = conn.execute(
            "SELECT last_price, currency FROM seen_offers WHERE id = ?", (offer.id,)
        ).fetchone()
        if cur is None:
            offer.status = "new"
            conn.execute(
                """
                INSERT INTO seen_offers (id, title, last_price, currency, url, first_seen_ts, last_seen_ts)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (offer.id, offer.title, offer.price, offer.currency, offer.url, now, now),
            )
            out.append(offer)
        else:
            prev_price, prev_currency = cur
            currency_changed = (prev_currency or "").upper() != (offer.currency or "").upper()
            if offer.price is not None and currency_changed:
                # 10000 UAH -> 500 USD is a currency switch, not a price drop: reset baseline.
                offer.status = "seen"
                if not only_new:
                    out.append(offer)
                conn.execute(
                    "UPDATE seen_offers SET last_price = ?, currency = ?, last_seen_ts = ? WHERE id = ?",
                    (offer.price, offer.currency, now, offer.id),
                )
            else:
                if offer.price is not None and prev_price is not None and offer.price < prev_price:
                    offer.status = f"drop({prev_price}->{offer.price})"
                    out.append(offer)
                else:
                    offer.status = "seen"
                    if not only_new:
                        out.append(offer)
                conn.execute(
                    "UPDATE seen_offers SET last_price = COALESCE(?, last_price), last_seen_ts = ? WHERE id = ?",
                    (offer.price, now, offer.id),
                )
    conn.commit()
    return out


def filter_offers(
    offers: list[Offer],
    exclude_re: re.Pattern[str] | None,
    must_match_re: re.Pattern[str] | None,
    skip_promoted: bool,
    max_price: int | None = None,
    min_price: int | None = None,
    currency: str = "UAH",
) -> list[Offer]:
    kept: list[Offer] = []
    seen_ids: set[int] = set()
    for o in offers:
        if o.id in seen_ids:
            continue
        if skip_promoted and o.promoted:
            continue
        # Price bounds apply only to offers in the requested currency (case-insensitive):
        # a 500 USD listing must not be judged against UAH bounds and vice versa.
        if o.price is not None and str(o.currency or currency).upper() == str(currency).upper():
            if max_price is not None and o.price > max_price:
                continue
            if min_price is not None and o.price < min_price:
                continue
        haystack = f"{o.title} {o.description}"
        if exclude_re and exclude_re.search(haystack):
            continue
        if must_match_re and not must_match_re.search(haystack):
            continue
        seen_ids.add(o.id)
        kept.append(o)
    return kept


def emit_offers(offers: list[Offer], fmt: str, include_desc: bool) -> None:
    if fmt == "tsv":
        cols = ["id", "price", "flags", "city", "title", "url"]
        if include_desc:
            cols.append("desc")
        print("\t".join(cols))
        for o in offers:
            print(o.to_tsv_line(include_desc=include_desc))
    elif fmt == "json":
        rows = [o.to_compact_dict(include_desc=include_desc) for o in offers]
        print(json.dumps(rows, ensure_ascii=False, separators=(",", ":")))
    else:
        rows = [o.to_compact_dict(include_desc=include_desc) for o in offers]
        print(json.dumps(rows, ensure_ascii=False, indent=2))


def cmd_search(args: argparse.Namespace) -> int:
    desc_chars = args.desc_chars if args.include_desc else 0
    offers = fetch_offers(
        query=args.query,
        limit=args.limit,
        offset=args.offset,
        category_id=args.category_id,
        min_price=args.min_price,
        max_price=args.max_price,
        currency=args.currency,
        sort_by=args.sort,
        max_desc_chars=desc_chars,
    )
    try:
        exclude_re = re.compile(args.exclude, re.IGNORECASE) if args.exclude else None
        must_re = re.compile(args.must_match, re.IGNORECASE) if args.must_match else None
    except re.error as e:
        raise RuntimeError(f"Invalid regex: {e}") from e
    offers = filter_offers(
        offers,
        exclude_re,
        must_re,
        args.skip_promoted,
        args.max_price,
        min_price=args.min_price,
        currency=args.currency,
    )

    if args.db:
        conn = init_db(Path(args.db))
        try:
            offers = apply_dedup(conn, offers, only_new=args.only_new)
        finally:
            conn.close()

    emit_offers(offers, args.format, args.include_desc)
    return 0


def cmd_detail(args: argparse.Namespace) -> int:
    url = f"{API_BASE}/{args.offer_id}/"
    payload = http_get_json(url)
    item = payload.get("data") or payload
    try:
        offer = parse_offer(item, max_desc_chars=args.max_chars)
    except ValueError as e:
        raise RuntimeError(f"Malformed offer payload: {e}") from e
    out = offer.to_compact_dict(include_desc=True)
    if args.format == "json-pretty":
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
    return 0


def cmd_gpu_watch(args: argparse.Namespace) -> int:
    desc_chars = args.desc_chars if args.include_desc else 0
    collected: list[Offer] = []
    seen_batch: set[int] = set()
    errors: list[str] = []

    processed = 0
    for entry in GPU_WATCHLIST:
        if args.tier != "all" and entry["tier"] != args.tier:
            continue
        if processed > 0 and args.delay > 0:
            time.sleep(args.delay)
        processed += 1
        try:
            offers = fetch_offers(
                query=entry["query"],
                limit=args.limit_per_query,
                max_price=entry["max_price"],
                currency="UAH",
                sort_by="filter_float_price:asc",
                max_desc_chars=desc_chars,
            )
        except RuntimeError as e:
            errors.append(f"{entry['query']}: {e}")
            continue

        filtered = filter_offers(
            offers,
            exclude_re=DEFAULT_BLACKLIST_RE,
            must_match_re=None,
            skip_promoted=args.skip_promoted,
            max_price=entry["max_price"],
        )
        for o in filtered:
            if o.id in seen_batch:
                continue
            seen_batch.add(o.id)
            o.tier = entry["tier"]
            collected.append(o)

    if args.db:
        conn = init_db(Path(args.db))
        try:
            collected = apply_dedup(conn, collected, only_new=args.only_new)
        finally:
            conn.close()

    collected.sort(key=lambda o: (o.tier, o.price if o.price is not None else 10**9))
    emit_offers(collected, args.format, args.include_desc)
    if errors:
        print(f"[warn] {len(errors)} queries failed: " + "; ".join(errors), file=sys.stderr)
        return 2 if not collected else 0
    return 0


class _JsonArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that reports usage errors as one JSON line on stderr (exit 2), not plain usage text."""

    def error(self, message: str) -> None:
        print(json.dumps({"error_code": "INVALID_INPUT", "message": message}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(2)


def build_parser() -> argparse.ArgumentParser:
    p = _JsonArgumentParser(
        prog="olx_agent_tool",
        description="Token-efficient OLX.ua JSON parser for AI agents.",
    )
    sub = p.add_subparsers(dest="cmd", required=True, parser_class=_JsonArgumentParser)

    s = sub.add_parser("search", help="Search OLX.ua listings.")
    s.add_argument("query", help="Search query string.")
    s.add_argument("--limit", type=int, default=20)
    s.add_argument("--offset", type=int, default=0)
    s.add_argument("--category-id", type=int, default=None)
    s.add_argument("--min-price", type=int, default=None)
    s.add_argument("--max-price", type=int, default=None)
    s.add_argument("--currency", default="UAH")
    s.add_argument("--sort", default="created_at:desc")
    s.add_argument("--exclude", default=None, help="Regex to exclude matching title/desc.")
    s.add_argument("--must-match", default=None, help="Regex that must match title/desc.")
    s.add_argument("--skip-promoted", action="store_true")
    s.add_argument("--include-desc", action="store_true")
    s.add_argument("--desc-chars", type=int, default=200)
    s.add_argument("--db", default=None, help="Path to SQLite dedup cache.")
    s.add_argument("--only-new", action="store_true", help="Emit only new or price-dropped ads.")
    s.add_argument("--format", choices=["tsv", "json", "json-pretty"], default="tsv")
    s.set_defaults(func=cmd_search)

    d = sub.add_parser("detail", help="Fetch single offer details by ID.")
    d.add_argument("offer_id", type=int)
    d.add_argument("--max-chars", type=int, default=800)
    d.add_argument("--format", choices=["json", "json-pretty"], default="json")
    d.set_defaults(func=cmd_detail)

    g = sub.add_parser("gpu-watch", help="Scan preset AI-server GPU watchlist (T1 & T2).")
    g.add_argument("--tier", choices=["all", "T1", "T2"], default="all")
    g.add_argument("--limit-per-query", type=int, default=10)
    g.add_argument("--delay", type=float, default=1.2, help="Seconds between requests.")
    g.add_argument("--skip-promoted", action="store_true")
    g.add_argument("--include-desc", action="store_true")
    g.add_argument("--desc-chars", type=int, default=180)
    g.add_argument("--db", default="olx_cache.db")
    g.add_argument("--only-new", action="store_true")
    g.add_argument("--format", choices=["tsv", "json", "json-pretty"], default="tsv")
    g.set_defaults(func=cmd_gpu_watch)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except RuntimeError as e:
        print(json.dumps({"error": str(e)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
