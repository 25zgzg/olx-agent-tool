# conftest.py
import importlib
import io
import json
import sys
import urllib.error
from unittest.mock import patch

import pytest

MODULE_NAME = "olx_agent_tool"   # ADAPT: якщо файл називається інакше


@pytest.fixture(scope="session")
def tool():
    """Імпортує модуль один раз на сесію."""
    mod = importlib.import_module(MODULE_NAME)
    return mod


@pytest.fixture
def tmp_db(tmp_path):
    return str(tmp_path / "olx_cache.db")


# ---------- мок-дані ----------

def make_offer(
    oid=1,
    title="Tesla P40 24GB",
    price=15000,
    promoted=False,
    desc="",
    category_id=1554,
    location="Kyiv",
    state="used",
):
    """Real OLX API params-shaped offer (price/state live in `params`)."""
    return {
        "id": oid,
        "title": title,
        "url": f"https://www.olx.ua/d/uk/obyavlenie/{oid}",
        "params": [
            {"key": "price", "value": {"value": price, "currency": "UAH"}},
            {"key": "state", "value": {"label": state}},
        ],
        "location": {"city": {"name": location}},
        "category": {"id": category_id},
        "promotion": {"highlighted": promoted, "top_ad": False, "urgent": False},
        "last_refresh_time": "2026-12-20T10:00:00+0200",
        "description": desc,
    }


def make_payload(offers):
    return json.dumps({"data": offers, "metadata": {"total": len(offers)}}).encode()


class FakeResponse:
    def __init__(self, body: bytes, status: int = 200, headers=None, url: str = ""):
        self._body = body
        self.status = status
        self.headers = headers if headers is not None else {}
        self._url = url

    def read(self, n: int = -1):
        if n is None or n < 0:
            data, self._body = self._body, b""
            return data
        data, self._body = self._body[:n], self._body[n:]
        return data

    def geturl(self) -> str:
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def make_http_sequence(*responses):
    """
    Складає side_effect для urllib.request.urlopen з переліку:
      FakeResponse(...)         → успішна відповідь
      ("429", "Too Many")       → HTTPError 429
      ("403", "Forbidden")      → HTTPError 403
      ("timeout",)              → TimeoutError / socket.timeout
      ("json", "{bad json")     → 200 OK, але некоректний JSON у тілі
    """
    items = list(responses)

    def side(url, *a, **kw):
        if not items:
            raise AssertionError("urlopen викликано більше разів, ніж передбачено")
        item = items.pop(0)
        if isinstance(item, FakeResponse):
            return item
        if isinstance(item, tuple) and item[0] in ("429", "403", "500", "502", "503"):
            raise urllib.error.HTTPError(url, int(item[0]), item[1], {}, None)
        if isinstance(item, tuple) and item[0] == "timeout":
            raise TimeoutError("simulated timeout")
        if isinstance(item, tuple) and item[0] == "json":
            return FakeResponse(item[1].encode())
        raise AssertionError(f"невідомий елемент послідовності: {item!r}")

    return side


class _RouterOpener:
    """Fake build_opener() result: routes opener.open(req, timeout) to the mock router."""

    def __init__(self, router):
        self.router = router

    def open(self, req, timeout=None):
        url = getattr(req, "full_url", None) or str(req)
        return self.router(url, timeout=timeout)


def _http_patches(http_side_effect):
    """Patch every HTTP/DNS/sleep seam used by web_agent_tool.fetch_url."""
    def fake_getaddrinfo(host, port, *a, **k):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port))]

    return [
        patch("urllib.request.urlopen", side_effect=http_side_effect),
        patch("urllib.request.build_opener", side_effect=lambda *a, **k: _RouterOpener(http_side_effect)),
        patch("socket.getaddrinfo", side_effect=fake_getaddrinfo),
        patch("time.sleep", side_effect=lambda _s: None),
    ]


def run_cli(tool, argv, http_side_effect=None, timeout=5):
    """Запуск CLI in-process. Повертає (rc, stdout, stderr)."""
    out, err, rc = io.StringIO(), io.StringIO(), 0

    real_argv = sys.argv
    try:
        sys.argv = ["olx_agent_tool.py", *argv]
        with patch("sys.stdout", out), patch("sys.stderr", err):
            if http_side_effect is not None:
                patches = _http_patches(http_side_effect)
                for p in patches:
                    p.start()
                try:
                    try:
                        rc = tool.main() or 0
                    except SystemExit as e:
                        rc = int(e.code) if e.code is not None else 0
                finally:
                    for p in reversed(patches):
                        p.stop()
            else:
                try:
                    rc = tool.main() or 0
                except SystemExit as e:
                    rc = int(e.code) if e.code is not None else 0
    finally:
        sys.argv = real_argv
    return rc, out.getvalue(), err.getvalue()


# ---------- утиліти перевірки ----------

def parse_tsv(text: str):
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return [], []
    header = lines[0].split("\t")
    rows = [dict(zip(header, ln.split("\t"))) for ln in lines[1:]]
    return header, rows


def strip_ansi(s: str) -> str:
    import re
    return re.sub(r"\x1b\[[0-9;]*m", "", s)


