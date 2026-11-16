"""16 November 2026, after AFWERX's reader found a MEDIUM flag on Boeing
Aerospace Operations in their alert email "too large and low signal to noise".

* Only items rated HIGH or CRITICAL are emailed — flags and filing updates
  alike (the user's choice); the rest stay on the site, not marked as said.
* An 8-K's Item 2.03 (a new debt) is weighed as Item 1.01 is, a reason to look:
  Boeing's routine notes were a MEDIUM flag on every Boeing subsidiary.
* An agency is found by the name its awards give it, or a nickname for it —
  "Department of the Army", "Navy" — not only the Air Force's two offices.
"""
from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient
from test_mailer import NoFirms, Post, brevo
from test_search import make_contract

from foci_screen import alerts
from foci_screen import portfolio as pf
from foci_screen.models import Contract, Document, Entity
from foci_screen.notify.mailer import Mailer
from foci_screen.risk import engine
from foci_screen.store import Store


@pytest.fixture()
def store(tmp_path):
    s = Store(str(tmp_path / "bar.db"), tenant_id="acme")
    yield s
    s.close()


def flagged(store, severity: str, key: str, name: str) -> None:
    store.create_notice(run_id="r1", entity_key=key, entity_name=name, severity=severity,
                        recipient="x@mail.mil", officer_confidence="high", subject="s",
                        body_text="b", trigger_reason="Always notify.")


def watching(store, keys):
    return store.save_alert_subscription(
        name="Watch", emails=["ko@agency.gov"], companies=keys,
        portfolio_key=pf.encode(pf.from_entity_keys("Watch", keys)))


# ------------------------------------------------------------- the email bar

def test_only_high_and_critical_flags_are_emailed(monkeypatch, store):
    post = Post(monkeypatch)
    store.start_run("DoD", {}, run_id="r1")
    flagged(store, "critical", "UEI1", "BEACON LLC")
    flagged(store, "high", "UEI2", "HARBOR LLC")
    flagged(store, "medium", "UEI3", "BOEING AEROSPACE OPERATIONS, INC.")
    flagged(store, "low", "UEI4", "QUIET LLC")
    sid = watching(store, ["UEI1", "UEI2", "UEI3", "UEI4"])

    result = alerts.run_alerts(store, NoFirms(), Mailer(brevo()))
    assert result["emails"][0]["status"] == "sent" and result["emails"][0]["items"] == 2
    [delivery] = store.alert_deliveries(sid)
    assert "BEACON LLC" in delivery["body_text"] and "HARBOR LLC" in delivery["body_text"]
    assert "BOEING" not in delivery["body_text"] and "QUIET" not in delivery["body_text"]
    assert delivery["subject"].startswith("Contract Screener [CRITICAL]: 2 flags")
    assert "Only these are emailed" in delivery["body_text"], "the email says so"
    assert len(post.calls) == 1

    # The lower ones are not said: nothing new to send, and they are still held.
    again = alerts.run_alerts(store, NoFirms(), Mailer(brevo()))
    assert again["emails"][0] == {"subscription": "Watch", "status": "nothing new",
                                  "below_bar": 2}
    held = alerts.pending_items(store, store.alert_subscription(sid), "")
    assert sorted(i["severity"] for i in held) == ["low", "medium"]
    assert len(post.calls) == 1, "nothing more was sent"


def test_a_list_with_only_lower_flags_sends_nothing(monkeypatch, store):
    post = Post(monkeypatch)
    store.start_run("DoD", {}, run_id="r1")
    flagged(store, "medium", "UEI3", "BOEING AEROSPACE OPERATIONS, INC.")
    sid = watching(store, ["UEI3"])
    result = alerts.run_alerts(store, NoFirms(), Mailer(brevo()))
    assert result["emails"][0]["status"] == "nothing new"
    assert store.alert_deliveries(sid) == [] and post.calls == []


def test_the_bar_reads_every_kind_of_item():
    assert alerts.worth_emailing({"severity": "critical"})
    assert alerts.worth_emailing({"severity": "high"})
    assert not alerts.worth_emailing({"severity": "medium"})
    assert not alerts.worth_emailing({"severity": "info"})
    # A fund named after a contractor carries an importance, not a rating.
    assert alerts.worth_emailing({"importance": 6, "headline": "x"})
    assert not alerts.worth_emailing({"importance": 5, "headline": "x"})


