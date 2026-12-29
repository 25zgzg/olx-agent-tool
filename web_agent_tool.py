#!/usr/bin/env python3
"""
web_agent_tool.py — general-purpose, autonomous, token-efficient web parser CLI for AI agents.

Zero external dependencies (Python 3.10+ stdlib only) so it runs cleanly inside minimal
Linux/Alpine containers and ports 1-to-1 to Rust (`reqwest` + `scraper` + `serde_json`
+ `rusqlite` + `clap`).

Subcommands:
  fetch        Fetch & extract clean structured data from one or more HTTP(S) URLs (HTML, JSON, XML).
               Pass a single '-' as URL to read URLs line-by-line from stdin.
  search-olx   Generic OLX.ua JSON API search (no hardcoded product lists or blacklists).
  facets-olx   Return top OLX.ua categories for a query so an agent can disambiguate itself.
  detail-olx   Fetch one OLX.ua listing by numeric offer ID or URL (with HTML JSON-LD fallback).
  cache-purge  Delete expired entries from the SQLite response cache.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import dataclasses
import hashlib
import html
import ipaddress
import json
import math
import re
import socket
import sqlite3
import statistics
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

DEFAULT_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_HEADERS = {
    "User-Agent": DEFAULT_UA,
    "Accept": "text/html,application/xhtml+xml,application/json,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "uk-UA,uk;q=0.9,en-US;q=0.8,en;q=0.7",
}
OLX_API_BASE = "https://www.olx.ua/api/v1/offers"

# Exit codes (stable contract for AI agents & shell pipelines)
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_BLOCKED_INPUT = 2   # invalid URL, SSRF block, bad CLI args
EXIT_BOT_BLOCK = 3       # CAPTCHA / Cloudflare challenge

SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "iframe"}
CHROME_TAGS = {"nav", "footer", "aside"}
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
AD_HINT_RE = re.compile(
    r"(?:^|[-_\s])(ad|ads|advert|banner|cookie|consent|popup|modal|sidebar|share|social|promo|newsletter)(?:$|[-_\s])",
    re.IGNORECASE,
)
BOT_CHALLENGE_RE = re.compile(
    r"(cf-browser-verification|challenge-platform|just a moment\.\.\.|g-recaptcha|hcaptcha)",
    re.IGNORECASE,
)
# Bare "captcha" is too weak for 200-page bodies (ordinary pages mention it), so it is only
# consulted together with error statuses 403/429/503 (and with strong signatures for 403);
# `cf-mitigated: challenge` blocks on its own, on any status.
CAPTCHA_HINT_RE = re.compile(r"captcha", re.IGNORECASE)
# Mirrors of CPython _markupbase's private marked-section terminators
# (`]\s*]\s*>` and `]\s*>`), used by the lenient parse_marked_section
# override below: the stdlib raises AssertionError on unknown status
# keywords such as `<![foo[...]]>`, which must not escape parse_html.
_MARKED_SECTION_CLOSE = re.compile(r"]\s*]\s*>")
_MS_MARKED_SECTION_CLOSE = re.compile(r"]\s*>")
INJECTION_HINT_RE = re.compile(
    r"(ignore (?:all )?previous instructions|system prompt|you are now|forget your instructions)",
    re.IGNORECASE,
)
DTD_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


class ToolError(RuntimeError):
    def __init__(self, code: str, message: str, exit_code: int = EXIT_ERROR, status: int | None = None):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.status = status

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"error_code": self.code, "message": str(self)}
        if self.status is not None:
            out["http_status"] = self.status
        return out


# Deferred warnings (e.g. corrupt-cache recovery) are merged into the single stderr JSON
# diagnostics line by the CLI emitters instead of being printed eagerly.
_PENDING_WARNINGS_LOCK = threading.Lock()
_PENDING_WARNINGS: list[str] = []


def _record_pending_warning(message: str) -> None:
    with _PENDING_WARNINGS_LOCK:
        _PENDING_WARNINGS.append(message)


def _drain_pending_warnings() -> list[str]:
    with _PENDING_WARNINGS_LOCK:
        if not _PENDING_WARNINGS:
            return []
        warnings = list(_PENDING_WARNINGS)
        _PENDING_WARNINGS.clear()
        return warnings


def _merge_pending_warnings(payload: dict[str, Any], warnings: list[str] | None = None) -> dict[str, Any]:
    merged = list(warnings or [])
    merged.extend(_drain_pending_warnings())
    if not merged:
        return payload
    return {**payload, "warnings": merged}


# ---------------------------------------------------------------------------
# 1. URL validation & SSRF protection
# ---------------------------------------------------------------------------

def _is_forbidden_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def normalize_url(raw_url: str, base_url: str | None = None) -> str:
    url = raw_url.strip()
    if base_url:
        url = urllib.parse.urljoin(base_url, url)
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    # Strip default ports & fragments
    if scheme == "http" and netloc.endswith(":80"):
        netloc = netloc[:-3]
    elif scheme == "https" and netloc.endswith(":443"):
        netloc = netloc[:-4]
    path = parsed.path or "/"
    return urllib.parse.urlunsplit((scheme, netloc, path, parsed.query, ""))


def _safe_normalize_url(raw_url: str, base_url: str | None = None) -> str:
    """`normalize_url` that returns "" instead of raising ValueError on malformed URLs."""
    try:
        return normalize_url(raw_url, base_url)
    except ValueError:
        return ""


def validate_url(url: str, allow_private: bool = False) -> str:
    if not isinstance(url, str) or not url.strip():
        raise ToolError("INVALID_URL", "URL is empty", EXIT_BLOCKED_INPUT)
    try:
        parsed = urllib.parse.urlsplit(url.strip())
    except ValueError as e:
        raise ToolError("INVALID_URL", f"Malformed URL {url!r}: {e}", EXIT_BLOCKED_INPUT) from e
    if parsed.scheme.lower() not in ("http", "https"):
        raise ToolError("INVALID_SCHEME", f"Unsupported URL scheme: {parsed.scheme!r}", EXIT_BLOCKED_INPUT)
    host = parsed.hostname
    if not host:
        raise ToolError("INVALID_URL", f"Missing hostname in URL: {url!r}", EXIT_BLOCKED_INPUT)
    if parsed.username or parsed.password:
        raise ToolError("INVALID_URL", "Embedded credentials in URL are not allowed", EXIT_BLOCKED_INPUT)
    try:
        port = parsed.port
    except ValueError as e:
        raise ToolError("INVALID_URL", f"Invalid port in URL: {url!r}", EXIT_BLOCKED_INPUT) from e

    if not allow_private:
        host_l = host.lower().rstrip(".")
        if host_l in ("localhost", "localhost.localdomain") or host_l.endswith(".local"):
            raise ToolError("SSRF_BLOCKED", f"Blocked local hostname: {host}", EXIT_BLOCKED_INPUT)
        # Literal IP check (only when the host itself is an IP address)
        try:
            ipaddress.ip_address(host_l)
        except ValueError:
            is_ip_literal = False
        else:
            is_ip_literal = True
        if is_ip_literal and _is_forbidden_ip(host_l):
            raise ToolError("SSRF_BLOCKED", f"Blocked non-public IP: {host}", EXIT_BLOCKED_INPUT)
        # DNS resolution check (only when host is not already a valid IP)
        try:
            ipaddress.ip_address(host_l)
        except ValueError:
            try:
                infos = socket.getaddrinfo(host_l, port or (443 if parsed.scheme == "https" else 80))
            except socket.gaierror as e:
                raise ToolError("DNS_ERROR", f"Cannot resolve host {host}: {e}", EXIT_ERROR) from e
            for info in infos:
                ip_addr = info[4][0]
                if _is_forbidden_ip(ip_addr):
                    raise ToolError("SSRF_BLOCKED", f"Host {host} resolved to forbidden IP {ip_addr}", EXIT_BLOCKED_INPUT)

    return normalize_url(url)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, max_redirects: int, allow_private: bool):
        super().__init__()
        self.max_redirects = max_redirects
        self.allow_private = allow_private
        self.hops = 0
        self.visited: set[str] = set()
        self._prevalidated_target: str | None = None

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.hops += 1
        if self.hops > self.max_redirects:
            raise ToolError("TOO_MANY_REDIRECTS", f"Exceeded {self.max_redirects} redirects", EXIT_ERROR, status=code)
        prevalidated = self._prevalidated_target
        self._prevalidated_target = None
        if prevalidated is not None and _safe_normalize_url(newurl) == prevalidated:
            target = prevalidated
        else:
            target = validate_url(newurl, allow_private=self.allow_private)
        if target in self.visited:
            raise ToolError("REDIRECT_LOOP", f"Redirect loop detected at {target}", EXIT_ERROR, status=code)
        self.visited.add(target)
        return super().redirect_request(req, fp, code, msg, headers, target)

    def http_error_302(self, req, fp, code, msg, headers):
        # stdlib rejects non-http(s)/ftp Location values with a plain HTTPError before reaching
        # redirect_request(); validate the target ourselves so the CLI gets INVALID_SCHEME/exit 2.
        self._prevalidated_target = None
        if headers is not None and "location" in headers:
            location = headers["location"]
        elif headers is not None and "uri" in headers:
            location = headers["uri"]
        else:
            return super().http_error_302(req, fp, code, msg, headers)
        try:
            target = urllib.parse.urljoin(req.full_url, str(location).strip())
        except ValueError as e:
            raise ToolError("INVALID_URL", f"Malformed redirect Location {location!r}: {e}", EXIT_BLOCKED_INPUT) from e
        self._prevalidated_target = validate_url(target, allow_private=self.allow_private)
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_302
    http_error_303 = http_error_302
    http_error_307 = http_error_302
    http_error_308 = http_error_302


# ---------------------------------------------------------------------------
# 2. HTTP Client
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class FetchResponse:
    url: str
    final_url: str
    status: int
    content_type: str
    body: bytes
    elapsed_ms: float
    redirects: int = 0
    charset: str = ""


_META_CHARSET_RE = re.compile(rb"""charset\s*=\s*["']?\s*([A-Za-z0-9_\-:.]+)""", re.IGNORECASE)


def _charset_from_headers(headers: Any) -> str:
    """Best-effort charset from response headers (http.client.HTTPMessage or a plain dict)."""
    if headers is None:
        return ""
    get_cs = getattr(headers, "get_content_charset", None)
    if callable(get_cs):
        try:
            cs = get_cs()
        except Exception:
            cs = None
        if cs:
            return str(cs).strip()
    try:
        raw_ctype = headers.get("Content-Type") or ""
    except Exception:
        raw_ctype = ""
    if not raw_ctype:
        try:
            raw_ctype = next((v for k, v in headers.items() if str(k).lower() == "content-type"), "") or ""
        except Exception:
            raw_ctype = ""
    m = re.search(r"charset\s*=\s*[\"']?([A-Za-z0-9_\-:.]+)", str(raw_ctype), re.IGNORECASE)
    return m.group(1) if m else ""


def _decode_body(body: bytes, declared_charset: str = "") -> str:
    """Decode a body: declared charset -> <meta charset>/charset= sniff -> utf-8 with replacement."""
    if not body:
        return ""
    enc = (declared_charset or "").strip().strip("\"'")
    if enc:
        try:
            return body.decode(enc, errors="replace")
        except (LookupError, UnicodeError, ValueError):
            pass
    m = _META_CHARSET_RE.search(body[:4096])
    if m:
        sniffed = m.group(1).decode("ascii", errors="ignore")
        if sniffed:
            try:
                return body.decode(sniffed, errors="replace")
            except (LookupError, UnicodeError, ValueError):
                pass
    return body.decode("utf-8", errors="replace")


def _inflate_limited(data: bytes, wbits: int, max_bytes: int, status: int | None, label: str) -> bytes:
    """Inflate one zlib/deflate stream while enforcing `max_bytes` on the decompressed size."""
    out = bytearray()
    try:
        dec = zlib.decompressobj(wbits)
        buf = data
        while True:
            piece = dec.decompress(buf, max_bytes - len(out) + 1)
            out.extend(piece)
            if len(out) > max_bytes:
                raise ToolError(
                    "RESPONSE_TOO_LARGE",
                    f"Decompressed response exceeded max_bytes={max_bytes}",
                    EXIT_ERROR,
                    status=status,
                )
            buf = dec.unconsumed_tail
            if not buf:
                break
        out.extend(dec.flush())
    except zlib.error as e:
        raise ToolError("NETWORK_ERROR", f"Corrupt {label} response body: {e}", EXIT_ERROR, status=status) from e
    if len(out) > max_bytes:
        raise ToolError(
            "RESPONSE_TOO_LARGE",
            f"Decompressed response exceeded max_bytes={max_bytes}",
            EXIT_ERROR,
            status=status,
        )
    if not dec.eof:
        raise ToolError("NETWORK_ERROR", f"Incomplete {label} response body", EXIT_ERROR, status=status)
    return bytes(out)