@pytest.fixture
def ts():
    return parse_tsv

# =====================================================================
# РОЗШИРЕННЯ ДЛЯ BATCH-ТЕСТІВ
# =====================================================================
import socket
import threading
import time
import urllib.parse
from dataclasses import dataclass, field

_REAL_SLEEP = time.sleep  # router delays must survive patching of time.sleep

MODULE_NAME = "web_agent_tool"   # ADAPT: якщо модуль інакше названо
SEARCH_CMD = "search-olx"        # ADAPT: якщо команда інакше названа


@dataclass
class OLXRouter:
    """
    Мок-сервер OLX: маршрутизує urlopen по підрядку у URL.
    Потокобезпечний (важливо для parallel-режиму).
    """
    routes: list = field(default_factory=list)
    _calls: list = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, query_sub, offers=None, *, status=200, delay=0.0,
            raw_body=None, html_fallback=None):
        """
        query_sub      — підрядок, який має бути в URL (напр. "p40")
        offers         — список офферів для JSON-відповіді
        status         — HTTP-код (200/403/429/500)
        delay          — скільки секунд «думати» перед відповіддю
        raw_body       — сире тіло (рядок/байти) замість JSON
        html_fallback  — якщо задано: HTML-сторінка, яку віддати замість
                         JSON (для тесту fallback на JSON-LD)
        """
        self.routes.append({
            "sub": query_sub,
            "offers": offers or [],
            "status": status,
            "delay": delay,
            "raw_body": raw_body,
            "html_fallback": html_fallback,
        })
        return self

    @staticmethod
    def _matches(spec, url: str) -> bool:
        parsed = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(parsed.query).get("query", [""])[0]
        if q == spec["sub"]:
            return True
        # HTML search fallback URLs look like /uk/list/q-<slug>/
        slug = spec["sub"].replace(" ", "-")
        return f"/q-{slug}/" in parsed.path

    def __call__(self, url, *a, **kw):
        with self._lock:
            self._calls.append((url, time.monotonic()))
        timeout = kw.get("timeout")

        # Pass 1: exact query / "/q-<slug>/" path match (existing behavior).
        # Pass 2 only when pass 1 matched nothing: route subs containing "/" (e.g. "/api/", "olx.ua/")
        # match as plain URL substrings.
        two_pass = not any(self._matches(sp, url) for sp in self.routes)
        for spec in self.routes:
            if self._matches(spec, url) or (two_pass and "/" in spec["sub"] and spec["sub"] in url):
                if spec["delay"]:
                    if timeout is not None and spec["delay"] > timeout:
                        raise TimeoutError("simulated timeout")
                    _REAL_SLEEP(spec["delay"])

                if spec["status"] >= 400:
                    raise urllib.error.HTTPError(
                        url, spec["status"], "mock error",
                        {"Content-Type": "application/json"}, None
                    )

                if spec["html_fallback"] is not None:
                    body = spec["html_fallback"].encode() if isinstance(
                        spec["html_fallback"], str) else spec["html_fallback"]
                    return FakeResponse(body, headers={"Content-Type": "text/html"}, url=url)

                if spec["raw_body"] is not None:
                    body = spec["raw_body"].encode() if isinstance(
                        spec["raw_body"], str) else spec["raw_body"]
                    return FakeResponse(body, headers={"Content-Type": "application/json"}, url=url)

                return FakeResponse(make_payload(spec["offers"]),
                                    headers={"Content-Type": "application/json"}, url=url)

        raise urllib.error.HTTPError(url, 404, "no mock route", {}, None)

    @property
    def calls(self):
        with self._lock:
            return list(self._calls)

    def call_count_for(self, query_sub):
        return sum(1 for url, _ in self.calls if query_sub in url)


def run_cli_stdin(tool, argv, stdin_text, http_side_effect=None):
    """Як run_cli, але підкладає stdin_text у sys.stdin."""
    out, err = io.StringIO(), io.StringIO()
    real_argv, real_stdin = sys.argv, sys.stdin
    rc = 0
    try:
        sys.argv = ["web_agent_tool.py", *argv]
        sys.stdin = io.StringIO(stdin_text)
        with patch("sys.stdout", out), patch("sys.stderr", err):
            if http_side_effect is not None:
                patches = _http_patches(http_side_effect)
                for p in patches:
                    p.start()
                try:
                    try:
                        rc = tool.main() or 0
                    except SystemExit as e:
                        rc = int(e.code) if e.code is not None else 0
                finally:
                    for p in reversed(patches):
                        p.stop()
            else:
                try:
                    rc = tool.main() or 0
                except SystemExit as e:
                    rc = int(e.code) if e.code is not None else 0
    finally:
        sys.argv, sys.stdin = real_argv, real_stdin
    return rc, out.getvalue(), err.getvalue()


def parse_json_output(text):
    """Витягує JSON-масив з виводу (може мати префікс/шум)."""
    text = text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # спробувати знайти перший '[' і останній ']'
        i, j = text.find("["), text.rfind("]")
        if i >= 0 and j > i:
            return json.loads(text[i:j + 1])
        raise