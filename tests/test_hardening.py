"""November 2026: findings made under earlier rules taken out of what stands,
the site's security headers, the scheduler's endpoints locked to Vercel, and
a ration for visitors without an account."""
from __future__ import annotations

import base64
import hashlib
import importlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from foci_screen.pipeline import _read_in_full
from foci_screen.risk import rescore
from foci_screen.store import Store

ENV = ("DATABASE_URL", "REDIS_URL", "FOCI_SIGNUP", "CRON_SECRET", "FOCI_SCREEN_TIMES")
ADMIN = {"Authorization": "Bearer admin-key"}
WEB = {"X-Foci-Client": "web"}


@pytest.fixture()
def site(tmp_path, monkeypatch):
    def make(**env):
        base = {"FOCI_API_KEYS": "default:admin-key", "FOCI_DB": str(tmp_path / "h.db"),
                "FOCI_CACHE": str(tmp_path / "cache"), "FOCI_OUT": str(tmp_path / "out"),
                "FOCI_PUBLIC": "true", "FOCI_SCREEN_TIMES": "any"}
        for name in ENV:
            monkeypatch.delenv(name, raising=False)
        for k, v in {**base, **env}.items():
            monkeypatch.setenv(k, v)
        from foci_screen.api import app as app_module
        importlib.reload(app_module)
        monkeypatch.setattr(app_module.queue, "enqueue", lambda *a, **kw: None)
        return TestClient(app_module.app), app_module
    return make


# ----------------------------------------------- findings under earlier rules
# As the live site held them on 12 November 2026.

FUNDING_X = {"rule_id": "STRUCT-FOREIGN-FUNDING-01", "category": "STRUCTURE", "severity": "low",
             "score": 4.8, "title": "Award carries a foreign-funding indicator",
             "evidence": "X", "source": "fpds", "document_key": ""}
HERMES = {"rule_id": "SANCTION-01", "category": "SANCTIONS", "severity": "critical",
          "score": 19.2, "title": "Possible sanctions/screening-list name match",
          "source": "ofac", "document_key": "ofac:31794",
          "evidence": "OFAC SDN entry 31794: HERMES (program RUSSIA-EO14024] [PEESA-EO14039). "
                      "Similarity to screened name 'HERMEUS CORP': 0.92. Name match only — "
                      "adjudicate against identifiers."}
RUSSIA = {"rule_id": "FOCI-MENTION-01", "category": "FOCI", "severity": "medium",
          "score": 12.96, "title": "Russia named in ofac document (no transaction identified)",
          "source": "ofac", "document_key": "ofac:31794", "evidence": "Russia"}
EXCLUSION = {"rule_id": "EXCL-SAM-NAME-01", "category": "EXCLUSION", "severity": "medium",
             "score": 10.0, "title": "Possible SAM.gov exclusion", "source": "sam_exclusions",
             "document_key": "sam:1", "evidence": "VICTORY SYSTEMS LLC on the exclusions list"}


def payload(*signals, severity="high", run_id="old-run"):
    return {"run_id": run_id, "severity": severity, "total_score": 28.7,
            "entity": {"name": "HERMEUS CORP"}, "signals": [dict(s) for s in signals]}


def test_the_flags_the_rules_now_do_not_raise_are_known():
    assert rescore.retired(FUNDING_X), "X is FPDS's 'not applicable'"
    current = {**FUNDING_X, "evidence": "Foreign funding: Foreign Funds FMS on FA864926C0001"}
    assert not rescore.retired(current), "what the rules raise now stands"
    assert rescore.retired(HERMES), "HERMEUS is not HERMES under the matching since 5 Nov"
    exact = {**HERMES, "evidence": HERMES["evidence"].replace("HERMES (", "HERMEUS CORP (")}
    assert not rescore.retired(exact), "the same name is still a match"
    assert not rescore.retired({**HERMES, "evidence": "something else entirely"}), \
        "what cannot be read stands"
    assert not rescore.retired(EXCLUSION)


AXIOM = {"rule_id": "SANCTION-04", "category": "SANCTIONS", "severity": "low", "score": 4.0,
         "title": "Name on the Treasury SDN list: AKSIOMA LIMITED LIABILITY COMPANY",
         "source": "screening_lists", "document_key": "list:sdn-1",
         "evidence": "Treasury SDN list: AKSIOMA LIMITED LIABILITY COMPANY (programs: "
                     "RUSSIA-EO14024)\nMatched contractor name 'AXIOM TECHNOLOGIES LLC' to "
                     "'LLC AXIOM' — the same distinctive name. 'LLC AXIOM' is another name for "
                     "AKSIOMA LIMITED LIABILITY COMPANY.\nListed addresses: Ul. Entuziastov "
                     "1-YA D. 12, Moscow, 111024, RU\nName match only — confirm against the "
                     "entry's identifiers and addresses before acting."}