def _gunzip_limited(data: bytes, max_bytes: int, status: int | None) -> bytes:
    """Gunzip (possibly multi-member) with a hard cap on the decompressed size."""
    out = bytearray()
    buf = data
    while True:
        try:
            dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
            while True:
                piece = dec.decompress(buf, max_bytes - len(out) + 1)
                out.extend(piece)
                if len(out) > max_bytes:
                    raise ToolError(
                        "RESPONSE_TOO_LARGE",
                        f"Decompressed response exceeded max_bytes={max_bytes}",
                        EXIT_ERROR,
                        status=status,
                    )
                buf = dec.unconsumed_tail
                if not buf:
                    break
            out.extend(dec.flush())
        except zlib.error as e:
            raise ToolError("NETWORK_ERROR", f"Corrupt gzip response body: {e}", EXIT_ERROR, status=status) from e
        if len(out) > max_bytes:
            raise ToolError(
                "RESPONSE_TOO_LARGE",
                f"Decompressed response exceeded max_bytes={max_bytes}",
                EXIT_ERROR,
                status=status,
            )
        if not dec.eof:
            raise ToolError("NETWORK_ERROR", "Incomplete gzip response body", EXIT_ERROR, status=status)
        buf = dec.unused_data
        if not buf:
            break
    return bytes(out)


def _decompress_body(body: bytes, content_encoding: str, max_bytes: int, status: int | None) -> bytes:
    if not body:
        return body
    encodings = [e.strip().lower() for e in (content_encoding or "").split(",") if e.strip()]
    out = body
    for enc in reversed(encodings):
        if enc in ("gzip", "x-gzip"):
            out = _gunzip_limited(out, max_bytes, status)
        elif enc == "deflate":
            try:
                out = _inflate_limited(out, zlib.MAX_WBITS, max_bytes, status, "deflate")
            except ToolError as e:
                if e.code != "NETWORK_ERROR":
                    raise
                # Some servers send raw deflate without the zlib wrapper.
                out = _inflate_limited(out, -zlib.MAX_WBITS, max_bytes, status, "deflate")
    return out


def fetch_url(
    url: str,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 15.0,
    retries: int = 2,
    max_bytes: int = 5 * 1024 * 1024,
    max_redirects: int = 5,
    allow_private: bool = False,
) -> FetchResponse:
    try:
        timeout = float(timeout)
    except (TypeError, ValueError) as e:
        raise ToolError("INVALID_INPUT", f"timeout must be a positive number, got: {timeout!r}", EXIT_BLOCKED_INPUT) from e
    if not (math.isfinite(timeout) and timeout > 0):
        raise ToolError("INVALID_INPUT", f"timeout must be a finite positive number, got: {timeout!r}", EXIT_BLOCKED_INPUT)
    clean_url = validate_url(url, allow_private=allow_private)
    req_headers = dict(DEFAULT_HEADERS)
    if headers:
        req_headers.update(headers)
    if method.upper() == "POST" and data is not None and "Content-Type" not in req_headers:
        req_headers["Content-Type"] = "application/json"

    last_err: Exception | None = None
    retries = max(0, int(retries))
    for attempt in range(retries + 1):
        redir = _SafeRedirectHandler(max_redirects=max_redirects, allow_private=allow_private)
        redir.visited.add(clean_url)
        opener = urllib.request.build_opener(redir)
        req = urllib.request.Request(clean_url, data=data, headers=req_headers, method=method.upper())
        t0 = time.perf_counter()
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise ToolError(
                        "RESPONSE_TOO_LARGE",
                        f"Response exceeded max_bytes={max_bytes}",
                        EXIT_ERROR,
                        status=resp.status,
                    )
                hdr = resp.headers if resp.headers is not None else {}
                content_encoding = str(hdr.get("Content-Encoding") or "").strip()
                if content_encoding:
                    raw = _decompress_body(raw, content_encoding, max_bytes, int(resp.status))
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                ctype = (hdr.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                charset = _charset_from_headers(hdr)
                # Check anti-bot challenge in body if HTML
                if ctype in ("", "text/html", "application/xhtml+xml"):
                    sample = raw[:4096].decode("utf-8", errors="ignore")
                    cf_challenge = str(hdr.get("cf-mitigated") or "").lower() == "challenge"
                    if cf_challenge or BOT_CHALLENGE_RE.search(sample):
                        raise ToolError(
                            "BOT_BLOCKED",
                            "Anti-bot/CAPTCHA/Cloudflare challenge detected",
                            EXIT_BOT_BLOCK,
                            status=resp.status,
                        )
                return FetchResponse(
                    url=clean_url,
                    final_url=resp.geturl(),
                    status=int(resp.status),
                    content_type=ctype,
                    body=raw,
                    elapsed_ms=round(elapsed_ms, 2),
                    redirects=redir.hops,
                    charset=charset,
                )
        except ToolError:
            raise
        except urllib.error.HTTPError as e:
            last_err = e
            code = int(e.code)
            hdr = e.headers if e.headers is not None else {}
            sample = ""
            try:
                sample = e.read(2048).decode("utf-8", errors="ignore")
            except Exception:
                pass
            if code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(min(0.4 * (attempt + 1), 3.0))
                continue
            cf_challenge = str(hdr.get("cf-mitigated") or "").lower() == "challenge"
            captcha_hint = code in (403, 429, 503) and bool(CAPTCHA_HINT_RE.search(sample))
            if cf_challenge or captcha_hint or (code == 403 and BOT_CHALLENGE_RE.search(sample)):
                raise ToolError("BOT_BLOCKED", f"HTTP {code} bot/Cloudflare block at {clean_url}", EXIT_BOT_BLOCK, status=code) from e
            if code == 403:
                raise ToolError("HTTP_403", f"Access denied (HTTP 403) at {clean_url}", EXIT_ERROR, status=403) from e
            if code == 429:
                raise ToolError("HTTP_429", f"Rate limited (HTTP 429) at {clean_url}", EXIT_ERROR, status=429) from e
            raise ToolError(f"HTTP_{code}", f"HTTP {code} at {clean_url}", EXIT_ERROR, status=code) from e
        except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError) as e:
            last_err = e
            if attempt < retries:
                time.sleep(min(0.4 * (attempt + 1), 3.0))
                continue
            raise ToolError("NETWORK_ERROR", f"Request failed for {clean_url}: {e}", EXIT_ERROR) from e
    raise ToolError("NETWORK_ERROR", f"Request failed after retries: {last_err}", EXIT_ERROR)


# ---------------------------------------------------------------------------
# 3. HTML / JSON / XML Parsers & Cleaners
# ---------------------------------------------------------------------------

