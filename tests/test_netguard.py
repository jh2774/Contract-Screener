"""Company-website fetches stay on the public internet (netguard.py)."""
from __future__ import annotations

import socket

import pytest
from pydantic import ValidationError

from foci_screen import netguard
from foci_screen.api.schemas import ScreenRequest


@pytest.fixture(autouse=True)
def fresh():
    netguard.clear_cache()
    yield
    netguard.clear_cache()


def resolves_to(monkeypatch, *addresses):
    def fake(host, port, *a, **kw):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in addresses]
    monkeypatch.setattr(netguard.socket, "getaddrinfo", fake)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/", "http://10.0.0.5:8080/", "http://169.254.169.254/latest/meta-data",
    "http://[::1]/", "http://[::ffff:10.0.0.1]/", "http://0.0.0.0/", "http://192.168.1.1/",
    "http://100.64.0.1/", "http://localhost:6379/", "http://metadata.google.internal/",
    "http://printer.local/", "http://intranet/", "file:///etc/passwd", "gopher://x.com/",
    "http://user:pw@example.com/",
])
def test_internal_and_odd_addresses_are_refused(url):
    assert netguard.refusal(url)


def test_a_public_name_is_allowed(monkeypatch):
    resolves_to(monkeypatch, "93.184.216.34")
    assert netguard.refusal("https://acme.com/news") == ""


def test_a_name_resolving_inside_the_network_is_refused(monkeypatch):
    resolves_to(monkeypatch, "93.184.216.34", "10.1.2.3")
    assert "10.1.2.3" in netguard.refusal("https://rebind.example.com/")


def test_a_name_that_does_not_resolve_is_refused(monkeypatch):
    def fail(*a, **kw):
        raise socket.gaierror("no such host")
    monkeypatch.setattr(netguard.socket, "getaddrinfo", fail)
    monkeypatch.setattr(netguard, "_through_proxy", lambda url: False)
    assert "does not resolve" in netguard.refusal("https://nowhere.example.com/")


def test_a_screen_request_refuses_an_internal_website():
    with pytest.raises(ValidationError, match="not a public internet"):
        ScreenRequest(agency="Department of Energy",
                      domains={"ACME": "http://169.254.169.254"})
    with pytest.raises(ValidationError):
        ScreenRequest(agency="Department of Energy", domains={"ACME": "localhost:8000"})
    ok = ScreenRequest(agency="Department of Energy", domains={"ACME": "acme.com"})
    assert ok.domains == {"ACME": "acme.com"}


class Resp:
    def __init__(self, status, url, location=""):
        self.status_code, self.url = status, url
        self.headers = {"location": location} if location else {"content-type": "text/html"}
        self.text = "" if location else "<html>" + "x" * 50 + "</html>"
        self.is_redirect = bool(location)

    def json(self):
        raise ValueError

    def close(self):
        pass


class Session:
    def __init__(self, replies):
        self.replies, self.asked, self.headers = list(replies), [], {}

    def request(self, method, url, **kw):
        self.asked.append(url)
        return self.replies.pop(0)


def client(tmp_path):
    from types import SimpleNamespace

    from foci_screen.httpclient import HttpClient
    cfg = SimpleNamespace(user_agent="t", rate_limit_qps=0, cache_dir=str(tmp_path),
                          max_retries=1, timeout=5, cache_ttl_seconds=0)
    return HttpClient(cfg)


def test_a_redirect_inside_the_network_is_not_followed(tmp_path, monkeypatch):
    resolves_to(monkeypatch, "93.184.216.34")
    http = client(tmp_path)
    http.session = Session([Resp(302, "https://acme.com/", "http://169.254.169.254/")])
    got = http.get("https://acme.com/", use_cache=False, public_only=True)
    assert got["status"] == 0 and got["error"].startswith("refused:")
    assert http.session.asked == ["https://acme.com/"]


def test_a_public_redirect_is_followed(tmp_path, monkeypatch):
    resolves_to(monkeypatch, "93.184.216.34")
    http = client(tmp_path)
    http.session = Session([Resp(301, "https://acme.com/", "https://www.acme.com/"),
                            Resp(200, "https://www.acme.com/")])
    got = http.get("https://acme.com/", use_cache=False, public_only=True)
    assert got["status"] == 200
    assert http.session.asked == ["https://acme.com/", "https://www.acme.com/"]


def test_an_internal_address_is_never_asked_for(tmp_path):
    http = client(tmp_path)
    http.session = Session([])
    got = http.get("http://10.0.0.5/", use_cache=False, public_only=True)
    assert got["status"] == 0 and http.session.asked == []
