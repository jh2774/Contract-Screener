"""What a contractor with no finding is called (the user, 15 November 2026):
[MINIMAL RISK] where it was screened and nothing was found — its last screen
read every source, or was made before screens said, and is taken to have —
and [NO FINDINGS] kept for where the information could not be gathered: a
source that failed or did not answer, no screen ever made, or a sole
proprietor, whom the screen passes over. The same on a portfolio, in search,
on an agency's page, on the contractor's own page, on the dashboard and in a
portfolio emailed.

A clean screen saves no finding, so what it read is kept with the screen
itself (`entity_screens.unread`).
"""
from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient
from test_scopes import AFWERX, award, scope_screener
from test_search import make_contract
from test_speed import finding

from foci_screen import portfolio as portfolio_keys
from foci_screen.pipeline import _read_in_full, _unread
from foci_screen.portfolio_mail import _line
from foci_screen.store import Store

AUTH = {"X-API-Key": "secret-key"}


def test_what_a_screen_could_not_read_is_what_failed_or_went_unanswered():
    coverage = {"SEC filings": "not fully checked: SEC EDGAR did not answer",
                "SAM.gov exclusions": "not checked: it failed (KeyError)",
                "Sanctions and export lists": "checked",
                "The company's people (Form D)": "not checked: no SEC record confirmed",
                "USPTO patent liens": "not checked: the site has no USPTO key"}
    assert _unread(coverage) == ["SEC filings", "SAM.gov exclusions"]
    assert not _read_in_full(coverage)
    left_out = {k: v for k, v in coverage.items() if k not in _unread(coverage)}
    assert _unread(left_out) == [] and _read_in_full(left_out), \
        "a source left out on purpose is not one that could not be read"


def test_where_each_contractor_stands_in_one_statement(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "s.db"), tenant_id="t")
    store.start_run("x", {}, run_id="r1")
    for key in ("FULL", "PARTLY", "BEFORE", "FOUND", "AWARDS", "SOLE"):
        store.save_contract(make_contract(award_id=key, piid=key, recipient_uei=key,
                                          recipient_name=f"{key} LLC"), "r1", key)
    store.mark_entity_screened("FULL", [])
    store.mark_entity_screened("PARTLY", ["SEC filings"])
    store.mark_entity_screened("BEFORE")              # as screens before 15 Nov were kept
    store.save_finding(finding("FOUND", "low"))       # screened before screens were kept
    store.mark_entity_screened("SOLE")                # a whole office's run passing it over
    with store._tx() as c:
        c.execute("UPDATE contracts SET sole_proprietor='yes' WHERE entity_key='SOLE'")

    reads = []
    real = Store._read
    monkeypatch.setattr(Store, "_read",
                        lambda self, sql, p: reads.append(sql) or real(self, sql, p))
    got = store.screen_states(["FULL", "PARTLY", "BEFORE", "FOUND", "AWARDS", "SOLE"])
    assert len(reads) == 1
    assert {k: (v["screened"], v["sole_proprietor"], v["unread"]) for k, v in got.items()} == {
        "FULL": (True, False, []), "PARTLY": (True, False, ["SEC filings"]),
        "BEFORE": (True, False, []), "FOUND": (True, False, []),
        "AWARDS": (False, False, []), "SOLE": (True, True, [])}
    assert got["FULL"]["screened_at"] and got["FOUND"]["screened_at"] is None
    store.close()


def test_a_whole_office_run_records_what_each_screen_read(tmp_path):
    from foci_screen.pipeline import ScreenOptions
    pages = {("FA8649", 0): [award("A1", "ACME", "UEI1", amount=900.0),
                             award("A2", "BETA", "UEI2", amount=500.0)]}
    screener, store, _ = scope_screener(tmp_path, pages)
    said = {"UEI1": [], "UEI2": ["Sanctions and export lists"]}

    def screen(entity, *a, **kw):
        screener._last_unread = (entity.key(), said[entity.key()])
    screener._screen_entity = screen
    screener.run(ScreenOptions(scope=AFWERX.id, months_back=1, max_entities=2,
                               time_budget=600))
    states = store.screen_states(["UEI1", "UEI2"])
    assert {k: v["unread"] for k, v in states.items()} == said
    store.close()