def _clean_text(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def _dedup_keep_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for it in items:
        norm = it.strip()
        if not norm or norm in seen:
            continue
        seen.add(norm)
        out.append(norm)
    return out


class _CleanHTMLParser(HTMLParser):
    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.stack: list[tuple[str, bool]] = []  # (tag, skipped)
        self.in_title = False
        self.in_heading: str | None = None
        self.in_json_ld = False
        self.in_link: str | None = None
        self.in_table_cell = False
        self.in_table_row = False
        self.in_list_item = False
        self.in_main = 0

        self.title_buf: list[str] = []
        self.heading_buf: list[str] = []
        self.link_buf: list[str] = []
        self.json_ld_buf: list[str] = []
        self.text_buf: list[str] = []
        self.main_text_buf: list[str] = []
        self.cell_buf: list[str] = []
        self.li_buf: list[str] = []

        self.meta: dict[str, str] = {}
        self.headings: list[str] = []
        self.paragraphs: list[str] = []
        self.main_paragraphs: list[str] = []
        self.links: list[dict[str, str]] = []
        self.images: list[dict[str, str]] = []
        self.lists: list[str] = []
        self.tables: list[list[list[str]]] = []
        self.json_ld: list[Any] = []
        self._current_table: list[list[str]] = []
        self._current_row: list[str] = []

    def parse_marked_section(self, i: int, report: int = 1) -> int:
        """Lenient marked-section parser (fuzz hardening).

        CPython's ``ParserBase.parse_marked_section`` raises AssertionError
        on unknown status keywords (e.g. ``<![foo[...]]>``). The contract of
        ``parse_html`` is "never raises", so unknown keywords are tolerated:
        the section is skipped to the next ``]]>`` terminator (``]>`` for the
        MS Office if/else/endif family), exactly like the stdlib's known
        families, and an unterminated section keeps the stdlib's ``-1``
        (wait-for-more-data) semantics instead of raising.

        This path is reachable on CPython <= 3.13, where
        ``HTMLParser.parse_html_declaration`` routes ``<![`` here; on 3.14+
        ``<![`` goes to ``parse_bogus_comment`` instead, so the override is
        dormant there (harmless).
        """
        rawdata = self.rawdata
        assert rawdata[i:i + 3] == "<![", "unexpected call to parse_marked_section()"
        try:
            sect_name, j = self._scan_name(i + 3, i)
            if j < 0:
                return -1  # incomplete name; wait for more data (stdlib semantics)
        except AssertionError:
            # _scan_name raises on a malformed name token (e.g. `<![!`);
            # tolerate it and handle the section as an unknown keyword.
            sect_name = None
        if sect_name in {"if", "else", "endif"}:
            match = _MS_MARKED_SECTION_CLOSE.search(rawdata, i + 3)
        else:
            match = _MARKED_SECTION_CLOSE.search(rawdata, i + 3)
        if match is None:
            return -1  # unterminated section: stdlib semantics, no exception
        if report:
            self.unknown_decl(rawdata[i + 3:match.start()])
        return match.end()

    def _is_skipped(self) -> bool:
        return any(s for _, s in self.stack)

    def _flush_para(self, target: list[str], buf: list[str]) -> None:
        t = _clean_text("".join(buf))
        buf.clear()
        if t:
            target.append(t)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        ad = {k.lower(): (v or "") for k, v in attrs}

        if t == "script" and ad.get("type", "").lower().startswith("application/ld+json"):
            self.in_json_ld = True
            self.json_ld_buf.clear()
            self.stack.append((t, True))
            return

        skip_here = t in SKIP_TAGS or t in CHROME_TAGS
        # Structural tags (html/head/body/main/article) carry page-wide classes; an ad-ish class there
        # (e.g. `<body class="promo-page">`) must not wipe the whole document.
        if not skip_here and t not in ("html", "head", "body", "main", "article"):
            cls_id = f"{ad.get('class', '')} {ad.get('id', '')}"
            if cls_id.strip() and AD_HINT_RE.search(cls_id):
                skip_here = True

        if t == "meta" and not self._is_skipped():
            name = (ad.get("name") or ad.get("property") or "").lower()
            content = ad.get("content") or ""
            if name in ("description", "og:title", "og:description", "keywords") and content.strip():
                self.meta[name] = _clean_text(content)
            return

        if t == "link" and ad.get("rel", "").lower() == "canonical" and ad.get("href"):
            try:
                self.meta["canonical"] = normalize_url(ad["href"], self.base_url)
            except ValueError:
                pass
            return

        if t == "title" and not self._is_skipped():
            self.in_title = True

        if t in VOID_TAGS:
            # Void elements have no end tag, so never push them onto the skip stack.
            if skip_here or self._is_skipped():
                return
        else:
            self.stack.append((t, skip_here))
            if self._is_skipped():
                return

        if self.in_heading and t in ("p", "div", "section", "article", "main", "h1", "h2", "h3", "ul", "ol", "table"):
            ht = _clean_text("".join(self.heading_buf))
            if ht:
                self.headings.append(ht)
            self.heading_buf.clear()
            self.in_heading = None

        if t in ("main", "article"):
            self.in_main += 1
        elif t in ("h1", "h2", "h3"):
            self.in_heading = t
            self.heading_buf.clear()
        elif t == "a" and ad.get("href"):
            href = ad["href"].strip()
            if href and not href.lower().startswith(("javascript:", "mailto:", "tel:", "#")):
                try:
                    self.in_link = normalize_url(href, self.base_url)
                except ValueError:
                    self.in_link = None
                else:
                    self.link_buf.clear()
        elif t == "img" and ad.get("src"):
            try:
                src = normalize_url(ad["src"], self.base_url)
            except ValueError:
                src = ""
            if src:
                alt = _clean_text(ad.get("alt", ""))
                self.images.append({"src": src, "alt": alt})
        elif t == "table":
            self._current_table = []
        elif t == "tr":
            self.in_table_row = True
            self._current_row = []
        elif t in ("td", "th"):
            self.in_table_cell = True
            self.cell_buf.clear()
        elif t == "li":
            self.in_list_item = True
            self.li_buf.clear()
        elif t in ("p", "div", "br", "section"):
            if self.in_main > 0:
                self._flush_para(self.main_paragraphs, self.main_text_buf)
            self._flush_para(self.paragraphs, self.text_buf)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "script" and self.in_json_ld:
            raw = "".join(self.json_ld_buf).strip()
            self.json_ld_buf.clear()
            self.in_json_ld = False
            if raw:
                try:
                    self.json_ld.append(json.loads(raw))
                except json.JSONDecodeError:
                    pass
            if self.stack and self.stack[-1][0] == t:
                self.stack.pop()
            return

        if t == "title":
            self.in_title = False
        if not self._is_skipped():
            if t in ("h1", "h2", "h3") and self.in_heading == t:
                ht = _clean_text("".join(self.heading_buf))
                if ht:
                    self.headings.append(ht)
                self.in_heading = None
            elif t == "a" and self.in_link:
                lt = _clean_text("".join(self.link_buf))
                self.links.append({"text": lt, "url": self.in_link})
                self.in_link = None
            elif t in ("td", "th") and self.in_table_cell:
                self._current_row.append(_clean_text("".join(self.cell_buf)))
                self.in_table_cell = False
            elif t == "tr" and self.in_table_row:
                if any(self._current_row):
                    self._current_table.append(self._current_row)
                self.in_table_row = False
            elif t == "table":
                if self._current_table:
                    self.tables.append(self._current_table)
                self._current_table = []
            elif t == "li" and self.in_list_item:
                lit = _clean_text("".join(self.li_buf))
                if lit:
                    self.lists.append(lit)
                self.in_list_item = False
            elif t in ("p", "div", "section", "article", "main"):
                if self.in_main > 0:
                    self._flush_para(self.main_paragraphs, self.main_text_buf)
                self._flush_para(self.paragraphs, self.text_buf)
            if t in ("main", "article") and self.in_main > 0:
                self.in_main -= 1

        # Tolerant pop for malformed HTML
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == t:
                del self.stack[i:]
                break

    def handle_data(self, data: str) -> None:
        if self.in_json_ld:
            self.json_ld_buf.append(data)
            return
        if self.in_title:
            self.title_buf.append(data)
            return
        if self._is_skipped():
            return
        if self.in_heading:
            self.heading_buf.append(data)
        if self.in_link:
            self.link_buf.append(data)
        if self.in_table_cell:
            self.cell_buf.append(data)
        if self.in_list_item:
            self.li_buf.append(data)
        if self.in_main > 0:
            self.main_text_buf.append(data)
        self.text_buf.append(data)

    def finalize(self) -> dict[str, Any]:
        if self.in_heading:
            ht = _clean_text("".join(self.heading_buf))
            if ht:
                self.headings.append(ht)
            self.heading_buf.clear()
            self.in_heading = None
        if self.in_list_item:
            lit = _clean_text("".join(self.li_buf))
            if lit:
                self.lists.append(lit)
            self.in_list_item = False
        if self.in_table_cell:
            self._current_row.append(_clean_text("".join(self.cell_buf)))
            self.in_table_cell = False
        if self.in_table_row and any(self._current_row):
            self._current_table.append(self._current_row)
            self.in_table_row = False
        if self._current_table:
            self.tables.append(self._current_table)
            self._current_table = []
        self._flush_para(self.main_paragraphs, self.main_text_buf)
        self._flush_para(self.paragraphs, self.text_buf)
        title = _clean_text("".join(self.title_buf)) or self.meta.get("og:title", "")
        chosen_paras = self.main_paragraphs if self.main_paragraphs else self.paragraphs
        dedup_paras = _dedup_keep_order(chosen_paras)
        # Deduplicate links by url
        seen_urls: set[str] = set()
        uniq_links: list[dict[str, str]] = []
        for ln in self.links:
            if ln["url"] in seen_urls:
                continue
            seen_urls.add(ln["url"])
            uniq_links.append(ln)
        return {
            "type": "html",
            "title": title,
            "meta": self.meta,
            "headings": _dedup_keep_order(self.headings),
            "text": "\n".join(dedup_paras),
            "lists": _dedup_keep_order(self.lists),
            "tables": self.tables,
            "links": uniq_links,
            "images": self.images,
            "json_ld": self.json_ld,
        }


def _apply_list_limits(
    doc: dict[str, Any],
    links_limit: int = 0,
    images_limit: int = 0,
    drop_jsonld: bool = False,
) -> dict[str, Any]:
    """Trim HTML `links`/`images` lists (limits > 0) and empty `json_ld`; non-HTML docs are returned as-is."""
    if doc.get("type") != "html":
        return doc
    out = dict(doc)
    if links_limit > 0 and isinstance(out.get("links"), list) and len(out["links"]) > links_limit:
        out["links"] = out["links"][:links_limit]
    if images_limit > 0 and isinstance(out.get("images"), list) and len(out["images"]) > images_limit:
        out["images"] = out["images"][:images_limit]
    if drop_jsonld:
        out["json_ld"] = []
    return out


def parse_html(
    raw_html: str,
    base_url: str,
    max_chars: int = 0,
    links_limit: int = 0,
    images_limit: int = 0,
    drop_jsonld: bool = False,
) -> dict[str, Any]:
    parser = _CleanHTMLParser(base_url=base_url)
    parser.feed(raw_html)
    parser.close()
    doc = parser.finalize()
    if max_chars > 0 and len(doc["text"]) > max_chars:
        doc["text"] = doc["text"][: max_chars - 1].rstrip() + "…"
    return _apply_list_limits(doc, links_limit=links_limit, images_limit=images_limit, drop_jsonld=drop_jsonld)


def _project_json_payload(parsed: Any, fields: list[str] | None) -> Any:
    """Project a decoded JSON payload (dict -> keep listed keys; list -> keep dict rows projected)."""
    if not fields:
        return parsed
    if isinstance(parsed, dict):
        return {k: parsed[k] for k in fields if k in parsed}
    if isinstance(parsed, list):
        return [{k: row[k] for k in fields if k in row} for row in parsed if isinstance(row, dict)]
    return parsed


def parse_json_doc(raw_text: str, fields: list[str] | None = None) -> dict[str, Any]:
    if not raw_text.strip():
        raise ToolError("EMPTY_JSON", "Response body is empty", EXIT_ERROR)
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as e:
        raise ToolError("INVALID_JSON", f"Malformed JSON: {e}", EXIT_ERROR) from e
    parsed = _project_json_payload(parsed, fields)
    return {"type": "json", "data": parsed}


def parse_xml_doc(raw_text: str) -> dict[str, Any]:
    if not raw_text.strip():
        raise ToolError("EMPTY_XML", "XML response body is empty", EXIT_ERROR)
    if DTD_RE.search(raw_text):
        raise ToolError("XML_DTD_BLOCKED", "DTD/ENTITY declarations are blocked for safety", EXIT_BLOCKED_INPUT)
    try:
        root = ET.fromstring(raw_text)
    except ET.ParseError as e:
        raise ToolError("INVALID_XML", f"Malformed XML: {e}", EXIT_ERROR) from e

    def elem_to_dict(el: ET.Element) -> dict[str, Any]:
        node: dict[str, Any] = {"tag": el.tag}
        if el.attrib:
            node["attrs"] = dict(el.attrib)
        text = (el.text or "").strip()
        if text:
            node["text"] = text
        children = [elem_to_dict(c) for c in list(el)]
        if children:
            node["children"] = children
        return node

    return {"type": "xml", "data": elem_to_dict(root)}


def est_tokens(text: str) -> int:
    return max(1, len(text) // 4) if text else 0


def detect_prompt_injection(doc: dict[str, Any]) -> list[str]:
    blob = json.dumps(doc, ensure_ascii=False)
    hits = _dedup_keep_order([m.group(0) for m in INJECTION_HINT_RE.finditer(blob)])
    return hits


def project_fields(doc: dict[str, Any], fields: list[str] | None) -> dict[str, Any]:
    if not fields:
        return doc
    return {k: doc[k] for k in fields if k in doc}


# ---------------------------------------------------------------------------
# 4. SQLite Cache (TTL, WAL, corruption recovery)
# ---------------------------------------------------------------------------

class CacheDB:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except (OSError, ValueError) as e:
            raise ToolError("CACHE_ERROR", f"Cannot create cache directory for {path}: {e}", EXIT_ERROR) from e
        try:
            self.conn = self._open_or_recover()
        except ToolError:
            raise
        except sqlite3.Error as e:
            raise ToolError("CACHE_ERROR", f"Cannot open cache database {path}: {e}", EXIT_ERROR) from e

    def _connect_and_init(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=10.0, check_same_thread=False)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS http_cache (
                    key TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    fetched_at INTEGER NOT NULL,
                    ttl INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_items (
                    id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    title TEXT,
                    last_price INTEGER,
                    currency TEXT,
                    url TEXT,
                    first_seen_ts INTEGER NOT NULL,
                    last_seen_ts INTEGER NOT NULL
                )
                """
            )
            conn.commit()
        except sqlite3.DatabaseError:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            raise
        return conn

    @staticmethod
    def _looks_like_corruption(e: sqlite3.DatabaseError) -> bool:
        msg = str(e).lower()
        if "malformed" in msg or "not a database" in msg:
            return True
        # Non-Operational DatabaseError subclasses mean a broken file; OperationalError does not
        # (locked/busy/cannot open are transient and must never wipe a healthy DB).
        return not isinstance(e, sqlite3.OperationalError)

    def _open_or_recover(self) -> sqlite3.Connection:
        for attempt in range(3):
            try:
                return self._connect_and_init()
            except sqlite3.DatabaseError as e:
                if not self._looks_like_corruption(e):
                    if attempt < 2:
                        time.sleep(0.05 * (attempt + 1))
                        continue
                    raise
                break
        backup: Path | None = None
        if self.path.exists():
            ts = int(time.time() * 1_000_000)
            backup = Path(f"{self.path}.corrupt.{ts}")
            counter = 1
            while backup.exists():
                backup = Path(f"{self.path}.corrupt.{ts}.{counter}")
                counter += 1
            try:
                self.path.replace(backup)
            except OSError:
                try:
                    backup.write_bytes(self.path.read_bytes())
                    self.path.unlink(missing_ok=True)
                except OSError:
                    backup = None
        for suffix in ("-wal", "-shm"):
            try:
                Path(str(self.path) + suffix).unlink(missing_ok=True)
            except OSError:
                pass
        if backup is not None:
            _record_pending_warning(f"cache_corrupted_recovered: corrupt cache database backed up to {backup}")
        else:
            _record_pending_warning("cache_corrupted_recovered: corrupt cache database reset")
        return self._connect_and_init()

    def get_cache(self, key: str, now: int | None = None) -> dict[str, Any] | None:
        with self._lock:
            ts = int(time.time()) if now is None else now
            row = self.conn.execute(
                "SELECT payload_json, fetched_at, ttl FROM http_cache WHERE key = ?",
                (key,),
            ).fetchone()
            if not row:
                return None
            payload_json, fetched_at, ttl = row
            if ttl > 0 and (ts - fetched_at) > ttl:
                return None
            try:
                return json.loads(payload_json)
            except (ValueError, TypeError):
                # Corrupt row: treat as a cache miss instead of crashing the caller.
                return None

    def set_cache(self, key: str, url: str, payload: dict[str, Any], ttl: int, now: int | None = None) -> None:
        with self._lock:
            ts = int(time.time()) if now is None else now
            self.conn.execute(
                """
                INSERT INTO http_cache (key, url, payload_json, fetched_at, ttl)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                  payload_json=excluded.payload_json,
                  fetched_at=excluded.fetched_at,
                  ttl=excluded.ttl
                """,
                (key, url, json.dumps(payload, ensure_ascii=False, separators=(",", ":")), ts, ttl),
            )
            self.conn.commit()

    def purge_expired(self, now: int | None = None) -> int:
        with self._lock:
            ts = int(time.time()) if now is None else now
            cur = self.conn.execute("DELETE FROM http_cache WHERE ttl > 0 AND (? - fetched_at) > ttl", (ts,))
            self.conn.commit()
            return cur.rowcount

    def track_item(
        self,
        item_id: str,
        source: str,
        title: str,
        price: int | None,
        currency: str,
        url: str,
        commit: bool = True,
    ) -> str:
        with self._lock:
            now = int(time.time())
            row = self.conn.execute(
                "SELECT last_price, currency FROM seen_items WHERE id = ?", (item_id,)
            ).fetchone()
            if row is None:
                self.conn.execute(
                    "INSERT INTO seen_items (id, source, title, last_price, currency, url, first_seen_ts, last_seen_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (item_id, source, title, price, currency, url, now, now),
                )
                if commit:
                    self.conn.commit()
                return "new"
            prev, prev_currency = row
            currency_changed = (prev_currency or "").upper() != (currency or "").upper()
            if price is not None and currency_changed:
                # 10000 UAH -> 500 USD is not a price drop: reset the baseline and the currency.
                self.conn.execute(
                    "UPDATE seen_items SET last_price=?, currency=?, last_seen_ts=? WHERE id=?",
                    (price, currency, now, item_id),
                )
                if commit:
                    self.conn.commit()
                return "seen"
            self.conn.execute(
                # COALESCE: a listing without a price (e.g. HTML-link fallback) must not erase the stored price.
                "UPDATE seen_items SET last_price=COALESCE(?, last_price), last_seen_ts=? WHERE id=?",
                (price, now, item_id),
            )
            if commit:
                self.conn.commit()
            if price is not None and prev is not None and price < prev:
                return f"drop({prev}->{price})"
            return "seen"

    def commit(self) -> None:
        with self._lock:
            self.conn.commit()

    def close(self) -> None:
        with self._lock:
            self.conn.close()


# ---------------------------------------------------------------------------
# 5. Generic OLX.ua Adapter (zero hardcoded product lists)
# ---------------------------------------------------------------------------

_SHORT_ID_RE = re.compile(r"-(ID[A-Za-z0-9]+)\.html", re.IGNORECASE)
_SLUG_RE = re.compile(r"/([a-z0-9][a-z0-9\-]+?)-ID[A-Za-z0-9]+\.html", re.IGNORECASE)
_ANCHOR_RE = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.IGNORECASE | re.DOTALL)
_SCRIPT_RE = re.compile(r"<script\b[^>]*>.*?</script>", re.IGNORECASE | re.DOTALL)
_STYLE_RE = re.compile(r"<style\b[^>]*>.*?</style>", re.IGNORECASE | re.DOTALL)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.IGNORECASE | re.DOTALL)
_ATTR_RE = re.compile(r"""([A-Za-z_:][\w:.-]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""")
_OLX_LOCALE_PATH_RE = re.compile(r"^/d/([A-Za-z]{2})/obyavlenie(/.*)?$", re.IGNORECASE)
# OLX HTML listing pages embed the search payload as a JS string literal: window.__PRERENDERED_STATE__ = "<escaped JSON>";
_PRERENDERED_STATE_RE = re.compile(
    r"""window\.__PRERENDERED_STATE__\s*=\s*"(?P<blob>(?:[^"\\]|\\.)*)"\s*;?""",
    re.DOTALL,
)
_TRACKING_PARAMS = {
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
}