def test_a_list_match_on_one_ordinary_word_is_taken_out_for_a_us_contractor():
    """Rules version 6: what the live site flagged on 12 November 2026."""
    american = {"entity": {"countries": ["USA"]}}
    assert rescore.retired(AXIOM, american)
    assert not rescore.retired(AXIOM, {"entity": {"countries": ["RUS"]}}), \
        "a contractor abroad still has it raised"
    in_us = {**AXIOM, "evidence": AXIOM["evidence"].replace("Moscow, 111024, RU",
                                                            "Dallas, TX 75201, US")}
    assert not rescore.retired(in_us, american), "nor a company listed in the U.S."
    core = {**AXIOM, "evidence": AXIOM["evidence"].replace("'LLC AXIOM'",
                                                           "'AXIOM TECHNOLOGIES OOO'")}
    assert not rescore.retired(core, american), "more than one word in common stands"
    assert rescore.rescore({**payload(AXIOM), **american}) is None


def test_a_finding_with_nothing_left_no_longer_stands():
    assert rescore.rescore(payload(HERMES, RUSSIA, FUNDING_X)) is None


def test_what_is_left_is_rated_again_and_never_higher():
    before = payload(EXCLUSION, FUNDING_X, severity="medium")
    after = rescore.rescore(before)
    assert [s["rule_id"] for s in after["signals"]] == ["EXCL-SAM-NAME-01"]
    assert after["severity"] == "medium" and after["rescored"]["retired"] == [
        "STRUCT-FOREIGN-FUNDING-01"]
    low = rescore.rescore(payload(EXCLUSION, FUNDING_X, severity="low"))
    assert low["severity"] == "low", "taking a flag away never raises the rating"
    untouched = payload(EXCLUSION)
    assert rescore.rescore(untouched) is untouched


def test_a_compound_flag_is_left_for_the_next_screen():
    compound = {"rule_id": "COMPOUND-01", "severity": "high", "score": 20.0, "source": "",
                "document_key": "", "evidence": "x + y"}
    held = payload(HERMES, compound)
    assert rescore.rescore(held) is held


def _old_finding(store: Store, signals, severity="high", entity="HERMEUS CORP") -> int:
    with store._tx() as c:
        c.execute("INSERT INTO findings (run_id, tenant_id, entity_key, entity_name, severity,"
                  " score, payload, created_at, rules_version) VALUES (?,?,?,?,?,?,?,?,0)",
                  ("old-run", store.tenant_id, entity, entity, severity, 28.7,
                   json.dumps(payload(*signals, severity=severity)), "2026-11-04T15:50:49Z"))
    return store.search_findings(entity_key=entity, limit=1)[0]["finding_id"]


def test_the_check_takes_them_out_and_withdraws_their_notices(tmp_path):
    store = Store(str(tmp_path / "r.db"), tenant_id="default")
    gone = _old_finding(store, [HERMES, RUSSIA, FUNDING_X])
    kept = _old_finding(store, [EXCLUSION, FUNDING_X], severity="medium",
                        entity="VICTORY SYSTEMS LLC")
    notice = store.create_notice(run_id="old-run", entity_key="HERMEUS CORP",
                                 entity_name="HERMEUS CORP", severity="high",
                                 recipient="ko@agency.example", officer_confidence="high",
                                 subject="Notice", body_text="...", finding_id=str(gone))

    counts = rescore.run(store)
    assert counts == {"checked": 2, "rated_again": 1, "no_longer_stand": 1,
                      "notices_withdrawn": 1, "links_cleared": 0}
    assert store.search_findings(entity_key="HERMEUS CORP") == [], "no longer stands"
    assert store.entity_history("HERMEUS CORP"), "but stays in the contractor's history"
    [victory] = store.search_findings(entity_key="VICTORY SYSTEMS LLC")
    assert [s["rule_id"] for s in victory["signals"]] == ["EXCL-SAM-NAME-01"]
    assert victory["finding_id"] == kept and victory["current_rules"] is False

    withdrawn = store.get_notice(notice)
    assert withdrawn["status"] == "withdrawn" and withdrawn["decided_by"] == "system"
    assert "sanctions-list name match" in withdrawn["decision_note"]
    assert not store.notified_signal_ids("HERMEUS CORP"), \
        "a withdrawn notice does not stop what still stands being raised"

    assert rescore.run(store)["checked"] == 0, "each finding is checked once"
    store.close()


