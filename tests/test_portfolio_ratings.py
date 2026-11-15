"""A portfolio's word for a contractor with no finding (the user, 15 November
2026): [MINIMAL RISK] where its last screen read every source and found
nothing, [NO FINDINGS] kept for where the information could not be gathered —
a source that failed or did not answer, or no screen on record that says.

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


def test_the_screen_keeps_what_it_could_not_read(tmp_path):
    store = Store(str(tmp_path / "s.db"), tenant_id="t")
    store.mark_entity_screened("UEI1", [])
    store.mark_entity_screened("UEI2", ["SEC filings"])
    store.mark_entity_screened("UEI3")
    got = store.screens_by_key(["UEI1", "UEI2", "UEI3", "UEI4"])
    assert {k: v["unread"] for k, v in got.items()} == {
        "UEI1": [], "UEI2": ["SEC filings"], "UEI3": None}
    assert all(v["screened_at"] for v in got.values())
    store.mark_entity_screened("UEI2", [])
    assert store.screens_by_key(["UEI2"])["UEI2"]["unread"] == [], "the last screen's word"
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
    assert {k: v["unread"] for k, v in store.screens_by_key(["UEI1", "UEI2"]).items()} == said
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
    for i, key in enumerate(["FLAGGED", "CLEAN", "PARTLY", "BEFORE", "AWARDS"]):
        s.save_contract(make_contract(award_id=f"A{i}", piid=f"P{i}", recipient_uei=key,
                                      recipient_name=f"{key} LLC"), "r1", key)
    s.save_finding(finding("FLAGGED", "medium", name="FLAGGED LLC"))
    s.mark_entity_screened("FLAGGED", [])
    s.mark_entity_screened("CLEAN", [])
    s.mark_entity_screened("PARTLY", ["SEC filings"])
    s.mark_entity_screened("BEFORE")
    return TestClient(app_module.app), s


def test_a_portfolio_row_carries_what_its_last_screen_read(site):
    c, _ = site
    keys = ["FLAGGED", "CLEAN", "PARTLY", "BEFORE", "AWARDS", "NEVER HEARD OF INC"]
    pkey = c.post("/v1/portfolio/key", headers=AUTH,
                  json={"name": "p", "companies": keys}).json()["key"]
    rows = {r["entity_key"]: r for r in
            c.post("/v1/portfolio", headers=AUTH, json={"key": pkey}).json()["companies"]}
    assert rows["FLAGGED"]["severity"] == "medium"
    assert rows["CLEAN"]["severity"] is None and rows["CLEAN"]["unread"] == []
    assert rows["PARTLY"]["unread"] == ["SEC filings"]
    assert rows["BEFORE"]["unread"] is None, "recorded before the screen said"
    assert rows["AWARDS"]["screened_here"] and rows["AWARDS"]["unread"] is None, \
        "awards on file, no screen of it"
    assert not rows["NEVER HEARD OF INC"]["screened_here"]
    assert rows["CLEAN"]["last_screened"], "a clean screen has a date too"


def test_a_whole_office_portfolio_carries_it_too(site):
    c, _ = site
    s = site[1]
    s.start_run("x", {}, run_id="r2")
    s.save_contract(award("B1", "OFFICE CLEAN", "OFF1"), "r2", "OFF1")
    s.save_contract(award("B2", "OFFICE PARTLY", "OFF2"), "r2", "OFF2")
    s.mark_entity_screened("OFF1", [])
    s.mark_entity_screened("OFF2", ["SAM.gov exclusions"])
    key = portfolio_keys.encode(portfolio_keys.from_scope(AFWERX))
    rows = {r["entity_key"]: r for r in
            c.post("/v1/portfolio", headers=AUTH, json={"key": key}).json()["companies"]}
    assert rows["OFF1"]["unread"] == [] and rows["OFF2"]["unread"] == ["SAM.gov exclusions"]


def test_the_emailed_portfolio_says_the_same():
    base = {"entity_name": "ACME LLC", "kind": "contractor", "screened_here": True}
    assert _line({**base, "severity": "medium"}) == "ACME LLC — medium"
    assert _line({**base, "unread": []}) == "ACME LLC — minimal risk"
    assert _line({**base, "unread": ["SEC filings"]}) == \
        "ACME LLC — no findings: its last screen could not read SEC filings"
    assert _line({**base, "unread": None}).startswith("ACME LLC — no findings: ")
    assert _line({**base, "screened_here": False}) == "ACME LLC — not screened on this site yet"
