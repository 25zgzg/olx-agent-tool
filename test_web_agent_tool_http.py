"""Integration tests for web_agent_tool.py against a real local HTTP server + real CLI subprocesses.

Unlike the rest of the suite these tests do NOT use the offline stubs from conftest.py:
every test talks to a real `ThreadingHTTPServer` bound to 127.0.0.1:0, and the CLI tests
spawn `sys.executable web_agent_tool.py ...` as a real child process. Nothing here ever
contacts an external host.

In-process tests cover the HTTP client seam (`fetch_url`): redirects, redirect limits and
loops, POST bodies/headers, `max_bytes`, timeouts, dropped connections, charset decoding
and retry-on-transient-status. Subprocess tests cover the CLI contract: exit codes and the
single-line JSON error object on stderr.
"""

from __future__ import annotations

import gzip
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import pytest

import web_agent_tool as wat

REPO_ROOT = Path(__file__).resolve().parent


# ---------------------------------------------------------------------------
# Local test server: routing table + per-route canned responses
# ---------------------------------------------------------------------------

class RouteSpec:
    """One canned response for one path.

    `sequence` makes a route stateful (n-th hit gets the n-th entry, the last one repeats),
    `responder` builds the response from the live request (used for echo routes), `drop`
    aborts the connection without writing a single response byte.
    """

    def __init__(
        self,
        status: int = 200,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        location: str | None = None,
        delay: float = 0.0,
        drop: bool = False,
        sequence: list[tuple[int, bytes]] | None = None,
        responder: Callable[[BaseHTTPRequestHandler], tuple[int, dict[str, str], bytes]] | None = None,
    ) -> None:
        self.status = status
        self.body = body
        self.headers = dict(headers or {})
        self.location = location
        self.delay = delay
        self.drop = drop
        self.sequence = list(sequence) if sequence else None
        self.responder = responder
        self._lock = threading.Lock()
        self.hits = 0

    def next_response(self) -> tuple[int, bytes]:
        """Record a hit (thread-safe) and return the status/body for this hit."""
        with self._lock:
            self.hits += 1
            hit = self.hits - 1
        if self.sequence:
            return self.sequence[min(hit, len(self.sequence) - 1)]
        return self.status, self.body


