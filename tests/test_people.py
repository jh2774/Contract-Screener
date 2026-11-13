"""The company's people (people.py): who a contractor's Form D names, the
country of each address in two tiers, and individuals on the U.S. lists with
the same name and country. Flags name no one; who it is is for signed-in
accounts; and none of it reaches a notice or an email yet."""
from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from foci_screen import people
from foci_screen.connectors.screening_lists import PersonEntry
from foci_screen.models import Entity, Finding, Signal
from foci_screen.risk import engine
from foci_screen.store import Store

CIK = "1234567"


def person(name, place, code="", roles=("Director",), title=""):
    return {"name": name, "roles": list(roles), "title": title, "place": place,
            "outside_us": bool(code) and code not in ("TX", "CA"), "place_code": code}


def snapshot(*filings):
    return {"cik": CIK, "name": "ACME DYNAMICS INC", "filings": [
        {"accession": acc, "form": "D", "filed": filed, "read_ok": True,
         "related_persons": list(persons)} for acc, filed, persons in filings]}


NEWEST = snapshot(
    ("0001-26-000002", "2026-09-03", [
        person("Wei Ming Zhang", "Shenzhen, CHINA", "F4", title="Chief Technology Officer"),
        person("Jane Roe", "Austin, TEXAS", "TX", roles=("Executive Officer",)),
        person("Omar Haddad", "Dubai, UNITED ARAB EMIRATES", "C0"),
        person("Ivan Petrov", "Moscow, IDAHO"),                # an old filing: no code kept
    ]),
    ("0001-25-000001", "2025-03-01", [person("Old Director", "Beijing, CHINA", "F4")]),
)


# ------------------------------------------------------------------ places

@pytest.mark.parametrize("place,code", [
    ("Shenzhen, CHINA", "F4"), ("Pyongyang, KOREA, DEMOCRATIC PEOPLE'S REPUBLIC OF", "M4"),
    ("Road Town, VIRGIN ISLANDS, BRITISH", "D8"), ("Austin, TEXAS", "TX"),
    ("Moscow, IDAHO", "ID"), ("Kowloon, HONG KONG", "K3"),
])
def test_a_place_written_out_is_read_back_to_its_code(place, code):
    """Filings read before the code was kept have only the words."""
    assert people.place_code({"place": place}) == code


@pytest.mark.parametrize("code,expected", [
    ("F4", "statutory"), ("K3", "statutory"), ("N5", "statutory"), ("1Z", "statutory"),
    ("M4", "statutory"), ("G3", "statutory"), ("X5", "statutory"), ("K9", "statutory"),
    ("C0", "lower"), ("D8", "lower"), ("E9", "lower"), ("1F", "lower"), ("V9", "lower"),
    ("TX", ""), ("ID", ""), ("2M", ""), ("", ""),
])
def test_the_two_tiers(code, expected):
    """Statutory: the foreign adversaries of 15 CFR 791.4, China with Hong Kong
    and Macau. Lower: sanctioned alongside, a diversion route, shell havens."""
    assert people.tier(code)[0] == expected


def test_each_person_once_as_last_filed_and_whether_still_named():
    found = {p["name"]: p for p in people.key_people(NEWEST)}
    assert found["Wei Ming Zhang"]["role"] == "Chief Technology Officer"
    assert found["Wei Ming Zhang"]["tier"] == "statutory" and found["Wei Ming Zhang"]["current"]
    assert found["Ivan Petrov"]["tier"] == "", "Moscow, Idaho is not Russia"
    assert found["Old Director"]["current"] is False
    assert people.city_of(found["Wei Ming Zhang"]) == "Shenzhen"


# ------------------------------------------------------------------ names