# Rules version 7: AFWERX's AETERNUM, LLC as the live site held it on 15 November
# 2026, read on the filings of a shell company whose own name holds its whole name.
AETERNUM_CIK = "0000764630"
AETERNUM_NOTE = ("SEC filings read: those of AETERNUM HEALTH, INC., its parent, which names "
                 "Aeternum in its 8-K filed 2026-02-23.")
CONTROL = {"rule_id": "EDGAR-8K-5.01", "category": "FOCI", "severity": "medium",
           "score": 12.0, "title": "8-K Item 5.01: Changes in Control of Registrant",
           "source": "sec_edgar", "document_key": f"{AETERNUM_CIK}:0001493152-26-032365",
           "evidence": "SEC Form 8-K, Item 5.01 — Changes in Control of Registrant"}
CASH = {"rule_id": "FIN-CASH-01", "category": "FINANCE", "severity": "medium",
        "score": 10.0, "title": "Cash for under a year", "source": "financials",
        "document_key": "fin:PCP1AHXNG2F5:cash", "evidence": "$0 in cash"}


def aeternum(*signals, note=AETERNUM_NOTE):
    found = payload(*signals, severity="medium")
    found["entity"] = {"name": "AETERNUM, LLC", "uei": "PCP1AHXNG2F5", "cik": AETERNUM_CIK,
                       "countries": ["USA"], "aliases": ["AETERNUM HEALTH, INC."],
                       "sec_note": note}
    return found


def test_a_parent_whose_own_name_holds_the_contractors_is_taken_out():
    assert rescore.wrong_parent(aeternum()) == "AETERNUM HEALTH, INC."
    assert rescore.retired(CONTROL, aeternum()) and not rescore.retired(CONTROL)
    assert rescore.rescore(aeternum(CONTROL, CASH)) is None
    boeing = aeternum(CONTROL, note="SEC filings read: those of BOEING CO, its parent, which "
                                    "names Boeing Aerospace Operations in its 10-K filed "
                                    "2012-02-09.")
    assert rescore.wrong_parent(boeing) == "" and rescore.rescore(boeing) is boeing
    by_name = aeternum(CONTROL, note="SEC filings read: those of Virtuix Holdings Inc.")
    assert rescore.rescore(by_name) is by_name, "a name match is not this check's to judge"


def test_what_the_other_company_did_not_give_stands_without_its_record():
    after = rescore.rescore(aeternum(CONTROL, CASH, EXCLUSION))
    assert [s["rule_id"] for s in after["signals"]] == ["EXCL-SAM-NAME-01"]
    assert after["entity"]["name"] == "AETERNUM, LLC"
    assert not {"cik", "aliases", "sec_note"} & set(after["entity"])
    compound = {"rule_id": "COMPOUND-01", "category": "FOCI", "severity": "high",
                "score": 20.0, "source": "correlation", "document_key": "",
                "title": "Compound risk", "evidence": f"{CONTROL['title']} + IP pledged"}
    after = rescore.rescore(aeternum(CONTROL, compound, EXCLUSION))
    assert [s["rule_id"] for s in after["signals"]] == ["EXCL-SAM-NAME-01"], \
        "half of it was the other company's"