@pytest.fixture()
def site(tmp_path, monkeypatch):
    for k, v in {"FOCI_API_KEYS": "acme:secret-key", "FOCI_DB": str(tmp_path / "site.db"),
                 "FOCI_CACHE": str(tmp_path / "cache"), "FOCI_OUT": str(tmp_path / "out")
                 }.items():
        monkeypatch.setenv(k, v)
    for k in ("DATABASE_URL", "REDIS_URL"):
        monkeypatch.delenv(k, raising=False)
    from foci_screen.api import app as app_module
    importlib.reload(app_module)
    s = app_module.store_for("acme")
    s.start_run("DoD", {}, run_id="r1")
    for i, key in enumerate(["FLAGGED", "CLEAN", "PARTLY", "BEFORE", "AWARDS", "SOLE"]):
        s.save_contract(make_contract(award_id=f"A{i}", piid=f"P{i}", recipient_uei=key,
                                      recipient_name=f"{key} LLC"), "r1", key)
    s.save_finding(finding("FLAGGED", "medium", name="FLAGGED LLC"))
    s.mark_entity_screened("FLAGGED", [])
    s.mark_entity_screened("CLEAN", [])
    s.mark_entity_screened("PARTLY", ["SEC filings"])
    s.mark_entity_screened("BEFORE")
    s.mark_entity_screened("SOLE")
    with s._tx() as c:
        c.execute("UPDATE contracts SET sole_proprietor='yes' WHERE entity_key='SOLE'")
    return TestClient(app_module.app), s, app_module


def rated(rows, key="entity_key"):
    """{key: what the page will call it}, as app.js ratingTag decides."""
    return {r[key]: r.get("severity") or r["rating"] for r in rows}


EXPECTED = {"FLAGGED": "medium", "CLEAN": "minimal risk", "PARTLY": "no findings",
            "BEFORE": "minimal risk", "AWARDS": "not screened here", "SOLE": "no findings"}
COUNTS = {"medium": 1, "minimal risk": 2, "no findings": 2, "not screened here": 1}


def test_a_portfolio_calls_each_what_it_is(site):
    c, _, app_module = site
    keys = [*EXPECTED, "NEVER HEARD OF INC"]
    pkey = c.post("/v1/portfolio/key", headers=AUTH,
                  json={"name": "p", "companies": keys}).json()["key"]
    body = c.post("/v1/portfolio", headers=AUTH, json={"key": pkey}).json()
    rows = body["companies"]
    by_key = {r["entity_key"]: r for r in rows}
    assert rated([r for r in rows if r["entity_key"] in EXPECTED]) == EXPECTED
    assert by_key["PARTLY"]["unread"] == ["SEC filings"]
    assert by_key["AWARDS"]["not_screened"] == app_module.NOT_SCREENED
    assert not by_key["AWARDS"]["screened_here"], "awards on file are not a screen"
    assert by_key["SOLE"]["not_screened"] == app_module.SOLE_PROPRIETOR
    assert not by_key["NEVER HEARD OF INC"]["screened_here"]
    assert by_key["CLEAN"]["last_screened"], "a clean screen has a date too"
    # The chart, the "Screened here" figure and the rows say the same thing.
    assert body["ratings"] == {**COUNTS, "not screened here": 2}
    assert sum(body["ratings"].values()) == body["totals"]["companies"] == 7
    assert body["totals"]["screened_here"] == 5 == sum(
        1 for r in rows if r["screened_here"])