@pytest.mark.parametrize("a,b,same", [
    ("Wei Zhang", "ZHANG, Wei", True),               # family name first, as lists write it
    ("Wei Ming Zhang", "ZHANG, Wei", True),          # a middle name on one side only
    ("John A. Smith", "SMITH, John Andrew", True),   # an initial
    ("Wei Ming Zhang", "ZHANG, Wei Jun", False),     # different middle names
    ("Wei Zhang", "Wei Zhao", False),
    ("Zhang", "ZHANG, Wei", False),                  # one word is not enough
    ("Dr. Jane Roe Jr.", "ROE, Jane", True),
])
def test_a_name_is_the_same_name_not_one_like_it(a, b, same):
    assert people.same_name(a, b) is same


def lists_of(*entries):
    return SimpleNamespace(people=lambda: list(entries), screen=lambda *a, **k: [],
                           available=True, complete=True)


SDN_ZHANG = PersonEntry(entry_id="p1", name="ZHANG, Wei", list_name="Commerce Entity List",
                        source="Entity List", addresses="1 Road, Shenzhen, CN",
                        dates_of_birth="1970-01-01")
RU_ZHANG = PersonEntry(entry_id="p2", name="ZHANG, Wei", list_name="Treasury SDN list",
                       source="SDN", addresses="Moscow, RU")
DPL_ROE = PersonEntry(entry_id="p3", name="ROE, Jane", list_name="Commerce Denied Persons List",
                      source="DPL", addresses="12 Main St, Houston, TX, 77002, US")


def test_a_list_match_needs_the_same_country_too():
    found = {p["name"]: p for p in people.ties(NEWEST, lists_of(SDN_ZHANG, RU_ZHANG, DPL_ROE))}
    zhang = found["Wei Ming Zhang"]
    assert [m["entry_id"] for m in zhang["listed"]] == ["p1"], "China, as on the Form D"
    assert [m["entry_id"] for m in zhang["same_name_only"]] == ["p2"], "Russia: another person"
    assert zhang["same_name_only"][0]["countries"] == ["Russia"]
    roe = found["Jane Roe"]
    assert [m["entry_id"] for m in roe["listed"]] == ["p3"], "Texas, and Texas"


def test_in_the_united_states_the_state_must_agree_as_well():
    florida = PersonEntry(entry_id="p4", name="ROE, Jane", list_name="DPL", source="DPL",
                          addresses="1 Ocean Dr, Miami, FL, 33139, US")
    [roe] = [p for p in people.ties(NEWEST, lists_of(florida)) if p["name"] == "Jane Roe"]
    assert roe["listed"] == [] and [m["entry_id"] for m in roe["same_name_only"]] == ["p4"]


def test_the_documents_name_no_one():
    docs = people.documents(NEWEST, CIK, lists_of(SDN_ZHANG))
    names = ("Zhang", "Wei", "Roe", "Haddad", "Petrov", "Old Director")
    for d in docs:
        for n in names:
            assert n not in d.text and n not in d.title and n not in d.key, (n, d.key)
    kinds = sorted((d.meta["tie"], d.meta.get("tier", "")) for d in docs)
    assert kinds == [("listed", ""), ("place", "lower"), ("place", "statutory")]
    place = next(d for d in docs if d.meta.get("tier") == "statutory")
    assert "Chief Technology Officer whose address is in Shenzhen, China" in place.text
    assert all("2025" not in d.text for d in docs), "only the newest Form D's people"


# ------------------------------------------------------------------ the flags

def flags(docs, is_new=True):
    from foci_screen.models import Change
    pairs = [(d, Change(document_key=d.key, source=d.source, kind="new" if is_new
                        else "unchanged")) for d in docs]
    return engine.evaluate_documents(pairs, Entity(name="ACME DYNAMICS INC"), [])