def make_handler(routes: dict[str, RouteSpec]) -> type[BaseHTTPRequestHandler]:
    """Build a handler class dispatching `self.path` through `routes`."""

    class _RouteHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        # Keep the pytest output clean: the server is a fixture, not the subject.
        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003 - stdlib signature
            pass

        def do_GET(self) -> None:  # noqa: N802 - stdlib signature
            self._handle()

        def do_POST(self) -> None:  # noqa: N802 - stdlib signature
            self._handle()

        def _handle(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            self.raw_body = self.rfile.read(length) if length > 0 else b""

            spec = routes.get(path)
            if spec is None:
                self._respond(404, {"Content-Type": "text/plain"}, b"not found")
                return

            status, body = spec.next_response()
            if spec.delay:
                time.sleep(spec.delay)
            if spec.drop:
                self._drop()
                return

            headers = {"Content-Type": "text/plain; charset=utf-8"}
            headers.update(spec.headers)
            if spec.location is not None:
                headers["Location"] = spec.location
            if spec.responder is not None:
                status, headers, body = spec.responder(self)
            self._respond(status, headers, body)

        def _respond(self, status: int, headers: dict[str, str], body: bytes) -> None:
            # The client may have timed out or closed first: never let that kill the thread.
            try:
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                self.close_connection = True

        def _drop(self) -> None:
            """Close the socket without sending a response (client sees RemoteDisconnected)."""
            self.close_connection = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self.connection.close()
            except OSError:
                pass
            # Nothing may be written to the dead socket from here on (handle_one_request
            # flushes wfile after the handler returns).
            self.wfile = io.BytesIO()

    return _RouteHandler


class _LocalServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that never keeps the test run waiting on handler threads."""

    daemon_threads = True
    allow_reuse_address = True
    block_on_close = False


@pytest.fixture
def start_server() -> Any:
    """Factory fixture: `start_server(routes) -> base_url`, torn down in every path."""
    servers: list[tuple[ThreadingHTTPServer, threading.Thread]] = []

    def _start(routes: dict[str, RouteSpec]) -> str:
        handler = make_handler(routes)
        last_exc: OSError | None = None
        for _ in range(3):
            try:
                srv = _LocalServer(("127.0.0.1", 0), handler)
                break
            except OSError as exc:  # pragma: no cover - binding port 0 rarely fails
                last_exc = exc
                time.sleep(0.05)
        else:  # pragma: no cover
            raise AssertionError(f"could not bind local test server: {last_exc}")

        thread = threading.Thread(
            target=srv.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="test-http-server",
            daemon=True,
        )
        thread.start()
        servers.append((srv, thread))
        return f"http://127.0.0.1:{srv.server_address[1]}"

    try:
        yield _start
    finally:
        for srv, thread in servers:
            try:
                try:
                    srv.shutdown()
                finally:
                    srv.server_close()
            finally:
                thread.join(timeout=5)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def run_cli(*args: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    """Run the real CLI in a child process (repo root as cwd, UTF-8 both ways)."""
    return subprocess.run(
        [sys.executable, "web_agent_tool.py", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
    )


def single_json_line(stderr: str) -> dict[str, Any]:
    """The CLI contract: exactly one non-empty stderr line, and it is JSON."""
    lines = [line for line in stderr.splitlines() if line.strip()]
    assert len(lines) == 1, f"expected exactly one stderr line, got {lines!r}"
    return json.loads(stderr.strip())


def hop_chain(last: int) -> dict[str, RouteSpec]:
    """`/hop/n` redirects to `/hop/n+1`; `/hop/<last>` answers 200."""
    routes: dict[str, RouteSpec] = {f"/hop/{last}": RouteSpec(body=b"end")}
    for n in range(last - 1, -1, -1):
        routes[f"/hop/{n}"] = RouteSpec(302, location=f"/hop/{n + 1}")
    return routes


def echo_request(handler: BaseHTTPRequestHandler) -> tuple[int, dict[str, str], bytes]:
    """Respond with everything the client actually sent."""
    payload = {
        "method": handler.command,
        "content_type": handler.headers.get("Content-Type"),
        "x_test": handler.headers.get("X-Test"),
        "user_agent": handler.headers.get("User-Agent"),
        "body": handler.raw_body.decode("utf-8", errors="replace"),
        "content_length": len(handler.raw_body),
    }
    return 200, {"Content-Type": "application/json"}, json.dumps(payload).encode("utf-8")


# ---------------------------------------------------------------------------
# In-process HTTP client behaviour
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("code", [301, 302, 303])
def test_redirect_301_302_303_followed(start_server, code):
    base = start_server({f"/r{code}": RouteSpec(code, location="/final"), "/final": RouteSpec(body=b"ok")})

    resp = wat.fetch_url(f"{base}/r{code}", allow_private=True, retries=0)

    assert resp.status == 200
    assert resp.final_url.endswith("/final")
    assert resp.redirects == 1
    assert resp.body == b"ok"


def test_redirect_chain_five_ok_six_too_many(start_server):
    base = start_server(hop_chain(last=7))

    ok = wat.fetch_url(f"{base}/hop/2", allow_private=True, retries=0)
    assert ok.status == 200
    assert ok.redirects == 5

    with pytest.raises(wat.ToolError) as excinfo:
        wat.fetch_url(f"{base}/hop/1", allow_private=True, retries=0)
    assert excinfo.value.code == "TOO_MANY_REDIRECTS"
    assert excinfo.value.exit_code == wat.EXIT_ERROR


def test_redirect_loop_raises(start_server):
    base = start_server({
        "/loopa": RouteSpec(302, location="/loopb"),
        "/loopb": RouteSpec(302, location="/loopa"),
    })

    with pytest.raises(wat.ToolError) as excinfo:
        wat.fetch_url(f"{base}/loopa", allow_private=True, retries=0)

    assert excinfo.value.code == "REDIRECT_LOOP"
    assert excinfo.value.exit_code == wat.EXIT_ERROR


def test_post_json_sends_body_and_headers(start_server):
    base = start_server({"/echo": RouteSpec(responder=echo_request)})
    payload = {"hello": "світ", "n": 1}
    raw = json.dumps(payload).encode("utf-8")

    resp = wat.fetch_url(
        f"{base}/echo",
        method="POST",
        data=raw,
        headers={"Content-Type": "application/json", "X-Test": "1"},
        allow_private=True,
        retries=0,
    )

    assert resp.status == 200
    echoed = json.loads(resp.body)
    assert echoed["method"] == "POST"
    assert echoed["content_type"] == "application/json"
    assert echoed["x_test"] == "1"
    assert echoed["body"] == raw.decode("utf-8")
    assert echoed["content_length"] == len(raw)
    assert echoed["user_agent"] == wat.DEFAULT_UA


def test_max_bytes_boundary(start_server):
    base = start_server({"/fifty": RouteSpec(body=b"A" * 50)})

    exact = wat.fetch_url(f"{base}/fifty", allow_private=True, retries=0, max_bytes=50)
    assert len(exact.body) == 50

    with pytest.raises(wat.ToolError) as excinfo:
        wat.fetch_url(f"{base}/fifty", allow_private=True, retries=0, max_bytes=49)
    assert excinfo.value.code == "RESPONSE_TOO_LARGE"


def test_timeout_raises_network_error(start_server):
    base = start_server({"/slow": RouteSpec(body=b"late", delay=2.5)})

    with pytest.raises(wat.ToolError) as excinfo:
        wat.fetch_url(f"{base}/slow", allow_private=True, timeout=0.25, retries=0)

    assert excinfo.value.code == "NETWORK_ERROR"


def test_dropped_connection_raises_network_error(start_server):
    base = start_server({"/drop": RouteSpec(drop=True)})

    with pytest.raises(wat.ToolError) as excinfo:
        wat.fetch_url(f"{base}/drop", allow_private=True, retries=0)

    assert excinfo.value.code == "NETWORK_ERROR"


def test_windows_1251_body_decoded(start_server):
    html_body = '<html><head><meta charset="windows-1251"></head><body>Привіт</body></html>'.encode("windows-1251")
    base = start_server({
        "/win": RouteSpec(body=html_body, headers={"Content-Type": "text/html; charset=windows-1251"}),
    })

    resp = wat.fetch_url(f"{base}/win", allow_private=True, retries=0)

    assert resp.charset == "windows-1251"
    assert "Привіт" in wat._decode_body(resp.body, resp.charset)


@pytest.mark.parametrize("status", [429, 503])
def test_retry_on_transient_status(start_server, status):
    flaky = RouteSpec(sequence=[(status, b""), (200, b"ok")])
    base = start_server({"/flaky": flaky})

    resp = wat.fetch_url(f"{base}/flaky", allow_private=True, retries=1)

    assert resp.status == 200
    assert resp.body == b"ok"
    assert flaky.hits == 2


# ---------------------------------------------------------------------------
# CLI contract: exit codes + one-line JSON on stderr
# ---------------------------------------------------------------------------

def test_cli_fetch_ok_exit_0(start_server):
    base = start_server({"/ok": RouteSpec(body=b"ok")})

    proc = run_cli("fetch", f"{base}/ok", "--allow-private", "--format", "json")

    assert proc.returncode == wat.EXIT_OK, proc.stderr
    assert proc.stderr.strip() == ""
    payload = json.loads(proc.stdout)
    assert payload["status"] == 200
    assert payload["url"].endswith("/ok")


def test_cli_fetch_404_exit_1(start_server):
    base = start_server({})  # every path falls through to the default 404

    proc = run_cli("fetch", f"{base}/missing", "--allow-private")

    assert proc.returncode == wat.EXIT_ERROR
    err = single_json_line(proc.stderr)
    assert err["error_code"] == "HTTP_404"
    assert err["http_status"] == 404


@pytest.mark.parametrize("timeout_value", ["0", "nan"])
def test_cli_invalid_timeout_exit_2(start_server, timeout_value):
    base = start_server({"/ok": RouteSpec(body=b"ok")})

    proc = run_cli("fetch", f"{base}/ok", "--allow-private", "--timeout", timeout_value)

    assert proc.returncode == wat.EXIT_BLOCKED_INPUT
    err = single_json_line(proc.stderr)
    assert err["error_code"] == "INVALID_INPUT"


def test_cli_captcha_exit_3(start_server):
    base = start_server({
        "/captcha": RouteSpec(
            403,
            body=b"<html>captcha</html>",
            headers={"Content-Type": "text/html; charset=utf-8"},
        ),
    })

    proc = run_cli("fetch", f"{base}/captcha", "--allow-private")

    assert proc.returncode == wat.EXIT_BOT_BLOCK
    err = single_json_line(proc.stderr)
    assert err["error_code"] == "BOT_BLOCKED"
    assert err["http_status"] == 403


def test_cli_follows_redirect(start_server):
    base = start_server({"/r302": RouteSpec(302, location="/final"), "/final": RouteSpec(body=b"ok")})

    proc = run_cli("fetch", f"{base}/r302", "--allow-private", "--format", "json")

    assert proc.returncode == wat.EXIT_OK, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["status"] == 200
    assert payload["url"].endswith("/final")


def test_cli_redirect_loop_exit_1(start_server):
    base = start_server({
        "/loopa": RouteSpec(302, location="/loopb"),
        "/loopb": RouteSpec(302, location="/loopa"),
    })

    proc = run_cli("fetch", f"{base}/loopa", "--allow-private")

    assert proc.returncode == wat.EXIT_ERROR
    err = single_json_line(proc.stderr)
    assert err["error_code"] == "REDIRECT_LOOP"


# ---------------------------------------------------------------------------
# Regression: decompression, BOM handling, non-http redirect schemes
# ---------------------------------------------------------------------------

def _raw_deflate(data: bytes) -> bytes:
    comp = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    return comp.compress(data) + comp.flush()


@pytest.mark.parametrize(
    "encoding,compress",
    [
        ("gzip", gzip.compress),
        ("x-gzip", gzip.compress),
        ("deflate", zlib.compress),
        ("deflate", _raw_deflate),
    ],
    ids=["gzip", "x-gzip", "deflate-zlib", "deflate-raw"],
)
def test_content_encodings_are_decompressed(start_server, encoding, compress):
    body = b"<html><head><title>Encoded Page</title></head><body><main><p>decoded body</p></main></body></html>"
    base = start_server({
        "/enc": RouteSpec(
            body=compress(body),
            headers={"Content-Type": "text/html", "Content-Encoding": encoding},
        ),
    })

    resp = wat.fetch_url(f"{base}/enc", allow_private=True, retries=0)

    assert resp.body == body
    assert resp.content_type == "text/html"


def test_gzip_page_reaches_cli_title_and_text(start_server):
    html_body = b"<html><head><title>Gzip Page</title></head><body><main><p>hello gzip</p></main></body></html>"
    base = start_server({
        "/gz": RouteSpec(
            body=gzip.compress(html_body),
            headers={"Content-Type": "text/html", "Content-Encoding": "gzip"},
        ),
    })

    proc = run_cli("fetch", f"{base}/gz", "--allow-private", "--format", "json")

    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["data"]["title"] == "Gzip Page"
    assert "hello gzip" in payload["data"]["text"]


def test_multimember_gzip_body_is_fully_decompressed(start_server):
    part1 = b"<html><main><p>" + b"first-" * 100
    part2 = b"second-" * 100 + b"</p></main></html>"
    base = start_server({
        "/multi": RouteSpec(
            body=gzip.compress(part1) + gzip.compress(part2),
            headers={"Content-Type": "text/html", "Content-Encoding": "gzip"},
        ),
    })

    resp = wat.fetch_url(f"{base}/multi", allow_private=True, retries=0)

    assert resp.body == part1 + part2


def test_content_encoding_gzip_with_chunked_token_is_decompressed(start_server):
    body = b"<html><main><p>gzip then chunked token</p></main></html>"
    base = start_server({
        "/gzchunk": RouteSpec(
            body=gzip.compress(body),
            headers={"Content-Type": "text/html", "Content-Encoding": "gzip, chunked"},
        ),
    })

    resp = wat.fetch_url(f"{base}/gzchunk", allow_private=True, retries=0)

    assert resp.body == body


def test_truncated_gzip_body_raises_tool_error(start_server):
    compressed = gzip.compress(b"<html><main><p>" + b"x" * 500 + b"</p></main></html>")[:-8]
    base = start_server({
        "/trunc": RouteSpec(
            body=compressed,
            headers={"Content-Type": "text/html", "Content-Encoding": "gzip"},
        ),
    })

    with pytest.raises(wat.ToolError) as excinfo:
        wat.fetch_url(f"{base}/trunc", allow_private=True, retries=0)

    assert excinfo.value.code == "NETWORK_ERROR"


def test_empty_gzip_body_returns_empty_response(start_server):
    base = start_server({
        "/emptygz": RouteSpec(
            body=b"",
            headers={"Content-Type": "text/plain", "Content-Encoding": "gzip"},
        ),
    })

    resp = wat.fetch_url(f"{base}/emptygz", allow_private=True, retries=0)

    assert resp.status == 200
    assert resp.body == b""


def test_gzip_bomb_hits_decompressed_max_bytes(start_server):
    bomb = gzip.compress(b"A" * 200_000)
    assert len(bomb) < 1000  # raw compressed body passes the wire cap, decompressed body must not
    base = start_server({
        "/bomb": RouteSpec(
            body=bomb,
            headers={"Content-Type": "text/plain", "Content-Encoding": "gzip"},
        ),
    })

    with pytest.raises(wat.ToolError) as excinfo:
        wat.fetch_url(f"{base}/bomb", allow_private=True, retries=0, max_bytes=1000)

    assert excinfo.value.code == "RESPONSE_TOO_LARGE"


def test_corrupt_gzip_body_raises_tool_error(start_server):
    base = start_server({
        "/badgz": RouteSpec(
            body=b"\x1f\x8b\x08\x00not really gzip data",
            headers={"Content-Type": "text/plain", "Content-Encoding": "gzip"},
        ),
    })

    with pytest.raises(wat.ToolError) as excinfo:
        wat.fetch_url(f"{base}/badgz", allow_private=True, retries=0)
    assert excinfo.value.code == "NETWORK_ERROR"

    proc = run_cli("fetch", f"{base}/badgz", "--allow-private")
    assert proc.returncode == wat.EXIT_ERROR
    err = single_json_line(proc.stderr)
    assert err["error_code"] == "NETWORK_ERROR"


@pytest.mark.parametrize(
    "location",
    ["file:///etc/passwd", "data:text/html,x", "javascript:alert(1)", "gopher://example.com/"],
)
def test_redirect_non_http_scheme_is_invalid_scheme(start_server, location):
    base = start_server({"/redir": RouteSpec(302, location=location)})

    with pytest.raises(wat.ToolError) as excinfo:
        wat.fetch_url(f"{base}/redir", allow_private=True, retries=0)

    assert excinfo.value.code == "INVALID_SCHEME"
    assert excinfo.value.exit_code == wat.EXIT_BLOCKED_INPUT


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_redirect_all_30x_codes_validate_location_scheme(start_server, code):
    base = start_server({"/r": RouteSpec(code, location="file:///etc/passwd")})

    with pytest.raises(wat.ToolError) as excinfo:
        wat.fetch_url(f"{base}/r", allow_private=True, retries=0)

    assert excinfo.value.code == "INVALID_SCHEME"
    assert excinfo.value.exit_code == wat.EXIT_BLOCKED_INPUT


def test_cli_redirect_to_file_scheme_exit_2(start_server):
    base = start_server({"/redir-file": RouteSpec(302, location="file:///etc/passwd")})

    proc = run_cli("fetch", f"{base}/redir-file", "--allow-private")

    assert proc.returncode == wat.EXIT_BLOCKED_INPUT
    err = single_json_line(proc.stderr)
    assert err["error_code"] == "INVALID_SCHEME"


def test_bom_prefixed_json_response_parsed(start_server):
    base = start_server({
        "/bom": RouteSpec(
            body=b'\xef\xbb\xbf{"a": 1}',
            headers={"Content-Type": "application/json"},
        ),
    })

    proc = run_cli("fetch", f"{base}/bom", "--allow-private", "--format", "json")

    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["data"]["type"] == "json"
    assert payload["data"]["data"] == {"a": 1}