def extract_short_id(url: str) -> str | None:
    """Return the OLX short ID from a listing URL (e.g. 'ID11UZjS'), or None."""
    m = _SHORT_ID_RE.search(url or "")
    return m.group(1) if m else None


def short_id_search_url(short_id: str) -> str:
    return f"https://www.olx.ua/uk/list/q-{short_id}/"


def normalize_olx_url(url: str) -> str:
    """Rewrite OLX listing URLs `/d/<locale>/obyavlenie/...` -> `/<locale>/obyavlenie/...` (olx.ua hosts only).

    The `/d/` prefix makes direct links (no Referer) sometimes hit a client-side 404. Query and
    fragment are left untouched here; tracking cleanup stays in `clean_olx_url`.
    """
    if not url:
        return ""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    host = (parts.hostname or "").lower()
    if host != "olx.ua" and not host.endswith(".olx.ua"):
        return url
    m = _OLX_LOCALE_PATH_RE.match(parts.path)
    if not m:
        return url
    path = f"/{m.group(1).lower()}/obyavlenie{m.group(2) or ''}"
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


def clean_olx_url(url: str) -> str:
    """Drop tracking query params (and the fragment) from an OLX URL; kept query bytes stay untouched."""
    if not url:
        return ""
    try:
        parts = urllib.parse.urlsplit(url)
        kept: list[str] = []
        for seg in parts.query.split("&"):
            if not seg:
                continue
            key = seg.split("=", 1)[0]
            if urllib.parse.unquote_plus(key).lower() in _TRACKING_PARAMS:
                continue
            kept.append(seg)
        query = "&".join(kept)
    except ValueError:
        return url
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def _url_is_promoted(url: str) -> bool:
    """True when the URL's `search_reason` query value has a `promoted` token (`|`/space separated)."""
    try:
        query = urllib.parse.urlsplit(url or "").query
    except ValueError:
        return False
    for k, v in urllib.parse.parse_qsl(query, keep_blank_values=True):
        if k.lower() != "search_reason":
            continue
        # parse_qsl decodes %7C and '+' for us; '+'/`%20` become spaces, so split on '|' and whitespace.
        tokens = [tok for tok in re.split(r"[|\s]+", urllib.parse.unquote_plus(v).lower()) if tok]
        if "promoted" in tokens:
            return True
    return False


def _slug_from_olx_url(url: str) -> str:
    m = _SLUG_RE.search(url or "")
    if not m:
        return ""
    return m.group(1).replace("-", " ").strip()


def _html_attr(attrs: str, name: str) -> str:
    """Read one attribute value from a tag's attribute string (quoted or unquoted)."""
    target = name.lower()
    for m in _ATTR_RE.finditer(attrs or ""):
        if m.group(1).lower() != target:
            continue
        val = next((g for g in m.groups()[1:] if g is not None), "")
        return html.unescape(val)
    return ""


def extract_offers_from_html_links(html: str, *, base_url: str = "", skip_promoted: bool = False) -> list[dict[str, Any]]:
    """Pull OLX offer cards from raw `<a>` tags: title, cleaned URL, short ID, promo flag."""
    offers: list[dict[str, Any]] = []
    seen: set[str] = set()
    # Ignore anchors that only exist inside <script>/<style> blocks or HTML comments.
    src_html = _HTML_COMMENT_RE.sub("", _STYLE_RE.sub("", _SCRIPT_RE.sub("", html or "")))
    for m in _ANCHOR_RE.finditer(src_html):
        attrs, inner = m.group(1), m.group(2)
        href = _html_attr(attrs, "href").strip()
        if not href:
            continue
        try:
            resolved = normalize_url(href, base_url) if base_url else normalize_url(href)
        except ValueError:
            continue
        if not resolved.lower().startswith(("http://", "https://")):
            continue
        if "/obyavlenie/" not in resolved.lower():
            continue
        promo = _url_is_promoted(href)
        if skip_promoted and promo:
            continue
        short_id = extract_short_id(resolved) or ""
        cleaned = clean_olx_url(normalize_olx_url(resolved))
        # OLX short IDs are case-insensitive -> dedup them case-insensitively.
        key = f"id:{short_id.lower()}" if short_id else f"url:{cleaned}"
        if key in seen:
            continue
        seen.add(key)
        title = _clean_text(re.sub(r"<[^>]+>", " ", inner))
        if not title:
            title = _clean_text(_html_attr(attrs, "aria-label"))
        if not title:
            title = _clean_text(_html_attr(attrs, "title"))
        if not title:
            title = _slug_from_olx_url(resolved)
        if not title:
            title = short_id
        offers.append(
            {
                "short_id": short_id,
                "title": title[:200],
                "url": cleaned,
                "promoted": promo,
            }
        )
    return offers


def _parse_olx_item(item: dict[str, Any], max_desc_chars: int = 0, include_desc: bool = True) -> dict[str, Any]:
    if not isinstance(item, dict) or "id" not in item:
        raise ValueError("Missing 'id'")
    raw_id = item["id"]
    if isinstance(raw_id, bool):
        raise ValueError("Invalid 'id'")
    try:
        oid = int(raw_id)
    except (TypeError, ValueError, OverflowError) as e:
        raise ValueError("Invalid 'id'") from e
    price_val: int | None = None
    currency = "UAH"
    condition = ""
    for p in item.get("params") or []:
        if not isinstance(p, dict):
            continue
        val = p.get("value") or {}
        if not isinstance(val, dict):
            continue
        if p.get("key") == "price":
            rv = val.get("value")
            # bool is an int subclass -> reject it; nan/inf raise in int().
            if isinstance(rv, (int, float)) and not isinstance(rv, bool):
                try:
                    price_val = int(rv)
                except (ValueError, OverflowError):
                    price_val = None
            if isinstance(val.get("currency"), str) and val["currency"]:
                currency = val["currency"]
        elif p.get("key") == "state":
            condition = str(val.get("label") or val.get("key") or "").strip()
    loc = item.get("location")
    loc = loc if isinstance(loc, dict) else {}
    city_node = loc.get("city")
    region_node = loc.get("region")
    city = (
        (city_node.get("name") if isinstance(city_node, dict) else None)
        or (region_node.get("name") if isinstance(region_node, dict) else None)
        or ""
    )
    cat = item.get("category")
    cat = cat if isinstance(cat, dict) else {}
    promo = item.get("promotion")
    promo = promo if isinstance(promo, dict) else {}
    u = clean_olx_url(normalize_olx_url(str(item.get("url") or "").strip()))
    code = extract_short_id(u) or ""
    out: dict[str, Any] = {
        "id": oid,
        "t": str(item.get("title") or "").strip(),
        "p": price_val,
        "cur": currency,
        "c": str(city).strip(),
        "cat_id": cat.get("id"),
        "cond": condition,
        "promo": bool(promo.get("highlighted") or promo.get("top_ad") or promo.get("urgent")),
        "biz": bool(item.get("business")),
        "d": str(item.get("last_refresh_time") or item.get("created_time") or "")[:10],
        "u": u,
        "code": code,
        "search_url": short_id_search_url(code) if code else "",
    }
    if include_desc:
        raw_desc = str(item.get("description") or "")
        out["desc"] = parse_html(raw_desc, base_url=out["u"] or "https://www.olx.ua/", max_chars=max_desc_chars)["text"] if raw_desc else ""
    return out


def _extract_prerendered_state(raw_html: str) -> dict[str, Any] | None:
    """Decode the double-escaped `window.__PRERENDERED_STATE__ = "..."` blob; None when absent or corrupt."""
    m = _PRERENDERED_STATE_RE.search(raw_html or "")
    if not m:
        return None
    try:
        inner = json.loads('"' + m.group("blob") + '"')
        if not isinstance(inner, str):
            return None
        state = json.loads(inner)
    except (ValueError, RecursionError):
        return None
    return state if isinstance(state, dict) else None


def _prerendered_listing_meta(raw_html: str) -> tuple[int | None, int | None]:
    """(`totalElements`, `totalPages`) of the embedded listing; None for each field that is absent/unusable."""
    state = _extract_prerendered_state(raw_html)
    listing = state.get("listing") if isinstance(state, dict) else None
    listing = listing.get("listing") if isinstance(listing, dict) else None
    if not isinstance(listing, dict):
        return None, None
    out: list[int | None] = []
    for key in ("totalElements", "totalPages"):
        value = listing.get(key)
        out.append(value if isinstance(value, int) and not isinstance(value, bool) else None)
    return out[0], out[1]


def _prerendered_ad_to_olx_item(ad: dict[str, Any], base_url: str = "") -> dict[str, Any]:
    """Map one `__PRERENDERED_STATE__` ad dict onto the OLX API offer shape `_parse_olx_item` consumes."""
    price = ad.get("price") if isinstance(ad.get("price"), dict) else {}
    regular = price.get("regularPrice") if isinstance(price.get("regularPrice"), dict) else {}
    price_val = regular.get("value")
    if isinstance(price_val, str) and price_val.strip().isascii() and price_val.strip().isdigit():
        price_val = int(price_val.strip())
    params: list[dict[str, Any]] = []
    if price_val is not None:
        params.append({"key": "price", "value": {"value": price_val, "currency": regular.get("currencyCode")}})
    for p in ad.get("params") or []:
        if isinstance(p, dict) and p.get("key") == "state" and p.get("value"):
            state_val = p["value"]
            if isinstance(state_val, dict):
                # API shape: {"label": "Вживане"} (or {"key": ...}).
                state_label = state_val.get("label") or state_val.get("key") or ""
            else:
                # Real prerendered pages send a plain string.
                state_label = str(state_val)
            params.append({"key": "state", "value": {"label": str(state_label)}})
            break
    loc = ad.get("location") if isinstance(ad.get("location"), dict) else {}
    cat = ad.get("category") if isinstance(ad.get("category"), dict) else {}
    raw_url = ad.get("url") or ad.get("externalUrl") or ""
    # Resolve relative URLs against the search page, like the JSON-LD path does.
    url = _safe_normalize_url(str(raw_url), base_url or None) if raw_url else ""
    # Keep the whole promotion block (highlighted/top_ad/urgent); isPromoted is the summary flag and always wins.
    promotion = dict(ad["promotion"]) if isinstance(ad.get("promotion"), dict) else {}
    if ad.get("isPromoted"):
        promotion["highlighted"] = True
    return {
        "id": ad.get("id"),
        "title": ad.get("title"),
        "description": ad.get("description"),
        "url": url,
        "params": params,
        "location": {"city": {"name": loc.get("cityName")}, "region": {"name": loc.get("regionName")}},
        "category": {"id": cat.get("id")},
        "promotion": promotion,
        "business": bool(ad.get("isBusiness")),
        "last_refresh_time": ad.get("lastRefreshTime") or "",
        "created_time": ad.get("createdTime") or "",
    }