def test_the_check_clears_the_link_unless_a_person_made_it(tmp_path):
    store = Store(str(tmp_path / "p.db"), tenant_id="default")
    ids = {}
    for key in ("PCP1AHXNG2F5", "CONFIRMED1"):
        with store._tx() as c:
            c.execute("INSERT INTO findings (run_id, tenant_id, entity_key, entity_name,"
                      " severity, score, payload, created_at, rules_version)"
                      " VALUES (?,?,?,?,?,?,?,?,6)",
                      ("old-run", "default", key, "AETERNUM, LLC", "medium", 22.0,
                       json.dumps(aeternum(CONTROL, CASH)), "2026-11-14T07:44:31Z"))
        ids[key] = store.search_findings(entity_key=key, limit=1)[0]["finding_id"]
        store.record_auto_link(key, entity_name="AETERNUM, LLC", cik=AETERNUM_CIK,
                               matched_title="AETERNUM HEALTH, INC.", confidence=0.75)
        store.save_financials(key, {"cik": AETERNUM_CIK, "statements": {"source": "xbrl"}})
    store.set_entity_link("CONFIRMED1", status="confirmed", cik=AETERNUM_CIK)
    notice = store.create_notice(run_id="old-run", entity_key="PCP1AHXNG2F5",
                                 entity_name="AETERNUM, LLC", severity="medium",
                                 recipient="ko@agency.example", officer_confidence="high",
                                 subject="Notice", body_text="...",
                                 finding_id=str(ids["PCP1AHXNG2F5"]))

    assert rescore.run(store) == {"checked": 2, "rated_again": 0, "no_longer_stand": 2,
                                  "notices_withdrawn": 1, "links_cleared": 1}
    assert store.search_findings(entity_key="PCP1AHXNG2F5") == []
    link = store.get_entity_link("PCP1AHXNG2F5")
    assert (link["status"], link["cik"]) == ("auto", "")
    assert store.financials("PCP1AHXNG2F5") is None, "Aeternum Health's statements"
    kept = store.get_entity_link("CONFIRMED1")
    assert (kept["status"], kept["cik"]) == ("confirmed", AETERNUM_CIK), "a person said so"
    assert store.financials("CONFIRMED1")["cik"] == AETERNUM_CIK

    withdrawn = store.get_notice(notice)
    assert withdrawn["status"] == "withdrawn"
    assert ("anything read from the SEC filings of AETERNUM HEALTH, INC., which they no "
            "longer take for this contractor's parent") in withdrawn["decision_note"]
    store.close()


def test_a_clean_screen_overtakes_what_came_before(tmp_path):
    store = Store(str(tmp_path / "c.db"), tenant_id="default")
    _old_finding(store, [EXCLUSION], severity="medium", entity="ACME LLC")
    assert store.latest_severity("ACME LLC")["severity"] == "medium"
    assert store.supersede_findings("ACME LLC") == 1
    assert store.latest_severity("ACME LLC") == {} and store.severity_counts() == {}
    store.close()


def test_only_a_screen_that_read_everything_counts_as_clean():
    assert _read_in_full({"SEC filings": "checked", "SAM.gov exclusions": "checked"})
    assert _read_in_full({"SEC filings": "not checked: no SEC record was matched to this "
                                         "contractor — pick one on its page to add it"})
    assert not _read_in_full({"SEC filings": "not checked: it failed (Timeout)"})
    assert not _read_in_full({"SEC filings": "not fully checked: SEC EDGAR did not answer"})


def test_new_findings_carry_the_rules_they_were_made_under(site):
    c, app_module = site()
    from foci_screen.models import Entity, Finding
    from foci_screen.scopes import RULES_VERSION
    store = app_module.store_for("default")
    store.save_finding(Finding(entity=Entity(name="NEW LLC"), signals=[], contracts=[],
                               total_score=5.0, severity="low", run_id="r"))
    [f] = store.search_findings(entity_key="NEW LLC")
    assert f["rules_version"] == RULES_VERSION and f["current_rules"] is True


def test_the_scheduler_checks_old_findings_when_it_has_nothing_to_screen(site):
    c, app_module = site()
    store = app_module.store_for("default")
    _old_finding(store, [HERMES, RUSSIA, FUNDING_X])
    assert c.post("/v1/schedule/watchlists").json()["status"] == "nothing due"
    assert store.search_findings(entity_key="HERMEUS CORP") == []


# ------------------------------------------------------------------ headers

def test_every_page_has_the_security_headers(site):
    c, _ = site()
    page = c.get("/")
    csp = page.headers["content-security-policy"]
    assert "script-src 'self' 'sha256-" in csp and "frame-ancestors 'none'" in csp
    assert "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0], \
        "no script written into a page runs, but the theme's"
    html = (Path(__file__).resolve().parent.parent / "foci_screen" / "web"
            / "index.html").read_text(encoding="utf-8")
    [theme] = re.findall(r"<script>(.*?)</script>", html, re.S)
    digest = base64.b64encode(hashlib.sha256(theme.encode()).digest()).decode()
    assert f"'sha256-{digest}'" in csp, "the theme script, by its hash"
    for name, value in (("x-frame-options", "DENY"), ("x-content-type-options", "nosniff"),
                        ("referrer-policy", "strict-origin-when-cross-origin")):
        assert page.headers[name] == value
    assert "camera=()" in page.headers["permissions-policy"]
    assert "content-security-policy" in c.get("/health").headers
    assert "content-security-policy" not in c.get("/docs").headers, "its CDN scripts"
    assert c.get("/docs").headers["x-frame-options"] == "DENY"


def test_no_page_script_is_written_into_the_markup():
    web = Path(__file__).resolve().parent.parent / "foci_screen" / "web"
    for name in ("app.js", "index.html", "intro.js"):
        text = (web / name).read_text(encoding="utf-8")
        assert not re.search(r"\son[a-z]{3,12}=[\"']", text), f"an inline handler in {name}"
        assert "javascript:" not in text