def test_a_whole_office_portfolio_calls_them_the_same(site):
    c, s, _ = site
    s.start_run("x", {}, run_id="r2")
    s.save_contract(award("B1", "OFFICE CLEAN", "OFF1"), "r2", "OFF1")
    s.save_contract(award("B2", "OFFICE PARTLY", "OFF2"), "r2", "OFF2")
    s.mark_entity_screened("OFF1")
    s.mark_entity_screened("OFF2", ["SAM.gov exclusions"])
    s.save_contract(award("B3", "OFFICE UNSCREENED", "OFF3"), "r2", "OFF3")
    s.save_contract(award("B4", "OFFICE RETIRED", "OFF4"), "r2", "OFF4")
    s.save_finding(finding("OFF4", "low", run="r2"))      # as the 484 of 4 November
    s.supersede_findings("OFF4")
    s.save_contract(award("B5", "OFFICE FLAGGED", "OFF5"), "r2", "OFF5")
    s.save_finding(finding("OFF5", "high", run="r2"))
    key = portfolio_keys.encode(portfolio_keys.from_scope(AFWERX))
    body = c.post("/v1/portfolio", headers=AUTH, json={"key": key}).json()
    assert rated(body["companies"]) == {
        "OFF1": "minimal risk", "OFF2": "no findings", "OFF3": "not screened here",
        "OFF4": "minimal risk", "OFF5": "high"}
    # The chart counts what the rows say — not findings that no longer stand.
    assert body["severity"] == {"high": 1}
    assert body["ratings"] == {"high": 1, "minimal risk": 2, "no findings": 1,
                               "not screened here": 1}
    assert body["totals"]["companies"] == 5 and body["totals"]["screened_here"] == 4
    assert [r["screened_here"] for r in body["companies"]].count(False) == 1


def test_search_an_agency_and_the_contractors_page_call_them_the_same(site):
    c, _, _ = site
    found = c.get("/v1/search", params={"q": "llc", "kind": "entity", "limit": 20},
                  headers=AUTH).json()["entities"]
    assert rated(found) == EXPECTED
    agency = c.get("/v1/agencies/Department%20of%20Defense", headers=AUTH).json()["entities"]
    assert rated(agency) == EXPECTED
    # The overview counts every contractor by the same words.
    overview = c.get("/v1/overview", headers=AUTH).json()
    assert overview["ratings"] == COUNTS
    assert sum(overview["ratings"].values()) == overview["totals"]["entities"]
    for key, word in EXPECTED.items():
        page = c.get(f"/v1/entities/{key}", headers=AUTH).json()
        if page["latest_finding"]:
            assert page["rating"] is None and word == "medium"
        else:
            assert rated([{**page["rating"], "entity_key": key}])[key] == word, key


def test_the_emailed_portfolio_says_the_same():
    base = {"entity_name": "ACME LLC", "kind": "contractor", "screened_here": True,
            "unread": [], "not_screened": ""}
    assert _line({**base, "severity": "medium"}) == "ACME LLC — medium"
    assert _line(base) == "ACME LLC — minimal risk"
    assert _line({**base, "unread": ["SEC filings"]}) == \
        "ACME LLC — no findings: its last screen could not read SEC filings"
    assert _line({**base, "not_screened": "Not screened yet: nothing read."}) == \
        "ACME LLC — no findings. Not screened yet: nothing read."
    assert _line({"entity_name": "ACME LLC", "screened_here": True}) == \
        "ACME LLC — no findings", "a row that does not say is not called minimal risk"
    assert _line({**base, "screened_here": False}) == "ACME LLC — not screened on this site yet"


def test_the_emailed_summary_counts_what_its_lines_say():
    from foci_screen.portfolio_mail import compose
    view = {"name": "P", "totals": {"companies": 4}, "severity": {"medium": 1},
            "ratings": {"medium": 1, "minimal risk": 2, "not screened here": 1},
            "companies": []}
    _, text, _ = compose(view, "KEY", "https://site.example")
    assert "Latest rating: 1 medium, 2 minimal risk." in text
    older = {**view, "ratings": None}
    assert "Latest rating: 1 medium." in compose(older, "KEY", "https://site.example")[1]
