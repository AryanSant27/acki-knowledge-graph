"""Security layer for the local viewer.

Threat model: the server listens on 127.0.0.1 only, but any web page open in the user's browser, and
any local process, can still try to talk to it (cross-site requests, DNS rebinding). Because the
actions behind it are the human review gate, every request must prove it comes from the page this
server served to the person who launched it:

* Host must be exactly 127.0.0.1:<port> or localhost:<port> (defeats DNS rebinding).
* A per-launch random token arrives once in the URL (``/?t=...``), becomes an HttpOnly,
  SameSite=Strict cookie, and the browser is redirected to a clean URL so the token is not left in
  history or sent in a Referer.
* Every ``POST`` additionally needs an Origin that is absent or equals this server's origin (never
  ``null``) and the header ``X-Acki-CSRF``. That value is an HMAC of the launch token embedded in
  the served page; a cross-site page cannot read it (same-origin policy) and cannot send the custom
  header without a CORS preflight, which this server never grants (no CORS headers at all).
* Only GET and POST are served. Strict response headers are added to every response.
"""
from __future__ import annotations

import hashlib
import hmac
import time
from collections.abc import Callable
from urllib.parse import parse_qs

from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import cookie_parser
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

COOKIE_PREFIX = "acki_token_"  # + port: cookies ignore ports, so each viewer gets its own name
CSRF_HEADER = "x-acki-csrf"
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)


def csrf_token(token: str) -> str:
    return hmac.new(token.encode(), b"acki-viewer-csrf-v1", hashlib.sha256).hexdigest()


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8", "replace"), b.encode("utf-8", "replace"))


class IdleMonitor:
    """Tracks the last request time; ``timeout_s == 0`` never expires."""

    def __init__(self, timeout_s: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.timeout_s = timeout_s
        self._clock = clock
        self._last = clock()

    def touch(self) -> None:
        self._last = self._clock()

    def expired(self) -> bool:
        return self.timeout_s > 0 and (self._clock() - self._last) >= self.timeout_s


def _error(status: int, code: str) -> Response:
    return JSONResponse({"error": code}, status_code=status)


class SecurityMiddleware:
    def __init__(self, app: ASGIApp, *, token: str, port: int, monitor: IdleMonitor) -> None:
        self.app = app
        self.token = token
        self.csrf = csrf_token(token)
        self.monitor = monitor
        self.cookie_name = f"{COOKIE_PREFIX}{port}"
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.origins = {f"http://{h}" for h in self.hosts}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        self.monitor.touch()
        is_api = scope["path"].startswith("/api/")

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Content-Security-Policy"] = CSP
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Referrer-Policy"] = "no-referrer"
                if is_api:
                    headers["Cache-Control"] = "no-store"
            await send(message)

        refusal = self._check(scope)
        if refusal is not None:
            await refusal(scope, receive, send_with_headers)
            return
        await self.app(scope, receive, send_with_headers)

    def _check(self, scope: Scope) -> Response | None:
        headers = Headers(scope=scope)
        if headers.get("host", "") not in self.hosts:
            return _error(403, "forbidden_host")
        method = scope["method"]
        if method not in ("GET", "POST"):
            return _error(405, "method_not_allowed")
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        if method == "GET" and scope["path"] == "/" and "t" in query:
            if not _same(query["t"][0], self.token):
                return _error(403, "bad_token")
            redirect = RedirectResponse("/", status_code=303)
            redirect.set_cookie(self.cookie_name, self.token, httponly=True, samesite="strict", path="/")
            return redirect
        cookie = cookie_parser(headers.get("cookie", "")).get(self.cookie_name, "")
        if not cookie or not _same(cookie, self.token):
            return _error(401, "unauthorized")
        if method == "POST":
            origin = headers.get("origin")
            if origin is not None and origin not in self.origins:
                return _error(403, "forbidden_origin")
            if not _same(headers.get(CSRF_HEADER, ""), self.csrf):
                return _error(403, "bad_csrf")
        return None