# ---------------------------------------------------- 8-K Item 2.03 weighed down

def eight_k(code: str) -> Document:
    return Document(source="sec_edgar", key=f"k{code}", text="Form 8-K", doc_type="8-K",
                    published="2026-08-28",
                    meta={"item_codes": [code], "company": "BOEING CO"})


def rated(code: str, *, new: bool, ip: bool) -> str:
    # An award citing a data-rights clause makes the context IP-sensitive.
    award = Contract(award_id="A1", piid="A1", recipient_name="BOEING AEROSPACE OPERATIONS",
                     ip_clause_hits=["DFARS 252.227-7013"] if ip else [])
    ctx = engine.RuleContext(entity=Entity(name="BOEING AEROSPACE OPERATIONS, INC."),
                             contracts=[award], is_new=new)
    [s] = engine.rule_edgar_8k_items(eight_k(code), ctx)
    return s.severity


def test_a_new_debt_alone_is_a_reason_to_look_not_a_flag_to_email():
    assert rated("2.03", new=False, ip=False) == "low", "it was MEDIUM"
    assert rated("2.03", new=False, ip=False) == rated("1.01", new=False, ip=False)
    # Its worst case — new, on an award with data-rights clauses — stays under
    # the bar for an email; it reached HIGH before.
    assert rated("2.03", new=True, ip=True) == "medium"
    # What the other items say is unchanged.
    assert rated("5.01", new=False, ip=False) == "medium", "a change of control"
    assert rated("2.04", new=False, ip=False) == "medium", "an accelerated debt"


# ------------------------------------------------------ agencies found by name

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
    for i, (agency, sub) in enumerate([("Department of Defense", "Department of the Army"),
                                       ("Department of Defense", "Department of the Navy"),
                                       ("Department of Defense", "Department of the Navy"),
                                       ("Department of Energy", "Department of Energy")]):
        c = make_contract(award_id=f"A{i}", piid=f"P{i}", recipient_uei=f"UEI{i}",
                          recipient_name=f"COMPANY {i} LLC")
        c.awarding_agency, c.awarding_sub_agency = agency, sub
        s.save_contract(c, "r1", f"UEI{i}")
    return TestClient(app_module.app)


AUTH = {"X-API-Key": "secret-key"}


def lookup(c, q):
    return c.get("/v1/scopes/lookup", params={"q": q}, headers=AUTH)


@pytest.mark.parametrize("typed,scope_id,contractors", [
    ("Department of the Army", "agency:Department of Defense|Department of the Army", 1),
    ("army", "agency:Department of Defense|Department of the Army", 1),
    ("Navy", "agency:Department of Defense|Department of the Navy", 2),
    ("department of the navy", "agency:Department of Defense|Department of the Navy", 2),
    ("Department of Defense", "agency:Department of Defense", 3),
    ("Department of Energy", "agency:Department of Energy", 1),
])
def test_an_agency_is_found_by_the_name_its_awards_give_it(site, typed, scope_id, contractors):
    r = lookup(site, typed)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["scope"]["id"] == scope_id and body["scope"]["kind"] == "agency"
    assert body["progress"]["contractors"] == contractors
    assert body["portfolio_key"]


@pytest.mark.parametrize("typed,scope_id", [
    ("W912DY", "offices:W912DY"), ("N00019", "offices:N00019"),
    ("FA8650", "offices:FA8650"), ("Air Force Research Laboratory", "office-name:AFRL"),
    ("AFWERX", "offices:FA2280+FA8649"),
])
def test_offices_are_found_as_before(site, typed, scope_id):
    assert lookup(site, typed).json()["scope"]["id"] == scope_id


def test_what_is_neither_says_how_to_name_one_without_favouring_a_service(site):
    r = lookup(site, "Naval Air Systems Command")      # not an agency its awards name
    assert r.status_code == 400
    said = r.json()["detail"]
    assert "W912DY" in said and "N00019" in said and "Department of the Army" in said
    assert lookup(site, "Acme Widgets").status_code == 400
