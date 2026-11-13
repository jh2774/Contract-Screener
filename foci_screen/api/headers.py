"""Security headers on every response the site sends.

Until November 2026 the site sent none of its own (Vercel adds HSTS). The one
that matters most is the Content-Security-Policy: the admin key is kept in the
browser's local storage, so a script that found its way into a page — a
contractor's name or a filing's text not escaped somewhere — could read it.
The policy runs only the site's own script files, and the one script written
into index.html (the theme, by its hash). Everything the pages load comes from
the site itself, so nothing else need be allowed; inline style attributes,
which the pages use throughout and which cannot run code, are.

The others: no framing anywhere (clickjacking), no guessing at content types,
no full addresses sent to other sites, and no camera, microphone or location.

/docs and /redoc, FastAPI's API pages, load their scripts from a CDN and are
left out of the policy; they get the rest.
"""
from __future__ import annotations

import base64
import hashlib
import re
from pathlib import Path

from starlette.datastructures import MutableHeaders

INDEX = Path(__file__).resolve().parent.parent / "web" / "index.html"
NO_POLICY = ("/docs", "/redoc")


def inline_script_hashes(html: str) -> list[str]:
    """CSP sources for each script written into `html`, by its SHA-256."""
    return ["'sha256-" + base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest())
            .decode() + "'" for body in re.findall(r"<script>(.*?)</script>", html, re.S)]


def policy(html: str = "") -> str:
    if not html:
        try:
            html = INDEX.read_text(encoding="utf-8")
        except OSError:
            html = ""
    scripts = " ".join(["'self'", *inline_script_hashes(html)])
    return "; ".join([
        "default-src 'self'",
        f"script-src {scripts}",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data: blob:",
        "connect-src 'self'",
        "font-src 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ])


ALWAYS = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "strict-origin-when-cross-origin"),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=()"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
)


class SecurityHeaders:
    """ASGI middleware, not Starlette's BaseHTTPMiddleware: a screen runs
    inside its request for minutes, and this only touches the response's
    first message. A header a route sets itself (a link page's stricter
    Referrer-Policy) is left as it is."""

    def __init__(self, app, csp: str | None = None):
        self.app = app
        self.csp = csp if csp is not None else policy()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        with_policy = not scope.get("path", "").startswith(NO_POLICY)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in ALWAYS:
                    headers.setdefault(name, value)
                if with_policy:
                    headers.setdefault("Content-Security-Policy", self.csp)
            await send(message)

        await self.app(scope, receive, send_with_headers)
