"""What someone with no account and no key is shown of a public site's own
workspace (16 November 2026).

A visitor shares the site's workspace, and found its owner's watchlists — the
AFWERX watch among them — and the notices drafted for its reviewers, on pages
that read as their own. A first visit now finds both pages empty: the
watchlists a visitor sees are the ones their own browser made and kept the
ids of, and notices are for accounts and the admin key.

What must not change: the admin key and accounts see their workspace as
before; a site that is not public is untouched; and a visitor can still make
a watchlist, see it, run it, pause it and resume it.
"""
from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient
from test_mailer import Post
from test_notice_delivery import _notice
from test_open_signup import ENV, WEB, signup

ADMIN = {"Authorization": "Bearer admin-key"}
NEW = {"name": "Navy primes", "screen": {"agency": "Department of Defense"}}


@pytest.fixture()
def site(tmp_path, monkeypatch):
    def make(**env):
        base = {"FOCI_API_KEYS": "default:admin-key", "FOCI_DB": str(tmp_path / "v.db"),
                "FOCI_CACHE": str(tmp_path / "cache"), "FOCI_OUT": str(tmp_path / "out"),
                "FOCI_PUBLIC": "true", "FOCI_SCREEN_TIMES": "any"}
        for name in (*ENV, "FOCI_PUBLIC"):
            monkeypatch.delenv(name, raising=False)
        for k, v in {**base, **env}.items():
            monkeypatch.setenv(k, v)
        from foci_screen.api import app as app_module
        importlib.reload(app_module)
        monkeypatch.setattr(app_module.queue, "enqueue", lambda *a, **kw: None)
        return TestClient(app_module.app), app_module
    return make


def owners(c):
    """The site owner's own watchlist and notice, made with the admin key."""
    made = c.post("/v1/watchlists", headers=ADMIN,
                  json={"name": "AFWERX: every contractor",
                        "screen": {"agency": "AFWERX"}}).json()["watchlist_id"]
    return made


def test_a_first_visit_finds_no_watchlists_and_no_notices(site):
    c, app_module = site()
    theirs = owners(c)
    notice = _notice(app_module.store_for("default"))

    lists = c.get("/v1/watchlists").json()
    assert lists == {"watchlists": [], "visitor": True}
    notices = c.get("/v1/notices").json()
    assert notices["notices"] == [] and notices["visitor"] is True
    assert notices["can_decide"] is False
    assert c.get("/v1/notices?status=pending&limit=200").json()["notices"] == [], "the badge"
    assert c.get(f"/v1/notices/{notice}").status_code == 404
    assert c.get(f"/v1/notices/{notice}.eml").status_code == 404
    assert c.get("/v1/overview").json()["totals"]["notices_pending"] == 0
    # Guessing does not open it: only an id the browser was given.
    assert c.get("/v1/watchlists?mine=nonsense,,%20,abc").json()["watchlists"] == []
    assert [w["watchlist_id"] for w in
            c.get(f"/v1/watchlists?mine={theirs}").json()["watchlists"]] == [theirs], \
        "an id in hand is the way in, as a portfolio's key is"


def test_the_admin_key_sees_the_workspace_as_before(site):
    c, app_module = site()
    theirs = owners(c)
    notice = _notice(app_module.store_for("default"))

    lists = c.get("/v1/watchlists", headers=ADMIN).json()
    assert [w["watchlist_id"] for w in lists["watchlists"]] == [theirs]
    assert lists["visitor"] is False
    assert [w["watchlist_id"] for w in c.get(
        "/v1/watchlists?mine=ffffffffffff", headers=ADMIN).json()["watchlists"]] == [theirs], \
        "`mine` narrows nothing for someone the site knows"
    notices = c.get("/v1/notices", headers=ADMIN).json()
    assert [n["notice_id"] for n in notices["notices"]] == [notice]
    assert notices["can_decide"] is True and notices["visitor"] is False
    assert c.get(f"/v1/notices/{notice}", headers=ADMIN).json()["notice_id"] == notice
    assert c.get(f"/v1/notices/{notice}.eml", headers=ADMIN).status_code == 200
    assert c.get("/v1/overview", headers=ADMIN).json()["totals"]["notices_pending"] == 1


def test_a_visitor_keeps_the_watchlists_their_browser_made(site):
    c, _ = site()
    owners(c)
    made = c.post("/v1/watchlists", json=NEW)
    assert made.status_code == 201
    mine = made.json()["watchlist_id"]

    shown = c.get(f"/v1/watchlists?mine={mine}").json()["watchlists"]
    assert [(w["watchlist_id"], w["name"]) for w in shown] == [(mine, "Navy primes")]
    assert shown[0]["policy"] and shown[0]["params"]["agency"] == "Department of Defense"
    # And can still use it, as before.
    assert c.post(f"/v1/watchlists/{mine}/run").status_code == 202
    assert c.delete(f"/v1/watchlists/{mine}").json()["active"] is False
    assert c.post(f"/v1/watchlists/{mine}/resume").json()["active"] is True
    assert c.get("/v1/watchlists").json()["watchlists"] == [], "another browser: none"


def test_an_account_sees_its_own_workspace_as_before(site, monkeypatch):
    Post(monkeypatch)
    c, app_module = site()
    owners(c)
    _notice(app_module.store_for("default"))
    account = signup(c).json()["account"]
    mine = c.post("/v1/watchlists", headers=WEB, json=NEW).json()["watchlist_id"]
    notice = _notice(app_module.store_for(account["workspace"]))

    lists = c.get("/v1/watchlists").json()
    assert [w["watchlist_id"] for w in lists["watchlists"]] == [mine], "its own, not the site's"
    assert lists["visitor"] is False
    notices = c.get("/v1/notices").json()
    assert [n["notice_id"] for n in notices["notices"]] == [notice]
    assert notices["visitor"] is False and notices["can_decide"] is True
    assert c.get(f"/v1/notices/{notice}").status_code == 200
    assert c.get("/v1/overview").json()["totals"]["notices_pending"] == 1


def test_a_site_that_is_not_public_is_untouched(site):
    c, app_module = site(FOCI_PUBLIC="false")
    theirs = owners(c)
    notice = _notice(app_module.store_for("default"))
    assert c.get("/v1/watchlists").status_code in (401, 403), "no key, no entry, as before"
    lists = c.get("/v1/watchlists", headers=ADMIN).json()
    assert [w["watchlist_id"] for w in lists["watchlists"]] == [theirs]
    assert lists["visitor"] is False
    assert [n["notice_id"] for n in
            c.get("/v1/notices", headers=ADMIN).json()["notices"]] == [notice]