# ------------------------------------------------------ the scheduler's calls

def test_with_cron_secret_set_only_vercel_and_the_admin_start_scheduled_work(site):
    c, _ = site(CRON_SECRET="test-cron-secret")
    for path in ("/v1/schedule/watchlists", "/v1/schedule/alerts"):
        assert c.post(path).status_code == 401, "not anyone, on a public site either"
        assert c.post(path, headers={"Authorization": "Bearer test-cron-secret"}) \
            .status_code == 200
        assert c.post(path, headers=ADMIN).status_code == 200


def test_without_cron_secret_a_public_sites_schedule_is_open_as_before(site):
    c, _ = site()
    assert c.post("/v1/schedule/watchlists").status_code == 200


# ----------------------------------------------------- visitors without an account

def test_a_visitor_without_an_account_has_a_ration_of_screens(site):
    c, _ = site()
    body = {"recipient": "ACME DYNAMICS LLC", "max_entities": 1}
    for _ in range(6):
        assert c.post("/v1/screens", json=body).status_code == 202
    refused = c.post("/v1/screens", json=body)
    assert refused.status_code == 429 and "create an account" in refused.json()["detail"]
    assert int(refused.headers["retry-after"]) <= 3600
    assert c.post("/v1/screens", json=body, headers=ADMIN).status_code == 202, \
        "a key holder is not counted"
    other = c.post("/v1/screens", json=body, headers={"X-Forwarded-For": "203.0.113.9"})
    assert other.status_code == 202, "another connection has its own"


def test_signed_in_accounts_are_not_counted(site):
    c, app_module = site()
    from foci_screen import accounts
    store = app_module.store_for("default")
    user = store.create_user(email="reader@firm.example", tenant_id="u-reader",
                             password_hash=accounts.hash_password("correct horse battery"),
                             verified=True)
    token, digest = accounts.new_session_token()
    store.create_session(digest, user["user_id"], 1)
    c.cookies.set(accounts.COOKIE, token)
    body = {"recipient": "ACME DYNAMICS LLC", "max_entities": 1}
    for _ in range(8):
        assert c.post("/v1/screens", json=body, headers=WEB).status_code == 202


def test_all_visitors_without_an_account_share_a_daily_cap(site, monkeypatch):
    c, app_module = site()
    monkeypatch.setitem(app_module.limits.LIMITS, "screens", {"hour": 6, "site day": 3})
    body = {"recipient": "ACME DYNAMICS LLC", "max_entities": 1}
    for n in range(3):
        assert c.post("/v1/screens", json=body,
                      headers={"X-Forwarded-For": f"203.0.113.{n}"}).status_code == 202
    refused = c.post("/v1/screens", json=body, headers={"X-Forwarded-For": "198.51.100.1"})
    assert refused.status_code == 429 and "today" in refused.json()["detail"]


def test_lookups_have_a_ration_of_their_own(site, monkeypatch):
    c, app_module = site()
    monkeypatch.setitem(app_module.limits.LIMITS, "lookups", {"hour": 2})
    assert c.get("/v1/suggest", params={"q": "ac"}).status_code == 200
    assert c.get("/v1/suggest", params={"q": "ac"}).status_code == 200
    assert c.get("/v1/suggest", params={"q": "ac"}).status_code == 429
    assert c.get("/v1/suggest", params={"q": "ac"}, headers=ADMIN).status_code == 200


def test_a_visitor_is_kept_as_a_hash_never_an_address(site):
    c, app_module = site()
    c.post("/v1/screens", json={"recipient": "ACME DYNAMICS LLC", "max_entities": 1},
           headers={"X-Forwarded-For": "203.0.113.77"})
    rows = app_module.store_for("default")._query("SELECT visitor FROM rate_counts")
    assert rows and all("203.0.113.77" not in r["visitor"] for r in rows)


def test_old_counts_are_pruned(tmp_path):
    from foci_screen.api import limits
    store = Store(str(tmp_path / "p.db"), tenant_id="default")
    store.rate_add("screens", [("v", "2026-11-01")], prune_before="2000-01-01")

    class Asking:
        headers = {"x-forwarded-for": "203.0.113.5"}
        client = None
    limits.check(store, "screens", Asking(), now=datetime(2026, 11, 12, tzinfo=timezone.utc))
    assert store.rate_count("screens", "v", "2026-11-01") == 0, "older than two days"
    store.close()
