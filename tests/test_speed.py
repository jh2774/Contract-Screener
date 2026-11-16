"""How much a page asks of the database, and what a new instance of the site
does before its first answer (November 2026).

On a hosted database every statement is a round trip. Pages that listed
contractors asked about them one at a time — 400 statements for a portfolio
of 40, 206 for an agency's page — and every new instance re-applied ~100
statements of schema. These hold the batched forms to the answers the
one-at-a-time ones gave, and the pages to a few statements each.
"""
from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient
from test_search import make_contract

from foci_screen import store as store_mod
from foci_screen.models import Entity, Finding, Signal
from foci_screen.store import Store

AUTH = {"X-API-Key": "secret-key"}


def finding(key, severity, run="r1", name=""):
    signal = Signal(rule_id="FOCI-OWN-01", category="FOCI", severity=severity, score=10.0,
                    title="t", rationale="r", evidence=f"e {key} {severity}", source="sec")
    return Finding(entity=Entity(name=name or key, uei=key), signals=[signal],
                   contracts=[], total_score=10.0, severity=severity, run_id=run)


@pytest.fixture()
def store(tmp_path):
    s = Store(str(tmp_path / "speed.db"), tenant_id="acme")
    s.start_run("DoD", {}, run_id="r1")
    for i in range(6):
        s.save_contract(make_contract(award_id=f"A{i}", piid=f"P{i}",
                                      recipient_uei=f"UEI{i % 3}",
                                      recipient_name=f"COMPANY {i % 3} LLC",
                                      award_amount=1_000_000.0 * (i + 1)), "r1", f"UEI{i % 3}")
    s.save_finding(finding("UEI0", "low"))
    s.save_finding(finding("UEI0", "high"))           # the latest stands
    s.save_finding(finding("UEI1", "medium"))
    s.set_entity_link("UEI1", status="confirmed", cik="0000123")
    s.set_entity_link("UEI2", status="auto", cik="0000456")
    yield s
    s.close()


# ------------------------------------------- the batched forms, held to the single

def test_many_at_once_answers_as_one_at_a_time_did(store):
    keys = ["UEI0", "UEI1", "UEI2", "NOBODY"]
    latest = store.latest_findings(keys)
    for key in keys:
        single = store.search_findings(entity_key=key, limit=1)
        assert latest.get(key) == (single[0] if single else None), key
        assert (store.latest_severities(keys).get(key) or {}).get("severity") == \
            (store.latest_severity(key) or {}).get("severity"), key
        totals = store.contract_totals("entity_key", key)
        batch = store.contract_totals_by_entity(keys).get(key) or \
            {"contract_count": 0, "obligated": 0.0}
        assert (batch["contract_count"], batch["obligated"]) == \
            (totals["contract_count"], totals["obligated"]), key
    assert store.latest_severities(keys)["UEI0"]["severity"] == "high"
    assert store.confirmed_ciks(keys) == {"123": "UEI1"}, "confirmed only, as before"
    assert store.confirmed_cik_by_key(keys) == {"UEI1": "123"}


def test_names_resolve_to_keys_as_one_at_a_time_did(store):
    typed = ["UEI0", "company 1 llc", "COMPANY 2 LLC", "Nobody Inc", ""]
    assert store.resolve_entity_keys(typed) == {
        t.strip().upper(): store.resolve_entity_key(t) for t in typed if t.strip()}
    assert store.resolve_entity_keys(["company 1 llc"]) == {"COMPANY 1 LLC": "UEI1"}


def test_more_keys_than_one_query_takes(store):
    keys = [f"X{i}" for i in range(1200)] + ["UEI1"]
    assert list(store.latest_findings(keys)) == ["UEI1"]
    assert list(store.contract_totals_by_entity(keys)) == ["UEI1"]


# --------------------------------------------------- the schema, once applied

def test_a_database_already_up_to_date_is_not_set_up_again(tmp_path, monkeypatch):
    path = str(tmp_path / "s.db")
    Store(path).close()
    seen: list[str] = []
    real = store_mod.open_connection

    def traced(dsn):
        conn = real(dsn)
        conn.set_trace_callback(seen.append)
        return conn
    monkeypatch.setattr(store_mod, "open_connection", traced)
    Store(path).close()
    ddl = [s for s in seen if s.lstrip().upper().startswith(("CREATE", "ALTER"))]
    assert ddl == ["CREATE TABLE IF NOT EXISTS schema_version (id INTEGER PRIMARY KEY,"
                   " fingerprint TEXT NOT NULL, applied_at TEXT NOT NULL)"], ddl

    # A new index in the code: applied at the next start, and remembered.
    monkeypatch.setattr(store_mod, "INDEXES", store_mod.INDEXES
                        + "\nCREATE INDEX IF NOT EXISTS idx_speed_test ON runs (status);")
    seen.clear()
    s = Store(path)
    assert any("idx_speed_test" in x for x in seen)
    assert s._query("SELECT name FROM sqlite_master WHERE name='idx_speed_test'")
    s.close()


def test_the_bookkeeping_table_is_not_one_copy_db_copies():
    from foci_screen import dbcopy
    assert "schema_version" not in dbcopy.TABLES


# ------------------------------------------------------------- the pages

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
    for i in range(30):
        key = f"UEI{i:03d}"
        s.save_contract(make_contract(award_id=f"A{i}", piid=f"P{i}", recipient_uei=key,
                                      recipient_name=f"COMPANY {i} LLC"), "r1", key)
        s.mark_entity_screened(key, [])   # screened here: awards alone no longer say so
        if i % 2:
            s.save_finding(finding(key, "medium", name=f"COMPANY {i} LLC"))
    counted = {"n": 0}
    real = Store._read

    def read(self, sql, params):
        counted["n"] += 1
        return real(self, sql, params)
    monkeypatch.setattr(Store, "_read", read)
    return TestClient(app_module.app), counted


def test_a_portfolio_of_thirty_takes_a_few_statements_not_three_hundred(site):
    c, counted = site
    keys = [f"UEI{i:03d}" for i in range(30)] + ["NEVER SCREENED INC"]
    pkey = c.post("/v1/portfolio/key", headers=AUTH,
                  json={"name": "p", "companies": keys}).json()["key"]
    counted["n"] = 0
    body = c.post("/v1/portfolio", headers=AUTH, json={"key": pkey}).json()
    assert counted["n"] <= 8, counted["n"]
    assert body["totals"] == {"companies": 31, "screened_here": 30,
                              "obligated": 30 * 5_000_000.0, "contracts": 30}
    assert body["severity"] == {"medium": 15}
    assert body["ratings"] == {"medium": 15, "minimal risk": 15, "not screened here": 1}
    assert sum(body["ratings"].values()) == body["totals"]["companies"], "the bars add up"


def test_an_agency_page_takes_a_few_statements(site):
    c, counted = site
    counted["n"] = 0
    body = c.get("/v1/agencies/Department%20of%20Defense", headers=AUTH).json()
    assert counted["n"] <= 8, counted["n"]
    assert sum(1 for e in body["entities"] if e["severity"] == "medium") == 15


def test_a_table_dropped_since_is_made_again_whatever_the_fingerprint(tmp_path):
    """CI's live-Postgres tests drop every table between tests and leave the
    bookkeeping; a matching fingerprint alone skipped making them again."""
    path = str(tmp_path / "s.db")
    Store(path).close()
    s = Store(path)
    with s._tx() as c:
        c.execute("DROP TABLE runs")
    s.close()
    again = Store(path)
    assert again._query("SELECT COUNT(*) AS n FROM runs") == [{"n": 0}]
    again.close()
