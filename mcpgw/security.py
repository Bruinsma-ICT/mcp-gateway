"""Security hardening: HTTP security headers and simple in-memory rate limiting.

The gateway runs as exactly one replica (SQLite), so in-memory rate limiting is sufficient.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Optional

from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

PORTAL_JS = """\
document.addEventListener('DOMContentLoaded', () => {
  const filter = document.getElementById('filter');
  if (filter) {
    filter.addEventListener('input', () => {
      const q = filter.value.toLowerCase();
      document.querySelectorAll('tbody tr[data-s]').forEach(r => { r.hidden = !r.dataset.s.includes(q); });
    });
  }
  document.querySelectorAll('[data-print]').forEach(b => b.addEventListener('click', () => window.print()));
  document.querySelectorAll('form[data-confirm]').forEach(form => {
    form.addEventListener('submit', e => { if (!confirm(form.dataset.confirm)) e.preventDefault(); });
  });
});
"""


def client_ip(request: Request) -> str:
    """Client IP address. Azure Container Apps appends the real client IP as the LAST
    X-Forwarded-For entry; earlier entries are supplied by the client and can be spoofed."""
    xff = request.headers.get("x-forwarded-for", "")
    last = xff.split(",")[-1].strip() if xff else ""
    return last or (request.client.host if request.client else "unknown")


class RateLimiter:
    """Sliding window of 60 seconds per key."""

    def __init__(self, window: float = 60.0, max_keys: int = 10_000):
        self.window = window
        self.max_keys = max_keys
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> deque[float]:
        q = self._hits.get(key)
        if q is None:
            if len(self._hits) >= self.max_keys:
                self._prune(now)
            q = self._hits[key] = deque()
        while q and q[0] <= now - self.window:
            q.popleft()
        return q

    def _prune(self, now: float) -> None:
        for k in [k for k, q in self._hits.items() if not q or q[-1] <= now - self.window]:
            del self._hits[k]
        if len(self._hits) >= self.max_keys:  # still full: drop the oldest half
            for k in sorted(self._hits, key=lambda k: self._hits[k][-1])[: self.max_keys // 2]:
                del self._hits[k]

    def exceeded(self, key: str, limit: int) -> bool:
        """True if `key` already reached `limit` within the window (does not record a hit)."""
        if limit <= 0:
            return False
        with self._lock:
            return len(self._recent(key, time.time())) >= limit

    def record(self, key: str) -> None:
        with self._lock:
            now = time.time()
            self._recent(key, now).append(now)

    def hit(self, key: str, limit: int) -> bool:
        """Record a hit; False if the limit is exceeded (the hit is then not recorded)."""
        if limit <= 0:
            return True
        with self._lock:
            now = time.time()
            q = self._recent(key, now)
            if len(q) >= limit:
                return False
            q.append(now)
            return True

    def retry_after(self, key: str) -> int:
        with self._lock:
            q = self._hits.get(key)
            if not q:
                return 1
            return max(1, int(q[0] + self.window - time.time()) + 1)


class SecurityHeadersMiddleware:
    """Adds security headers to every HTTP response; a strict CSP to HTML responses."""

    def __init__(self, app: ASGIApp, *, https: bool, form_action_extra: Optional[list[str]] = None,
                 style_extra: Optional[list[str]] = None, font_extra: Optional[list[str]] = None):
        self.app = app
        self.https = https
        form_action = " ".join(["'self'", *(form_action_extra or [])])
        style = " ".join(["'unsafe-inline'", *(style_extra or [])])
        font = " ".join(["'self'", "data:", *(font_extra or [])])
        self.csp = (
            f"default-src 'none'; script-src 'self'; style-src {style}; font-src {font}; img-src 'self' https: data:; "
            f"form-action {form_action}; frame-ancestors 'none'; base-uri 'none'"
        ).encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                names = {k.lower() for k, _ in headers}
                extra = [
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"no-referrer"),
                ]
                if self.https:
                    extra.append((b"strict-transport-security", b"max-age=31536000; includeSubDomains"))
                ctype = next((v for k, v in headers if k.lower() == b"content-type"), b"")
                if ctype.startswith(b"text/html"):
                    extra.append((b"content-security-policy", self.csp))
                    extra.append((b"cache-control", b"no-store"))
                headers += [(k, v) for k, v in extra if k not in names]
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_wrapper)
