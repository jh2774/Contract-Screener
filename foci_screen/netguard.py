"""Keeps fetches of company websites on the public internet.

A screen request may name the website for a contractor (`ScreenRequest.domains`),
and on a public site anyone may start a screen. Without a check, that website
could be `http://10.0.0.5:8080` or a cloud metadata address, and the server
would fetch it and store what came back as a document anyone can read.

So every address a company-website fetch touches must resolve only to public
addresses (`ipaddress.is_global`): the first URL, each redirect (see
`HttpClient.request(public_only=True)`), and in the headless browser every
request the page makes.

Two cheap layers sit around one real one:
  * `refusal_for_domain` rejects an obviously internal domain when the screen
    is asked for, so the person asking gets told why (422).
  * `refusal` resolves the host and checks each address. It runs right
    before each request.

What this does not close: a host whose DNS answer changes between this check
and the connection (DNS rebinding). Closing that needs the connection pinned
to the address that was checked. The check here still stops the plain cases:
an internal address typed in, and a public site redirecting to an internal one.
"""
from __future__ import annotations

import ipaddress
import socket
import threading
import time
from urllib.parse import urlparse

import requests

SCHEMES = ("http", "https")
# Names that mean "this machine" or "this network" whatever DNS says.
INTERNAL_NAMES = ("localhost", "localhost.localdomain", "metadata",
                  "metadata.google.internal")
INTERNAL_SUFFIXES = (".localhost", ".local", ".internal", ".localdomain",
                     ".home.arpa", ".lan", ".intranet", ".corp")

_CACHE_SECONDS = 300
_cache: dict[tuple[str, int], tuple[float, str]] = {}
_cache_lock = threading.Lock()


def _public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def _ip_literal(host: str):
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None


def _internal_name(host: str) -> bool:
    host = host.rstrip(".").lower()
    return host in INTERNAL_NAMES or host.endswith(INTERNAL_SUFFIXES) or "." not in host


def _static_refusal(url: str) -> tuple[str, str, int]:
    """(reason, host, port) from the URL alone, without DNS."""
    try:
        parts = urlparse(url)
        port = parts.port
    except ValueError:
        return "not a valid address", "", 0
    if parts.scheme.lower() not in SCHEMES:
        return f"only http and https addresses are fetched, not {parts.scheme or 'none'}", "", 0
    if parts.username or parts.password:
        return "addresses with a user name or password in them are not fetched", "", 0
    host = (parts.hostname or "").lower()
    if not host:
        return "the address has no host", "", 0
    port = port or (443 if parts.scheme.lower() == "https" else 80)
    literal = _ip_literal(host)
    if literal is not None:
        if not _public_ip(literal):
            return f"{host} is not a public internet address", host, port
        return "", host, port
    if _internal_name(host):
        return f"{host} is not a public internet host", host, port
    return "", host, port


def _through_proxy(url: str) -> bool:
    """Whether the request goes through a proxy configured in the environment.
    Behind one, this machine may be unable to resolve outside names at all.
    The proxy resolves them instead."""
    try:
        return bool(requests.utils.get_environ_proxies(url))
    except Exception:  # noqa: BLE001
        return False


def _resolve_refusal(host: str, port: int, url: str) -> str:
    key = (host, port)
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < _CACHE_SECONDS:
            return hit[1]
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        addresses = {info[4][0] for info in infos}
        bad = sorted(a for a in addresses
                     if (ip := _ip_literal(a.split("%", 1)[0])) is None or not _public_ip(ip))
        reason = (f"{host} resolves to {bad[0]}, which is not a public internet address"
                  if bad else "" if addresses else f"{host} does not resolve")
    except (socket.gaierror, UnicodeError, OSError):
        reason = "" if _through_proxy(url) else f"{host} does not resolve"
    with _cache_lock:
        _cache[key] = (now, reason)
    return reason


def refusal(url: str) -> str:
    """Why `url` must not be fetched, or "" when it may be.

    Resolves the host. A name that resolves to any address that is not public
    is refused, so a name with both a public and an internal address cannot be
    used to reach the internal one.
    """
    reason, host, port = _static_refusal(url)
    if reason or _ip_literal(host) is not None:
        return reason
    return _resolve_refusal(host, port, url)


def refusal_for_domain(domain: str) -> str:
    """The cheap check for a website given in a screen request: no DNS, so a
    request is not slowed down or failed by a lookup. `refusal` still runs
    before anything is fetched."""
    domain = (domain or "").strip()
    if not domain:
        return ""
    url = domain if "://" in domain else f"https://{domain}"
    return _static_refusal(url)[0]


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()