def test_the_flags_and_their_ratings():
    found = {s.rule_id: s for s in flags(people.documents(NEWEST, CIK, lists_of(SDN_ZHANG)))}
    assert set(found) == {"PERSON-PLACE-01", "PERSON-PLACE-02", "PERSON-LIST-01"}, \
        "and no 'China named in a document' besides"
    assert (found["PERSON-PLACE-01"].severity, found["PERSON-PLACE-01"].category) == \
        ("medium", "PEOPLE")
    assert "foreign adversary of the United States under 15 CFR 791.4" in \
        found["PERSON-PLACE-01"].summary
    assert "not their citizenship" in found["PERSON-PLACE-01"].rationale
    assert found["PERSON-PLACE-02"].severity == "low"
    assert found["PERSON-LIST-01"].severity == "high"
    assert "date of birth" in found["PERSON-LIST-01"].rationale


def test_a_first_screen_keeps_the_ratings():
    signals = engine.as_baseline(flags(people.documents(NEWEST, CIK)))
    assert {s.rule_id: s.severity for s in signals} == {"PERSON-PLACE-01": "medium",
                                                        "PERSON-PLACE-02": "low"}


# ------------------------------------------------------- on the site only

def test_no_notice_is_drafted_from_them():
    from foci_screen import jobs
    from foci_screen import policy as pol
    people_flag = Signal(rule_id="PERSON-PLACE-01", category="PEOPLE", severity="medium",
                         score=16.0, title="t", rationale="r", evidence="e", source="people")
    low = Signal(rule_id="EDGAR-8K-1.01", category="FOCI", severity="low", score=4.0,
                 title="t", rationale="r", evidence="e2", source="sec_edgar")
    finding = Finding(entity=Entity(name="ACME DYNAMICS INC"), signals=[people_flag, low],
                      contracts=[], total_score=18.4, severity="high", run_id="r")
    told = jobs.for_notice(finding)
    assert [s.rule_id for s in told.signals] == ["EDGAR-8K-1.01"] and told.severity == "low"
    decision = pol.decide_notice("high", [people_flag], pol.ScreeningPolicy(), set())
    assert decision.raise_notice is False
    assert pol.filter_signals([people_flag], pol.ScreeningPolicy(categories=["FOCI"])) == \
        [people_flag], "always screened, whatever the categories"


def test_nor_are_they_in_an_email():
    from foci_screen.notify import flags as flag_text
    finding = {"signals": [
        {"rule_id": "PERSON-LIST-01", "category": "PEOPLE", "severity": "high", "score": 32,
         "title": "A director has the same name", "source": "people", "evidence": "x"},
        {"rule_id": "EXCL-SAM-01", "category": "EXCLUSION", "severity": "high", "score": 20,
         "title": "Contractor is excluded", "source": "sam_exclusions", "evidence": "y"}]}
    parts = flag_text.notice_parts({"entity_name": "ACME"}, finding, {}, "https://x")
    assert "same name" not in str(parts) and "excluded" in str(parts)


# ------------------------------------------------------------- the screen

def test_the_screen_reads_them_from_the_form_d_on_record(tmp_path):
    from test_screening_quality import bare_screener

    from foci_screen.pipeline import ScreenOptions
    store = Store(str(tmp_path / "p.db"), tenant_id="default")
    screener = bare_screener(lists=lists_of(SDN_ZHANG))
    screener.store = store
    entity = Entity(name="ACME DYNAMICS INC", uei="UEI1")
    coverage: dict = {}
    screener._gather(entity, ScreenOptions(agency="x", skip_web=True), lambda m: None, coverage)
    assert coverage["The company's people (Form D)"].startswith("not checked: no SEC record")

    store.set_entity_link("UEI1", status="confirmed", cik=CIK)
    store.save_formd_snapshot(CIK, NEWEST, "2026-09-03")
    coverage = {}
    docs = screener._gather(entity, ScreenOptions(agency="x", skip_web=True), lambda m: None,
                            coverage)
    assert coverage["The company's people (Form D)"] == "checked"
    assert {d.meta["tie"] for d in docs if d.source == "people"} == {"place", "listed"}
    kept = store.person_matches("UEI1")
    [zhang] = [m for m in kept.values() if m["name"] == "Wei Ming Zhang"]
    assert zhang["listed"][0]["entry_id"] == "p1"
    store.close()