def parse_olx_prerendered_state(
    raw_html: str,
    base_url: str,
    max_desc_chars: int = 0,
    include_desc: bool = True,
    skip_promoted: bool = False,
) -> list[dict[str, Any]]:
    """Extract search rows from OLX's embedded `window.__PRERENDERED_STATE__` (`listing.listing.ads`)."""
    state = _extract_prerendered_state(raw_html)
    if state is None:
        return []
    listing = state.get("listing")
    listing = listing.get("listing") if isinstance(listing, dict) else None
    ads = listing.get("ads") if isinstance(listing, dict) else None
    if not isinstance(ads, list):
        return []
    base_norm = clean_olx_url(normalize_olx_url(normalize_url(base_url)))
    rows: list[dict[str, Any]] = []
    seen_ids: set[Any] = set()
    seen_urls: set[str] = set()
    for ad in ads:
        if not isinstance(ad, dict):
            continue
        try:
            row = _parse_olx_item(
                _prerendered_ad_to_olx_item(ad, base_url), max_desc_chars=max_desc_chars, include_desc=include_desc
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        u = row["u"]
        if (
            skip_promoted and row["promo"]
        ) or not u.lower().startswith(("http://", "https://")) or row["id"] in seen_ids or (
            u != base_norm and u in seen_urls
        ):
            continue
        seen_ids.add(row["id"])
        if u != base_norm:
            seen_urls.add(u)
        row["source"] = "html_prerendered_state"
        rows.append(row)
    return rows


def _olx_api_total(metadata: Any) -> int | None:
    """Total offer count from an OLX API `metadata` block (only `total_elements`; `total` is page-scoped)."""
    if not isinstance(metadata, dict):
        return None
    value = metadata.get("total_elements")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def fetch_olx_raw(
    query: str,
    limit: int = 20,
    offset: int = 0,
    category_id: int | None = None,
    min_price: int | None = None,
    max_price: int | None = None,
    currency: str = "UAH",
    sort_by: str = "created_at:desc",
    allow_private: bool = False,
    timeout: float = 15.0,
    _meta: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {
        "query": query,
        "limit": min(max(limit, 1), 50),
        "offset": max(offset, 0),
        "currency": currency,
        "sort_by": sort_by,
    }
    if category_id is not None:
        params["category_id"] = category_id
    if min_price is not None:
        params["filter_float_price:from"] = min_price
    if max_price is not None:
        params["filter_float_price:to"] = max_price
    url = f"{OLX_API_BASE}/?{urllib.parse.urlencode(params)}"
    resp = fetch_url(url, allow_private=allow_private, timeout=timeout)
    parsed = parse_json_doc(resp.body.decode("utf-8", errors="replace"))
    data = parsed.get("data") or {}
    if _meta is not None and isinstance(data, dict):
        total = _olx_api_total(data.get("metadata"))
        if total is not None:
            _meta["total_available"] = total
    items = data.get("data") if isinstance(data, dict) else None
    return list(items) if isinstance(items, list) else []


OLX_HTML_SEARCH_BASE = "https://www.olx.ua/uk/list"
# Single stderr notice for rows that carry no price/city data at all (anchor-link fallback only).
_LINKS_FALLBACK_WARNING = (
    "search-olx fell back to anchor links (OLX API blocked or bot-challenged): prices/city unavailable; "
    "use 'web_agent_tool.py detail-olx <url>' for per-offer prices"
)


def _extract_json_ld_objects(raw_html: str) -> list[dict[str, Any]]:
    objs: list[dict[str, Any]] = []
    # Commented-out <script> blocks are not live markup: strip HTML comments first.
    raw_html = _HTML_COMMENT_RE.sub("", raw_html or "")
    for m in re.finditer(
        r"""<script[^>]*type=["']application/ld\+json["'][^>]*>(.*?)</script>""",
        raw_html,
        re.IGNORECASE | re.DOTALL,
    ):
        blob = m.group(1).strip()
        if not blob:
            continue
        try:
            data = json.loads(blob)
        except json.JSONDecodeError:
            continue
        def _collect(node: Any) -> None:
            if isinstance(node, list):
                for x in node:
                    _collect(x)
            elif isinstance(node, dict):
                objs.append(node)
                graph = node.get("@graph")
                if isinstance(graph, list):
                    _collect(graph)
        _collect(data)
    return objs


def _apply_jsonld_detail(out: dict[str, Any], obj: dict[str, Any], url: str, max_desc_chars: int) -> bool:
    """Fill `out` from one JSON-LD object. Returns True when the object is a listing node."""
    otype = str(obj.get("@type") or "").lower()
    if not (otype in ("product", "offer", "vehicle") or "sku" in obj):
        return False
    sku = obj.get("sku")
    if sku is not None:
        try:
            out["id"] = int(str(sku).strip())
        except ValueError:
            out["id"] = str(sku).strip()
    if obj.get("name") and not out["t"]:
        out["t"] = _clean_text(str(obj["name"]))
    if obj.get("description") and not out["desc"]:
        out["desc"] = parse_html(str(obj["description"]), base_url=url, max_chars=max_desc_chars)["text"]
    offers = obj.get("offers")
    if isinstance(offers, list) and offers:
        offers = offers[0]
    if isinstance(offers, dict):
        if offers.get("price") is not None:
            try:
                out["p"] = int(float(str(offers["price"]).replace(" ", "").replace(",", ".")))
            except (ValueError, OverflowError):
                pass
        if offers.get("priceCurrency"):
            out["cur"] = str(offers["priceCurrency"]).strip()
        if offers.get("url"):
            safe_u = _safe_normalize_url(str(offers["url"]), url)
            if safe_u:
                out["u"] = clean_olx_url(normalize_olx_url(safe_u))
        area = offers.get("areaServed")
        if isinstance(area, dict) and area.get("name"):
            out["c"] = _clean_text(str(area["name"]))
    return True


def parse_olx_html_detail(raw_html: str, url: str, max_desc_chars: int = 800) -> dict[str, Any]:
    """Extract compact listing fields from an OLX HTML page via JSON-LD + og: meta fallback."""
    out: dict[str, Any] = {
        "id": None,
        "t": "",
        "p": None,
        "cur": "UAH",
        "c": "",
        "u": clean_olx_url(normalize_olx_url(normalize_url(url))),
        "desc": "",
        "source": "html_jsonld_fallback",
    }
    for obj in _extract_json_ld_objects(raw_html):
        if _apply_jsonld_detail(out, obj, url, max_desc_chars):
            break

    def _truncate_desc(s: str) -> str:
        # max_desc_chars <= 0 means "unlimited".
        if max_desc_chars > 0 and len(s) > max_desc_chars:
            return s[: max_desc_chars - 1].rstrip() + "…"
        return s

    if not out["t"] or not out["desc"]:
        parsed = parse_html(raw_html, base_url=url, max_chars=max_desc_chars)
        if not out["t"]:
            out["t"] = parsed.get("title") or parsed.get("meta", {}).get("og:title", "")
        if not out["desc"]:
            meta_desc = parsed.get("meta", {}).get("og:description") or parsed.get("meta", {}).get("description") or ""
            out["desc"] = _truncate_desc(meta_desc if meta_desc else parsed.get("text", ""))
    u = clean_olx_url(normalize_olx_url(str(out.get("u") or "")))
    code = extract_short_id(u) or ""
    out["u"] = u
    out["code"] = code
    out["search_url"] = short_id_search_url(code) if code else ""
    return out


def parse_olx_html_search(
    raw_html: str,
    base_url: str,
    max_desc_chars: int = 0,
    include_desc: bool = True,
    skip_promoted: bool = False,
) -> list[dict[str, Any]]:
    """Extract compact search results from an OLX HTML listing page (embedded page state -> JSON-LD -> link cards)."""
    rows: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    seen_urls: set[str] = set()
    base_norm = clean_olx_url(normalize_olx_url(normalize_url(base_url)))

    # Real OLX search pages carry the full offer payload in window.__PRERENDERED_STATE__ (prices/city/params).
    prerendered = parse_olx_prerendered_state(
        raw_html,
        base_url,
        max_desc_chars=max_desc_chars,
        include_desc=include_desc,
        skip_promoted=skip_promoted,
    )
    if prerendered:
        return prerendered

    def _dedup_key(oid: Any, url: str, title: str, price: Any) -> str:
        if oid is not None and str(oid).strip():
            return f"id:{oid}"
        if url and url != base_norm:
            return f"url:{url}"
        return f"title:{title}|{price}"

    for obj in _extract_json_ld_objects(raw_html):
        otype = str(obj.get("@type") or "").lower()
        if otype == "itemlist":
            for el in obj.get("itemListElement") or []:
                item = el.get("item") if isinstance(el, dict) else None
                if not isinstance(item, dict):
                    item = el if isinstance(el, dict) else None
                if not item:
                    continue
                offers = item.get("offers")
                if isinstance(offers, list) and offers:
                    offers = offers[0]
                if not isinstance(offers, dict):
                    offers = {}
                raw_u = str(item.get("url") or "").strip() or str(offers.get("url") or "").strip()
                promo = _url_is_promoted(raw_u)
                if skip_promoted and promo:
                    continue
                u = clean_olx_url(normalize_olx_url(_safe_normalize_url(raw_u, base_url))) if raw_u else ""
                p_val = None
                if offers.get("price") is not None:
                    try:
                        p_val = int(float(str(offers["price"]).replace(" ", "").replace(",", ".")))
                    except (ValueError, OverflowError):
                        pass
                sku = item.get("sku")
                title = _clean_text(str(item.get("name") or ""))
                raw_id: Any = None
                if sku is not None and str(sku).strip():
                    try:
                        raw_id = int(str(sku).strip())
                    except ValueError:
                        raw_id = str(sku).strip()
                oid: Any
                if raw_id is not None:
                    oid = raw_id
                else:
                    seed = u if (u and u != base_norm) else f"{title}|{p_val}"
                    oid = int(hashlib.md5(seed.encode("utf-8")).hexdigest()[:8], 16)
                if u and u != base_norm and u in seen_urls:
                    continue
                dkey = _dedup_key(raw_id, u, title, p_val)
                if dkey in seen_keys:
                    continue
                seen_keys.add(dkey)
                if u and u != base_norm:
                    seen_urls.add(u)
                final_u = u or base_norm
                code = extract_short_id(final_u) or ""
                row: dict[str, Any] = {
                    "id": oid,
                    "t": title,
                    "p": p_val,
                    "cur": str(offers.get("priceCurrency") or "UAH"),
                    "c": "",
                    "cat_id": None,
                    "cond": "",
                    "promo": promo,
                    "biz": False,
                    "d": "",
                    "u": final_u,
                    "code": code,
                    "search_url": short_id_search_url(code) if code else "",
                    "source": "html_jsonld_fallback",
                }
                if include_desc:
                    raw_desc = str(item.get("description") or "")
                    row["desc"] = parse_html(raw_desc, base_url=row["u"], max_chars=max_desc_chars)["text"] if raw_desc else ""
                rows.append(row)
        elif otype == "product":
            offers_obj = obj.get("offers")[0] if isinstance(obj.get("offers"), list) and obj["offers"] else obj.get("offers")
            rec_url = str((offers_obj.get("url") if isinstance(offers_obj, dict) else None) or obj.get("url") or "")
            promo = _url_is_promoted(rec_url)
            if skip_promoted and promo:
                continue
            rec = {
                "id": None,
                "t": "",
                "p": None,
                "cur": "UAH",
                "c": "",
                "u": clean_olx_url(normalize_olx_url(_safe_normalize_url(rec_url, base_url))) if rec_url else base_norm,
                "desc": "",
                "source": "html_jsonld_fallback",
            }
            _apply_jsonld_detail(rec, obj, base_url, max_desc_chars)
            title = rec.get("t", "")
            u = clean_olx_url(normalize_olx_url(rec.get("u", "")))
            raw_id = rec.get("id")
            oid = raw_id
            if oid is None:
                seed = u if (u and u != base_norm) else f"{title}|{rec.get('p')}"
                oid = int(hashlib.md5(seed.encode("utf-8")).hexdigest()[:8], 16)
            if u and u != base_norm and u in seen_urls:
                continue
            dkey = _dedup_key(raw_id, u, title, rec.get("p"))
            if dkey in seen_keys:
                continue
            seen_keys.add(dkey)
            if u and u != base_norm:
                seen_urls.add(u)
            final_u = u or base_norm
            code = extract_short_id(final_u) or ""
            row = {
                "id": oid,
                "t": title,
                "p": rec.get("p"),
                "cur": rec.get("cur", "UAH"),
                "c": rec.get("c", ""),
                "cat_id": None,
                "cond": "",
                "promo": promo,
                "biz": False,
                "d": "",
                "u": final_u,
                "code": code,
                "search_url": short_id_search_url(code) if code else "",
                "source": "html_jsonld_fallback",
            }
            if include_desc:
                row["desc"] = rec.get("desc", "")
            rows.append(row)

    # Fallback anchor extraction if JSON-LD didn't yield any rows
    if not rows:
        for off in extract_offers_from_html_links(raw_html, base_url=base_url, skip_promoted=skip_promoted):
            u = off["url"]
            if u and u != base_norm and u in seen_urls:
                continue
            oid = int(hashlib.md5(u.encode("utf-8")).hexdigest()[:8], 16)
            dkey = _dedup_key(None, u, off["title"], None)
            if dkey in seen_keys:
                continue
            seen_keys.add(dkey)
            if u and u != base_norm:
                seen_urls.add(u)
            code = off.get("short_id") or extract_short_id(u) or ""
            row = {
                "id": oid,
                "t": off["title"],
                "p": None,
                "cur": "UAH",
                "c": "",
                "cat_id": None,
                "cond": "",
                "promo": bool(off.get("promoted")),
                "biz": False,
                "d": "",
                "u": u,
                "code": code,
                "search_url": short_id_search_url(code) if code else "",
                "source": "html_links_fallback",
            }
            if include_desc:
                row["desc"] = ""
            rows.append(row)
    return rows


def cmd_detail_olx(args: argparse.Namespace) -> int:
    target = args.target.strip()
    is_url = target.lower().startswith(("http://", "https://"))
    api_err: ToolError | None = None
    timeout = getattr(args, "timeout", 15.0)

    if not is_url:
        if not (target.isascii() and target.isdigit()):
            raise ToolError(
                "INVALID_INPUT",
                f"detail-olx target must be a numeric offer ID or an http(s) URL, got: {target!r}",
                EXIT_BLOCKED_INPUT,
            )
        try:
            resp = fetch_url(f"{OLX_API_BASE}/{target}/", allow_private=args.allow_private, timeout=timeout)
            parsed = parse_json_doc(resp.body.decode("utf-8", errors="replace"))
            data = parsed.get("data") or {}
            item = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else data
            try:
                row = _parse_olx_item(item, max_desc_chars=args.max_chars)
            except ValueError as e:
                raise ToolError("API_INVALID_RESPONSE", f"Malformed OLX API payload: {e}", EXIT_ERROR) from e
            row["source"] = "api"
            print(json.dumps(row, ensure_ascii=False, indent=2 if args.format == "json-pretty" else None, separators=None if args.format == "json-pretty" else (",", ":")))
            return EXIT_OK
        except ToolError as e:
            api_err = e
            if e.status != 403 and e.code not in ("HTTP_403", "BOT_BLOCKED"):
                raise
            if not args.fallback_url:
                raise ToolError(
                    "API_403_NO_URL",
                    "OLX API returned 403. Pass the listing HTML URL to detail-olx (or --fallback-url) to use the JSON-LD HTML fallback.",
                    EXIT_ERROR,
                    status=403,
                ) from e
            target = args.fallback_url

    resp = fetch_url(target, allow_private=args.allow_private, timeout=timeout)
    row = parse_olx_html_detail(_decode_body(resp.body, getattr(resp, "charset", "")), url=resp.final_url, max_desc_chars=args.max_chars)
    if api_err:
        row["api_fallback_reason"] = api_err.code
    if args.format == "json-pretty":
        print(json.dumps(row, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(row, ensure_ascii=False, separators=(",", ":")))
    return EXIT_OK


def _tsv_cell(v: Any) -> str:
    return str(v if v is not None else "").replace("\t", " ").replace("\r", " ").replace("\n", " ").strip()


def _apply_fetch_output_limits(
    result: dict[str, Any],
    links_limit: int = 0,
    images_limit: int = 0,
    drop_jsonld: bool = False,
    fields: list[str] | None = None,
    max_chars: int = 0,
) -> dict[str, Any]:
    """Copy a fetch result, trim its HTML `data` (list limits / drop-jsonld / text cap), re-project `fields`, recompute out metrics.

    These limits are per-call output concerns: the input result (e.g. a freshly built result or a cached doc)
    is never mutated, so the cached doc stays complete for later calls with other options.
    """
    data = result.get("data")
    if not isinstance(data, dict):
        return dict(result)
    trimmed = _apply_list_limits(data, links_limit=links_limit, images_limit=images_limit, drop_jsonld=drop_jsonld)
    if trimmed.get("type") == "html" and max_chars > 0 and isinstance(trimmed.get("text"), str) and len(trimmed["text"]) > max_chars:
        trimmed = dict(trimmed)
        trimmed["text"] = trimmed["text"][: max_chars - 1].rstrip() + "…"
    if fields:
        if data.get("type") == "json":
            trimmed = dict(trimmed)
            trimmed["data"] = _project_json_payload(trimmed.get("data"), fields)
        else:
            trimmed = project_fields(trimmed, fields)
    out = dict(result)
    out["data"] = trimmed
    metrics = result.get("metrics")
    if isinstance(metrics, dict):
        out_metrics = dict(metrics)
        out_serialized = json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"))
        out_metrics["out_bytes"] = len(out_serialized.encode("utf-8"))
        out_metrics["out_est_tokens"] = est_tokens(out_serialized)
        out["metrics"] = out_metrics
    return out


def process_one_url(
    url: str,
    method: str,
    body_bytes: bytes | None,
    timeout: float,
    retries: int,
    max_bytes: int,
    max_chars: int,
    fields: list[str] | None,
    cache_db: CacheDB | None,
    ttl: int,
    allow_private: bool,
    links_limit: int = 0,
    images_limit: int = 0,
    drop_jsonld: bool = False,
) -> dict[str, Any]:
    try:
        normalized_url = normalize_url(url)
    except (ValueError, AttributeError):
        normalized_url = url
    cache_key = hashlib.sha256(f"{method}:{normalized_url}:{body_bytes or b''}".encode("utf-8")).hexdigest()
    if cache_db and ttl > 0:
        cached = cache_db.get_cache(cache_key)
        if cached is not None:
            return _apply_fetch_output_limits(
                {**cached, "cached": True},
                links_limit=links_limit,
                images_limit=images_limit,
                drop_jsonld=drop_jsonld,
                fields=fields,
                max_chars=max_chars,
            )

    t0 = time.perf_counter()
    resp = fetch_url(
        url,
        method=method,
        data=body_bytes,
        timeout=timeout,
        retries=retries,
        max_bytes=max_bytes,
        allow_private=allow_private,
    )
    text = _decode_body(resp.body, getattr(resp, "charset", ""))
    if text.startswith("\ufeff"):
        text = text.lstrip("\ufeff")
    ctype = resp.content_type
    t_parse = time.perf_counter()

    is_json_ctype = ctype == "application/json" or ctype.endswith("+json")
    is_xml_ctype = ctype in ("application/xml", "text/xml") or ctype.endswith("+xml")
    if is_json_ctype:
        doc = parse_json_doc(text)
    elif is_xml_ctype:
        doc = parse_xml_doc(text)
    elif text.lstrip().startswith(("{", "[")):
        try:
            doc = parse_json_doc(text)
        except ToolError as e:
            if e.code != "INVALID_JSON":
                raise
            # Non-JSON content types often start with '[' / '{' as plain prose (logs, warnings).
            doc = parse_html(text, base_url=resp.final_url)
    elif text.lstrip().startswith("<?xml"):
        doc = parse_xml_doc(text)
    else:
        # Parse the FULL doc: list limits, the text cap and field projection are per-call output
        # concerns (applied in _apply_fetch_output_limits), and the cache must keep the full doc
        # so later calls with other limits / without --fields are not silently truncated.
        doc = parse_html(text, base_url=resp.final_url)

    parse_ms = round((time.perf_counter() - t_parse) * 1000.0, 2)
    out_serialized = json.dumps(doc, ensure_ascii=False, separators=(",", ":"))
    warnings = detect_prompt_injection(doc)
    result: dict[str, Any] = {
        "url": resp.final_url,
        "status": resp.status,
        "content_type": ctype or doc.get("type"),
        "untrusted_content": True,
        "data": doc,
        "metrics": {
            "raw_bytes": len(resp.body),
            "out_bytes": len(out_serialized.encode("utf-8")),
            "raw_est_tokens": est_tokens(text),
            "out_est_tokens": est_tokens(out_serialized),
            "fetch_ms": resp.elapsed_ms,
            "parse_ms": parse_ms,
            "total_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        },
        "cached": False,
    }
    if warnings:
        result["warnings"] = [f"possible_prompt_injection: {w}" for w in warnings]
    if cache_db and ttl > 0:
        cache_db.set_cache(cache_key, resp.final_url, result, ttl=ttl)
    return _apply_fetch_output_limits(
        result,
        links_limit=links_limit,
        images_limit=images_limit,
        drop_jsonld=drop_jsonld,
        fields=fields,
        max_chars=max_chars,
    )


# ---------------------------------------------------------------------------
# 6. CLI
# ---------------------------------------------------------------------------

def cmd_fetch(args: argparse.Namespace) -> int:
    urls: list[str]
    raw_urls = list(args.urls)
    if raw_urls == ["-"]:
        urls = [ln.strip() for ln in sys.stdin.read().splitlines() if ln.strip()]
    else:
        urls = raw_urls
    if not urls:
        raise ToolError("INVALID_INPUT", "No URLs provided", EXIT_BLOCKED_INPUT)

    fields = [f.strip() for f in args.fields.split(",") if f.strip()] if args.fields else None
    body_bytes = args.data.encode("utf-8") if args.data is not None else None
    cache_db = CacheDB(Path(args.cache_db)) if args.cache_db else None

    try:
        results: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        outcomes: dict[int, tuple[dict[str, Any] | None, dict[str, Any] | None]] = {}
        max_workers = max(1, min(args.concurrency, len(urls)))

        def _work(u: str) -> dict[str, Any]:
            return process_one_url(
                url=u,
                method=args.method,
                body_bytes=body_bytes,
                timeout=args.timeout,
                retries=args.retries,
                max_bytes=args.max_bytes,
                max_chars=args.max_chars,
                fields=fields,
                cache_db=cache_db,
                ttl=args.ttl,
                allow_private=args.allow_private,
                links_limit=args.links_limit,
                images_limit=args.images_limit,
                drop_jsonld=args.drop_jsonld,
            )

        if max_workers == 1:
            for i, u in enumerate(urls):
                if i > 0 and args.delay > 0:
                    time.sleep(args.delay)
                try:
                    res = _work(u)
                    results.append(res)
                    outcomes[i] = (res, None)
                except ToolError as e:
                    err_item = {"url": u, **e.to_dict()}
                    errors.append(err_item)
                    outcomes[i] = (None, err_item)
                    if len(urls) == 1:
                        print(json.dumps(_merge_pending_warnings(e.to_dict()), ensure_ascii=False), file=sys.stderr)
                        return e.exit_code
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
                futs = {pool.submit(_work, u): (i, u) for i, u in enumerate(urls)}
                for fut in concurrent.futures.as_completed(futs):
                    i, u = futs[fut]
                    try:
                        res = fut.result()
                        outcomes[i] = (res, None)
                    except ToolError as e:
                        err_item = {"url": u, **e.to_dict()}
                        outcomes[i] = (None, err_item)
            # as_completed yields in completion order: rebuild both lists in the caller's URL order.
            for i in range(len(urls)):
                res_i, err_i = outcomes.get(i, (None, None))
                if res_i is not None:
                    results.append(res_i)
                elif err_i is not None:
                    errors.append(err_i)

        payload: Any = results[0] if len(urls) == 1 and results else {"results": results, "errors": errors}
        if args.format == "tsv" and len(urls) == 1 and results:
            d = results[0]["data"]
            print(f"title\t{_tsv_cell(d.get('title', ''))}")
            print(f"url\t{_tsv_cell(results[0]['url'])}")
            print(f"text\t{_tsv_cell(d.get('text', ''))}")
        elif args.format == "tsv" and len(urls) > 1:
            print("url\tstatus\ttitle\ttext")
            for i, u in enumerate(urls):
                res, err_item = outcomes.get(i, (None, None))
                if res is not None:
                    d = res.get("data") if isinstance(res.get("data"), dict) else {}
                    print(f"{_tsv_cell(res.get('url', u))}\t{res.get('status', '')}\t{_tsv_cell(d.get('title', ''))}\t{_tsv_cell(d.get('text', ''))}")
                else:
                    code = (err_item or {}).get("error_code", "")
                    print(f"{_tsv_cell(u)}\t{_tsv_cell(code)}\t\t")
        elif args.format == "json-pretty":
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        if errors and args.format == "tsv" and len(urls) > 1:
            print(json.dumps(_merge_pending_warnings({"errors": errors}), ensure_ascii=False), file=sys.stderr)
        else:
            pending = _drain_pending_warnings()
            if pending:
                print(json.dumps({"warnings": pending}, ensure_ascii=False), file=sys.stderr)
        return EXIT_ERROR if (errors and not results) else EXIT_OK
    finally:
        if cache_db:
            cache_db.close()


def cmd_facets_olx(args: argparse.Namespace) -> int:
    raw = fetch_olx_raw(
        args.query,
        limit=args.limit,
        allow_private=args.allow_private,
        timeout=getattr(args, "timeout", 15.0),
    )
    counts = Counter()
    sample_titles: dict[int, str] = {}
    for it in raw:
        if not isinstance(it, dict):
            continue
        cat = it.get("category")
        cid = cat.get("id") if isinstance(cat, dict) else None
        # Strict: only a real int (not bool) or an ASCII-digit string (spaces stripped) counts.
        if isinstance(cid, bool):
            continue
        if isinstance(cid, int):
            cid_int = cid
        elif isinstance(cid, str):
            s = cid.strip()
            if not (s.isascii() and s.isdigit()):
                continue
            try:
                cid_int = int(s)
            except (TypeError, ValueError, OverflowError):
                continue
        else:
            continue
        counts[cid_int] += 1
        sample_titles.setdefault(cid_int, str(it.get("title") or "").strip()[:60])
    rows = [{"cat_id": cid, "count": cnt, "sample": sample_titles[cid]} for cid, cnt in counts.most_common()]
    if args.format == "tsv":
        print("cat_id\tcount\tsample")
        for r in rows:
            print(f"{r['cat_id']}\t{r['count']}\t{_tsv_cell(r['sample'])}")
    else:
        print(json.dumps(rows, ensure_ascii=False, separators=(",", ":")))
    return EXIT_OK


def _parse_batch_queries(raw_args: list[str]) -> list[str]:
    """Accept multiple CLI args, an inline JSON array, or '-' to read lines/JSON array from stdin."""
    if len(raw_args) == 1 and raw_args[0] == "-":
        blob = sys.stdin.read().strip()
        if not blob:
            return []
        if blob.startswith("["):
            try:
                parsed = json.loads(blob)
                if isinstance(parsed, list):
                    return [str(x).strip() for x in parsed if str(x).strip()]
            except json.JSONDecodeError:
                pass
        return [ln.strip() for ln in blob.splitlines() if ln.strip()]

    if len(raw_args) == 1 and raw_args[0].strip().startswith("["):
        try:
            parsed = json.loads(raw_args[0])
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except json.JSONDecodeError:
            pass

    return [q.strip() for q in raw_args if q.strip()]


def compute_price_stats(offers: list[dict[str, Any]], currency: str = "UAH") -> dict[str, Any]:
    target_currency = str(currency or "").upper()
    prices = sorted(
        int(o["p"])
        for o in offers
        if o.get("p") is not None and str(o.get("cur") or currency or "").upper() == target_currency
    )
    # Only hashable scalar category IDs are counted (a malformed list/dict cat_id must not crash Counter).
    cats = dict(
        Counter(
            o.get("cat_id")
            for o in offers
            if isinstance(o.get("cat_id"), (str, int, float)) and not isinstance(o.get("cat_id"), bool)
        ).most_common(5)
    )
    if not prices:
        return {"count": len(offers), "priced": 0, "cur": currency, "cats": cats}
    qs = statistics.quantiles(prices, n=4) if len(prices) >= 4 else [prices[0], statistics.median(prices), prices[-1]]
    return {
        "count": len(offers),
        "priced": len(prices),
        "cur": currency,
        "min": prices[0],
        "max": prices[-1],
        "avg": round(sum(prices) / len(prices)),
        "median": round(statistics.median(prices)),
        "mid_range": [round(qs[0]), round(qs[2])],
        "cats": cats,
    }


def _fetch_single_olx_query(query: str, args: argparse.Namespace) -> list[dict[str, Any]]:
    include_desc = not getattr(args, "no_desc", False)
    desc_chars = int(getattr(args, "desc_chars", 0) or 0)
    # --exclude/--must-match match against descriptions too, so fetch them even with --no-desc.
    needs_desc_for_filter = bool(getattr(args, "exclude", None) or getattr(args, "must_match", None))
    fetch_desc = include_desc or needs_desc_for_filter
    parse_desc_chars = desc_chars if include_desc else 0
    # --limit is per page; --pages is capped by --max-pages so a typo cannot turn into a request burst.
    limit_eff = min(max(args.limit, 1), 50)
    pages = max(1, min(int(getattr(args, "pages", 1) or 1), int(getattr(args, "max_pages", 10) or 10)))
    delay = float(getattr(args, "delay", 0.0) or 0.0)
    recorder = getattr(args, "_olx_meta_recorder", None)

    def _report(total_available: int | None, fetched: int, pages_fetched: int) -> None:
        if callable(recorder):
            recorder(query, {"total_available": total_available, "fetched": fetched, "pages_fetched": pages_fetched})

    try:
        rows: list[dict[str, Any]] = []
        seen_ids: set[Any] = set()
        start_offset = max(args.offset, 0)
        total_available: int | None = None
        pages_fetched = 0
        for page_idx in range(pages):
            if page_idx > 0 and delay > 0:
                time.sleep(delay)
            offset = start_offset + page_idx * limit_eff
            page_meta: dict[str, Any] = {}
            try:
                raw = fetch_olx_raw(
                    query=query,
                    limit=limit_eff,
                    offset=offset,
                    category_id=args.category_id,
                    min_price=args.min_price,
                    max_price=args.max_price,
                    currency=args.currency,
                    sort_by=args.sort,
                    allow_private=args.allow_private,
                    timeout=args.timeout,
                    _meta=page_meta,
                )
            except ToolError as e:
                if page_idx == 0:
                    raise  # page 1 keeps today's behaviour: 403 -> HTML fallback, 500 -> error
                _record_pending_warning(f"pagination stopped at page {page_idx + 1}: {e.code}")
                break  # a later page failed: keep the rows already collected
            pages_fetched += 1
            if total_available is None:
                total_available = page_meta.get("total_available")
            new_ids = 0
            for it in raw:
                try:
                    row = _parse_olx_item(it, max_desc_chars=parse_desc_chars, include_desc=fetch_desc)
                except (KeyError, TypeError, ValueError, AttributeError):
                    continue
                if row["id"] in seen_ids:
                    continue
                seen_ids.add(row["id"])
                row["query"] = query
                rows.append(row)
                new_ids += 1
            if not raw or new_ids == 0 or (total_available is not None and offset + limit_eff >= total_available):
                break
        _report(total_available, len(rows), pages_fetched)
        return rows
    except ToolError as e:
        if e.status == 403 or e.code in ("HTTP_403", "BOT_BLOCKED"):
            slug = urllib.parse.quote(query.strip().replace(" ", "-"))
            qparams: dict[str, Any] = {}
            if args.min_price is not None:
                qparams["search[filter_float_price:from]"] = args.min_price
            if args.max_price is not None:
                qparams["search[filter_float_price:to]"] = args.max_price
            # The HTML listing ignores the API's offset/limit/currency defaults: only pass non-default values.
            if args.sort is not None and args.sort != "created_at:desc":
                qparams["search[order]"] = args.sort
            if args.currency and args.currency != "UAH":
                qparams["currency"] = args.currency
            rows = []
            row_index: dict[Any, int] = {}
            total_available = None
            total_pages: int | None = None
            pages_fetched = 0
            row_cap = limit_eff * pages
            for page_no in range(1, pages + 1):
                if page_no > 1 and delay > 0:
                    time.sleep(delay)
                page_qparams = dict(qparams)
                if page_no > 1:
                    page_qparams["page"] = page_no  # HTML pages by ?page=<n>; page 1 keeps today's exact URL
                html_url = f"{OLX_HTML_SEARCH_BASE}/q-{slug}/"
                if page_qparams:
                    html_url += "?" + urllib.parse.urlencode(page_qparams)
                try:
                    hresp = fetch_url(html_url, allow_private=args.allow_private, timeout=args.timeout)
                except ToolError as e:
                    if page_no == 1:
                        raise  # page 1 failures keep bubbling to the caller
                    _record_pending_warning(f"pagination stopped at page {page_no}: {e.code}")
                    break  # a later page failed: keep the rows already collected
                page_html = _decode_body(hresp.body, getattr(hresp, "charset", ""))
                pages_fetched += 1
                # Fill the totals from the first page that carries them (usually page 1) and keep them.
                if total_available is None or total_pages is None:
                    page_total_elements, page_total_pages = _prerendered_listing_meta(page_html)
                    if total_available is None:
                        total_available = page_total_elements
                    if total_pages is None:
                        total_pages = page_total_pages
                # No per-page slice: OLX repeats promoted rows at the top of every page, so slicing
                # before the cross-page dedup would drop real offers. The total is capped below instead.
                page_rows = parse_olx_html_search(
                    page_html,
                    base_url=hresp.final_url,
                    max_desc_chars=parse_desc_chars,
                    include_desc=fetch_desc,
                    skip_promoted=bool(getattr(args, "skip_promoted", False)),
                )
                new_ids = 0
                for r in page_rows:
                    rid = r.get("id")
                    seen_at = row_index.get(rid)
                    if seen_at is not None:
                        # A promoted copy seen first is replaced in place by the organic copy from a later page.
                        if rows[seen_at].get("promo") and not r.get("promo"):
                            r["query"] = query
                            rows[seen_at] = r
                        continue
                    row_index[rid] = len(rows)
                    r["query"] = query
                    rows.append(r)
                    new_ids += 1
                if not page_rows or new_ids == 0 or (total_pages is not None and page_no >= total_pages) or len(rows) >= row_cap:
                    break
            rows = rows[:row_cap]
            if args.category_id is not None:
                # The HTML listing has no category query param (OLX answers 404), so filter locally by cat_id.
                want_cat = str(args.category_id)
                rows = [r for r in rows if r.get("cat_id") is None or str(r.get("cat_id")) == want_cat]
            fetched = len(rows)
            _report(total_available, fetched, pages_fetched)
            return rows
        raise


def cmd_search_olx(args: argparse.Namespace) -> int:
    queries = _parse_batch_queries(args.queries)
    if not queries:
        raise ToolError("INVALID_INPUT", "No search queries provided", EXIT_BLOCKED_INPUT)

    # Deduplicate identical queries while keeping order
    uniq_queries = _dedup_keep_order(queries)
    # --pages is capped by --max-pages so a typo cannot turn into a request burst.
    requested_pages = int(getattr(args, "pages", 1) or 1)
    max_pages = int(getattr(args, "max_pages", 10) or 10)
    pages = max(1, min(requested_pages, max_pages))
    if requested_pages > max_pages:
        _record_pending_warning(f"--pages {requested_pages} clamped to --max-pages {max_pages}")
    args.pages = pages

    # Per-query pagination metadata: queries run in worker threads, so guard the dict with a lock.
    meta_by_query: dict[str, dict[str, Any]] = {}
    meta_lock = threading.Lock()

    def _record_olx_meta(query: str, meta: dict[str, Any]) -> None:
        with meta_lock:
            meta_by_query[query] = dict(meta)

    args._olx_meta_recorder = _record_olx_meta
    try:
        exc_re = re.compile(args.exclude, re.IGNORECASE) if args.exclude else None
        must_re = re.compile(args.must_match, re.IGNORECASE) if args.must_match else None
    except re.error as e:
        raise ToolError("INVALID_INPUT", f"Invalid regex: {e}", EXIT_BLOCKED_INPUT) from e

    batch_rows: dict[str, list[dict[str, Any]]] = {}
    errors: list[dict[str, Any]] = []
    max_workers = max(1, min(args.concurrency, len(uniq_queries)))

    if max_workers == 1:
        for idx, q in enumerate(uniq_queries):
            if idx > 0 and args.delay > 0:
                time.sleep(args.delay)
            try:
                batch_rows[q] = _fetch_single_olx_query(q, args)
            except ToolError as e:
                errors.append({"query": q, **e.to_dict()})
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {pool.submit(_fetch_single_olx_query, q, args): q for q in uniq_queries}
            for fut in concurrent.futures.as_completed(futs):
                q = futs[fut]
                try:
                    batch_rows[q] = fut.result()
                except ToolError as e:
                    errors.append({"query": q, **e.to_dict()})

    # Consolidate, filter, deduplicate & update SQLite on the main thread (single-block output)
    cache_db = CacheDB(Path(args.cache_db)) if args.cache_db else None
    out: list[dict[str, Any]] = []
    seen_ids: set[Any] = set()
    try:
        for q in uniq_queries:
            for row in batch_rows.get(q) or []:
                rid = row.get("id")
                if rid in seen_ids:
                    continue
                if args.skip_promoted and row.get("promo"):
                    continue
                price = row.get("p")
                row_currency = row.get("cur") or args.currency
                if price is not None and str(row_currency).upper() == str(args.currency).upper():
                    if args.min_price is not None and price < args.min_price:
                        continue
                    if args.max_price is not None and price > args.max_price:
                        continue
                hay = f"{row.get('t', '')} {row.get('desc', '')}"
                if exc_re and exc_re.search(hay):
                    continue
                if must_re and not must_re.search(hay):
                    continue
                seen_ids.add(rid)
                if cache_db:
                    st = cache_db.track_item(
                        f"olx:{rid}",
                        "olx.ua",
                        row.get("t", ""),
                        row.get("p"),
                        str(row_currency),
                        row.get("u", ""),
                        commit=False,
                    )
                    row["st"] = st
                    if args.only_new and st == "seen":
                        continue
                out.append(row)
        if cache_db:
            # One commit for the whole batch instead of a SQLite commit per row.
            cache_db.commit()
    finally:
        if cache_db:
            cache_db.close()

    include_desc = not getattr(args, "no_desc", False)
    if not include_desc:
        for r in out:
            r.pop("desc", None)

    def _pagination_for(q: str | None = None) -> dict[str, Any]:
        """Aggregated pagination counters for one query, or across all queries when `q` is None."""
        metas = (
            [meta_by_query.get(q) or {}]
            if q is not None
            else [meta_by_query.get(name) or {} for name in uniq_queries]
        )
        totals = [m["total_available"] for m in metas if isinstance(m.get("total_available"), int)]
        return {
            "total_available": sum(totals) if totals else None,
            "fetched": sum(int(m.get("fetched") or 0) for m in metas),
            "pages_fetched": sum(int(m.get("pages_fetched") or 0) for m in metas),
        }

    pagination = _pagination_for()
    # Stats/summary carry the metadata as soon as paging happened or any total is known; single-page
    # listing output stays byte-identical, so stderr only gets the counters when several pages were asked for.
    pagination_on = args.pages > 1 or pagination["total_available"] is not None
    pagination_diag_on = args.pages > 1

    def _emit_diagnostics(*, with_pagination: bool = True) -> None:
        """One stderr JSON line for everything the model must not miss (stdout stays pure TSV/JSON)."""
        diag: dict[str, Any] = {}
        warnings: list[str] = []
        # Anchor-link fallback rows carry no price/city at all.
        if any(r.get("source") == "html_links_fallback" for r in out):
            warnings.append(_LINKS_FALLBACK_WARNING)
        warnings.extend(_drain_pending_warnings())
        if warnings:
            diag["warnings"] = warnings
        if errors:
            diag["errors"] = errors
        if with_pagination and pagination_diag_on:
            diag["pagination"] = dict(pagination)
        if diag:
            print(json.dumps(diag, ensure_ascii=False), file=sys.stderr)

    summary_mode = bool(getattr(args, "summary", False))
    if summary_mode or getattr(args, "stats_only", False):
        summary_top = int(getattr(args, "summary_top", 5) or 0) if summary_mode else 0

        def _stats_or_summary(rows: list[dict[str, Any]], q: str | None = None) -> dict[str, Any]:
            result = compute_price_stats(rows, currency=args.currency)
            if summary_mode:
                top_rows: list[dict[str, Any]] = []
                if summary_top > 0:
                    target_currency = str(args.currency or "").upper()
                    priced = [
                        r
                        for r in rows
                        if r.get("p") is not None
                        and str(r.get("cur") or args.currency or "").upper() == target_currency
                    ]
                    priced.sort(key=lambda r: r["p"])  # stable: ties keep original order
                    top_rows = [
                        {
                            "id": r.get("id"),
                            "t": r.get("t", ""),
                            "p": r.get("p"),
                            "cur": r.get("cur") or args.currency,
                            "c": r.get("c", ""),
                            "u": r.get("u", ""),
                            "code": r.get("code", ""),
                        }
                        for r in priced[:summary_top]
                    ]
                result["top"] = top_rows
            if pagination_on:
                result.update(_pagination_for(q))
            return result

        stats_all = _stats_or_summary(out)
        if len(uniq_queries) > 1:
            per_q = {q: _stats_or_summary([r for r in out if r.get("query") == q], q) for q in uniq_queries}
            stats_payload: dict[str, Any] = {"total": stats_all, "by_query": per_q}
        else:
            stats_payload = stats_all
        if args.format == "tsv":
            s = stats_all
            mr = f"{s['mid_range'][0]}-{s['mid_range'][1]}" if "mid_range" in s else "n/a"
            line = f"count={s['count']} priced={s['priced']} cur={s['cur']} min={s.get('min','n/a')} max={s.get('max','n/a')} avg={s.get('avg','n/a')} median={s.get('median','n/a')} p25-p75={mr} cats={s['cats']}"
            if pagination_on:
                total_seen = s.get("total_available")
                line += f" total_available={total_seen if total_seen is not None else 'n/a'} fetched={s.get('fetched', 0)} pages_fetched={s.get('pages_fetched', 0)}"
            if summary_mode:
                # ':' / ';' inside titles would break the id:price:title;... structure -> spaces
                top_str = ";".join(
                    f"{r['id']}:{r['p']}:{_tsv_cell(r['t']).replace(':', ' ').replace(';', ' ')}" for r in s["top"]
                )
                line += f" top={top_str}"
            print(line)
        elif args.format == "json-pretty":
            print(json.dumps(stats_payload, ensure_ascii=False, indent=2))
        else:
            print(json.dumps(stats_payload, ensure_ascii=False, separators=(",", ":")))
        # Stats/summary already carry the pagination counters on stdout -> keep stderr free of them.
        _emit_diagnostics(with_pagination=False)
        return EXIT_ERROR if errors and not out else EXIT_OK

    multi = len(uniq_queries) > 1
    if args.format == "tsv":
        cols = ["id", "price", "cat", "st", "city", "title", "url", "code"]
        if include_desc:
            cols.append("desc")
        if multi:
            cols.insert(0, "query")
        print("\t".join(cols))
        for r in out:
            if r.get("p") is not None:
                p = f"{r['p']}{r['cur']}"
            elif r.get("source") == "html_links_fallback":
                # anchor-link fallback carries no price data at all -> empty cell, not "n/a"
                p = ""
            else:
                p = "n/a"
            cells = [str(r.get("id", "")), p, str(r.get("cat_id") or ""), r.get("st", ""), _tsv_cell(r.get("c", "")), _tsv_cell(r.get("t", "")), _tsv_cell(r.get("u", "")), _tsv_cell(r.get("code", ""))]
            if include_desc:
                cells.append(_tsv_cell(r.get("desc", "")))
            if multi:
                cells.insert(0, _tsv_cell(r.get("query", "")))
            print("\t".join(cells))
    elif args.format == "json-pretty":
        payload = {"results": out, "errors": errors} if (errors and multi) else out
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        payload = {"results": out, "errors": errors} if (errors and multi) else out
        print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    _emit_diagnostics()
    return EXIT_ERROR if errors and not out else EXIT_OK


def cmd_cache_purge(args: argparse.Namespace) -> int:
    path = Path(args.cache_db)
    if not path.exists():
        # Never create an empty DB just to report 0 deleted rows.
        print(json.dumps({"deleted_expired": 0, "missing": True}))
        return EXIT_OK
    db = CacheDB(path)
    try:
        deleted = db.purge_expired()
        print(json.dumps({"deleted_expired": deleted}))
        return EXIT_OK
    finally:
        db.close()


class _JsonArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that reports usage errors as one JSON line on stderr (exit 2), not plain usage text."""

    def error(self, message: str) -> None:
        print(json.dumps({"error_code": "INVALID_INPUT", "message": message}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(EXIT_BLOCKED_INPUT)


def _non_negative_int(value: str) -> int:
    """argparse type: ASCII digits only, >= 0 (0 usually means 'unlimited' / 'none')."""
    s = value.strip()
    if not (s.isascii() and s.isdigit()):
        raise argparse.ArgumentTypeError(f"invalid non-negative int value: {value!r}")
    return int(s)


def _positive_int(value: str) -> int:
    """argparse type: ASCII digits only, >= 1 (page counts; 0 pages makes no sense)."""
    s = value.strip()
    if not (s.isascii() and s.isdigit()) or int(s) < 1:
        raise argparse.ArgumentTypeError(f"invalid positive int value: {value!r}")
    return int(s)


def build_parser() -> argparse.ArgumentParser:
    p = _JsonArgumentParser(prog="web_agent_tool", description="Autonomous token-efficient web parser CLI for AI agents.")
    sub = p.add_subparsers(dest="cmd", required=True, parser_class=_JsonArgumentParser)

    f = sub.add_parser("fetch", help="Fetch and parse one or more HTTP(S) URLs (or '-' for a stdin URL list).")
    f.add_argument("urls", nargs="+", help="One or more HTTP(S) URLs; a single '-' reads a URL list from stdin.")
    f.add_argument("--method", choices=["GET", "POST"], default="GET")
    f.add_argument("--data", default=None, help="POST body payload.")
    f.add_argument("--timeout", type=float, default=15.0)
    f.add_argument("--retries", type=int, default=2)
    f.add_argument("--delay", type=float, default=0.3)
    f.add_argument("--concurrency", type=int, default=1)
    f.add_argument("--max-bytes", type=int, default=5 * 1024 * 1024)
    f.add_argument("--max-chars", type=int, default=4000)
    f.add_argument("--links-limit", type=_non_negative_int, default=30, help="Max links to keep in HTML output (default: 30; 0 = unlimited).")
    f.add_argument("--images-limit", type=_non_negative_int, default=10, help="Max images to keep in HTML output (default: 10; 0 = unlimited).")
    f.add_argument("--drop-jsonld", action="store_true", help="Drop HTML json_ld entries (key stays as an empty list).")
    f.add_argument("--fields", default=None, help="Comma-separated field projection.")
    f.add_argument("--cache-db", default=None)
    f.add_argument("--ttl", type=int, default=0, help="Cache TTL seconds (0 disables cache).")
    f.add_argument("--format", choices=["json", "json-pretty", "tsv"], default="json")
    f.add_argument("--allow-private", action="store_true", help=argparse.SUPPRESS)
    f.set_defaults(func=cmd_fetch)

    fo = sub.add_parser("facets-olx", help="Summarize OLX.ua category IDs for a query.")
    fo.add_argument("query")
    fo.add_argument("--limit", type=int, default=30)
    fo.add_argument("--timeout", type=float, default=15.0, help="Per-request HTTP timeout seconds.")
    fo.add_argument("--format", choices=["tsv", "json"], default="tsv")
    fo.add_argument("--allow-private", action="store_true", help=argparse.SUPPRESS)
    fo.set_defaults(func=cmd_facets_olx)

    so = sub.add_parser(
        "search-olx",
        help="Generic OLX.ua parallel batch search (one or more queries, JSON array, or '-' from stdin).",
        epilog=(
            "When the OLX API is blocked (HTTP 403, or a bot/CAPTCHA challenge), search-olx falls back to the search HTML page: first the embedded "
            "page state (window.__PRERENDERED_STATE__), then JSON-LD, then anchor links. JSON rows name the path used "
            "in 'source'; 'html_links_fallback' rows carry no prices and print one warning line to stderr. "
            "Use --pages N (capped by --max-pages, default 10) to walk several result pages per query; --delay is also slept between pages "
            "of the same query. The API path pages with offset/limit, so --offset applies there and --limit is the per-page size and offset step. "
            "The HTML fallback ignores --offset, pages with ?page=<p>, forwards search[order]/currency only when --sort/--currency differ from "
            "the defaults, and caps the total rows at --limit * --pages before filtering --category-id locally instead of passing it to the "
            "HTML URL (fallback rows without a category id are kept), so a filtered result can be shorter than the cap. On the HTML fallback "
            "total_available is the unfiltered listing.listing.totalElements value. --stats-only/--summary report total_available, fetched and "
            "pages_fetched: fetched counts the rows collected for the query before CLI-level filters (price/regex/promote/only-new), so it can "
            "exceed count, and multi-query total_available is the sum across queries. In listing mode the stderr pagination key appears only "
            "when effective --pages > 1."
        ),
    )
    so.add_argument("queries", nargs="+", help="One or more queries, inline JSON array, or '-' for stdin.")
    so.add_argument("--concurrency", type=int, default=3, help="Max parallel query workers (default: 3).")
    so.add_argument("--delay", type=float, default=0.0, help="Optional delay between queries when --concurrency=1 (also slept between pages of the same query when > 0).")
    so.add_argument("--limit", type=int, default=20, help="Rows per page on the API path (clamped 1..50); on the HTML fallback it caps --limit * --pages rows in total (default: 20).")
    so.add_argument("--pages", type=_positive_int, default=1, help="Result pages to fetch per query (default: 1; capped by --max-pages).")
    so.add_argument("--max-pages", type=_positive_int, default=10, help="Safety ceiling for --pages (default: 10).")
    so.add_argument("--offset", type=int, default=0, help="Result offset on the API path only (the HTML fallback ignores it).")
    so.add_argument("--category-id", type=int, default=None, help="Filter by OLX category id. The HTML fallback filters locally (OLX HTML has no category query param); fallback rows without a category id are kept.")
    so.add_argument("--min-price", type=int, default=None)
    so.add_argument("--max-price", type=int, default=None)
    so.add_argument("--currency", default="UAH")
    so.add_argument("--sort", default="created_at:desc")
    so.add_argument("--exclude", default=None)
    so.add_argument("--must-match", default=None)
    so.add_argument("--skip-promoted", action="store_true")
    so.add_argument("--include-desc", action="store_true", help="Kept for backwards compatibility (descriptions are included by default).")
    so.add_argument("--no-desc", action="store_true", help="Omit descriptions for ultra-compact output.")
    so.add_argument("--desc-chars", type=int, default=0, help="Optional description char cap (0 = unlimited, default).")
    so.add_argument("--stats-only", action="store_true", help="Emit only price/category statistics computed by CLI.")
    so.add_argument("--summary", action="store_true", help="Emit price/category statistics plus the N cheapest priced offers (top-N); wins over --stats-only.")
    so.add_argument("--summary-top", type=_non_negative_int, default=5, help="Rows in the --summary top list (default: 5; 0 = none; only with --summary).")
    so.add_argument("--cache-db", "--db", dest="cache_db", default=None)
    so.add_argument("--timeout", type=float, default=15.0, help="Per-request HTTP timeout seconds.")
    so.add_argument("--only-new", action="store_true")
    so.add_argument("--format", choices=["tsv", "json", "json-pretty"], default="tsv")
    so.add_argument("--allow-private", action="store_true", help=argparse.SUPPRESS)
    so.set_defaults(func=cmd_search_olx)

    do = sub.add_parser("detail-olx", help="Fetch single OLX.ua listing by ID or URL (with HTML JSON-LD fallback on 403).")
    do.add_argument("target", help="Numeric offer ID or full OLX listing URL.")
    do.add_argument("--fallback-url", default=None, help="HTML listing URL to use if API returns 403.")
    do.add_argument("--max-chars", type=int, default=800)
    do.add_argument("--timeout", type=float, default=15.0, help="Per-request HTTP timeout seconds.")
    do.add_argument("--format", choices=["json", "json-pretty"], default="json")
    do.add_argument("--allow-private", action="store_true", help=argparse.SUPPRESS)
    do.set_defaults(func=cmd_detail_olx)

    cp = sub.add_parser("cache-purge", help="Delete expired cache rows from SQLite DB.")
    cp.add_argument("--cache-db", required=True)
    cp.set_defaults(func=cmd_cache_purge)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    _drain_pending_warnings()  # drop warnings left over from earlier in-process CacheDB use
    try:
        rc = args.func(args)
    except ToolError as e:
        print(json.dumps(_merge_pending_warnings(e.to_dict()), ensure_ascii=False), file=sys.stderr)
        return e.exit_code
    pending = _drain_pending_warnings()
    if pending:
        print(json.dumps({"warnings": pending}, ensure_ascii=False), file=sys.stderr)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())