# ---------------------------------------------------------------- who sees

@pytest.fixture()
def site(tmp_path, monkeypatch):
    for name in ("DATABASE_URL", "REDIS_URL", "CRON_SECRET"):
        monkeypatch.delenv(name, raising=False)
    for k, v in {"FOCI_API_KEYS": "default:admin-key", "FOCI_DB": str(tmp_path / "w.db"),
                 "FOCI_CACHE": str(tmp_path / "cache"), "FOCI_OUT": str(tmp_path / "out"),
                 "FOCI_PUBLIC": "true"}.items():
        monkeypatch.setenv(k, v)
    from foci_screen.api import app as app_module
    importlib.reload(app_module)
    store = app_module.store_for("default")
    store.set_entity_link("UEI1", status="confirmed", cik=CIK)
    store.save_formd_snapshot(CIK, NEWEST, "2026-09-03")
    store.save_person_matches("UEI1", {people.person_id("Wei Ming Zhang"): {
        "name": "Wei Ming Zhang", "listed": [{"entry_id": "p1", "entry": "ZHANG, Wei",
                                              "list": "Commerce Entity List", "programs": "",
                                              "countries": ["china"], "dates_of_birth": "",
                                              "url": ""}], "same_name_only": []}})
    return TestClient(app_module.app), app_module


def test_only_accounts_see_who(site):
    c, app_module = site
    anonymous = c.get("/v1/entities/UEI1/people")
    assert anonymous.status_code == 401 and "signed-in accounts" in anonymous.json()["detail"]
    shown = c.get("/v1/entities/UEI1/people", headers={"Authorization": "Bearer admin-key"})
    assert shown.status_code == 200
    by_name = {p["name"]: p for p in shown.json()["people"]}
    assert by_name["Wei Ming Zhang"]["listed"][0]["list"] == "Commerce Entity List"
    assert by_name["Wei Ming Zhang"]["tier"] == "statutory"
    assert by_name["Old Director"]["current"] is False


def test_the_form_d_record_names_no_one_to_a_visitor(site):
    """Beside a flag about "a Chief Technology Officer", the Form D card's list
    of names would say who it is."""
    c, app_module = site
    body = c.get("/v1/entities/UEI1/formd").text
    for name in ("Wei Ming Zhang", "Jane Roe", "Omar Haddad", "Old Director"):
        assert name not in body
    newest = c.get("/v1/entities/UEI1/formd").json()["snapshot"]["filings"][0]
    assert newest["people_named"] == 4 and newest["related_persons"] == []
    shown = c.get("/v1/entities/UEI1/formd", headers={"Authorization": "Bearer admin-key"})
    assert "Wei Ming Zhang" in shown.text


def test_a_change_naming_someone_new_is_told_without_the_name():
    snap, changes = people.without_names(NEWEST, [
        {"kind": "new_person", "company": "ACME", "filed": "2026-09-03",
         "headline": "ACME names Wei Ming Zhang on its Form D for the first time — with an "
                     "address in Shenzhen, CHINA.", "detail": "Listed as Chief Technology "
                     "Officer."},
        {"kind": "new_raise", "company": "ACME", "headline": "ACME reported raising money",
         "detail": "It is trying to raise $5M. Named on the filing: Wei Ming Zhang (CTO)."}])
    assert "Zhang" not in str(changes) and "names someone new" in changes[0]["headline"]
    assert changes[1]["detail"] == "It is trying to raise $5M."


def test_a_signed_in_account_sees_them(site):
    c, app_module = site
    from foci_screen import accounts
    store = app_module.store_for("default")
    user = store.create_user(email="reader@firm.example", tenant_id="default",
                             password_hash=accounts.hash_password("correct horse battery"),
                             verified=True)
    token, digest = accounts.new_session_token()
    store.create_session(digest, user["user_id"], 1)
    c.cookies.set(accounts.COOKIE, token)
    assert c.get("/v1/entities/UEI1/people").status_code == 200
