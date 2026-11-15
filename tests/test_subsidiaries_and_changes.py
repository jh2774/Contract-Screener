"""Subsidiaries reach their parent's SEC filings; reports say what changed and
read Summary, Action items, Details.

The two subsidiaries are the real cases that came back clean for want of
filings (November 2026): "SPIRE GLOBAL SUBSIDIARY, INC.", whose award record
names as parent the SPAC Spire merged with, and "MOMENTUS SPACE LLC", too far
from "Momentus Inc." by name similarity alone.
"""
from __future__ import annotations

import pytest

from foci_screen.connectors.sec_edgar import EdgarConnector, names_more_than
from foci_screen.models import (
    Change,
    Contract,
    ContractingOfficer,
    Document,
    Entity,
    Finding,
    Signal,
)
from foci_screen.notify import flags, render
from foci_screen.pipeline import Screener
from foci_screen.risk import engine
from foci_screen.store import Store

SPIRE, MOMENTUS, ATLAS = "0001816017", "0001781162", "0000000777"
AETERNUM = "0000764630"
TICKERS = {"0": {"cik_str": 1816017, "title": "Spire Global, Inc."},
           "1": {"cik_str": 1781162, "title": "Momentus Inc."},
           "2": {"cik_str": 777, "title": "Atlas Corp"},
           "3": {"cik_str": 764630, "title": "AETERNUM HEALTH, INC."}}


class Http:
    """The ticker file, and full-text search answering for the registrants
    that name a subsidiary in their own filings."""

    def __init__(self, named=()):
        self.named = dict(named)            # (cik, phrase) -> (form, date)
        self.asked: list[dict] = []

    def get(self, url, params=None, **kw):
        if "company_tickers" in url:
            return {"status": 200, "json": TICKERS}
        self.asked.append(params or {})
        found = self.named.get((params["ciks"], params["q"].strip('"').lower()))
        hits = [{"_source": {"ciks": [params["ciks"]], "form": found[0],
                             "file_date": found[1]}}] if found else []
        return {"status": 200, "json": {"hits": {"hits": hits}}}


@pytest.fixture()
def store(tmp_path):
    s = Store(str(tmp_path / "id.db"), tenant_id="t")
    yield s
    s.close()


def screener(store, http):
    s = Screener.__new__(Screener)
    s.store, s.edgar = store, EdgarConnector(http)
    return s


def award(name, parent=""):
    return Contract(award_id="A1", piid="A1", recipient_name=name, recipient_uei="U1",
                    parent_recipient_name=parent)


def test_an_out_of_date_parent_does_not_stop_the_awardee_matching(store):
    http = Http()
    cik, title, note = screener(store, http)._identity(
        "U1", "SPIRE GLOBAL SUBSIDIARY, INC.",
        award("SPIRE GLOBAL SUBSIDIARY, INC.", parent="NAVSIGHT HOLDINGS, INC."))
    assert (cik, title) == (SPIRE, "Spire Global, Inc.")
    assert note == "SEC filings read: those of Spire Global, Inc."
    assert http.asked == [], "a name match needs no search"


def test_a_subsidiary_the_parent_names_in_its_filings_reaches_them(store):
    http = Http({(MOMENTUS, "momentus space"): ("10-K", "2026-03-31")})
    cik, title, note = screener(store, http)._identity(
        "U1", "MOMENTUS SPACE LLC", award("MOMENTUS SPACE LLC"))
    assert (cik, title) == (MOMENTUS, "Momentus Inc.")
    assert note == ("SEC filings read: those of Momentus Inc., its parent, which names "
                    "Momentus Space in its 10-K filed 2026-03-31.")
    assert store.get_entity_link("U1")["cik"] == MOMENTUS


def test_a_similar_name_alone_is_not_a_parent(store):
    """Atlas Corp does not mention "Atlas Space" in its filings: no relation,
    and its exhibits must not be read as this contractor's."""
    http = Http()
    cik, _, note = screener(store, http)._identity("U1", "ATLAS SPACE LLC",
                                                   award("ATLAS SPACE LLC"))
    assert (cik, note) == ("", "")
    assert http.asked and http.asked[0]["ciks"] == ATLAS


def test_a_registrant_with_another_distinctive_name_is_never_asked(store):
    http = Http()
    assert screener(store, http)._identity("U1", "NORTHWIND LABS LLC",
                                           award("NORTHWIND LABS LLC"))[0] == ""
    assert http.asked == []


def test_a_registrant_whose_own_name_holds_the_awardees_is_no_parent(store):
    """The live site read a shell company's change of control as AFWERX's
    AETERNUM, LLC's (November 2026): "Aeternum Health, Inc." names
    "Aeternum" in every filing it makes, about itself."""
    http = Http({(AETERNUM, "aeternum"): ("8-K", "2026-02-23")})
    cik, title, note = screener(store, http)._identity("U1", "AETERNUM, LLC",
                                                       award("AETERNUM, LLC"))
    assert (cik, title, note) == ("", "", "")
    assert http.asked == [], "its filings are not searched for its own name"
    assert store.get_entity_link("U1")["cik"] == ""


def test_whose_name_says_more_than_the_registrants():
    assert names_more_than("MOMENTUS SPACE LLC", "Momentus Inc.")
    assert names_more_than("BOEING AEROSPACE OPERATIONS, INC.", "BOEING CO")
    assert not names_more_than("AETERNUM, LLC", "AETERNUM HEALTH, INC.")
    assert not names_more_than("Acme Inc", "ACME LLC"), "legal form aside, the same name"


def test_finances_are_shown_only_while_the_link_names_their_registrant(store):
    store.record_auto_link("U1", entity_name="AETERNUM, LLC", cik=AETERNUM,
                           matched_title="AETERNUM HEALTH, INC.")
    store.save_financials("U1", {"cik": AETERNUM, "statements": {"source": "xbrl"}})
    assert store.financials("U1")["cik"] == AETERNUM
    store.set_entity_link("U1", status="rejected")
    assert store.financials("U1") is None, "not this company: not its statements"
    store.set_entity_link("U1", status="confirmed", cik=AETERNUM)
    assert store.financials("U1")["cik"] == AETERNUM, "nothing deleted: back with the tie"
    store.set_entity_link("U1", status="confirmed", cik=MOMENTUS)
    assert store.financials("U1") is None, "another registrant's, until a screen reads it"
    store.save_financials("U2", {"cik": SPIRE})
    assert store.financials("U2")["cik"] == SPIRE, "no link on record: shown as before"


# ------------------------------------------------------------- what changed

def test_a_signal_says_what_changed_in_its_document():
    doc = Document(source="sec_edgar", key="k", text="x", doc_type="8-K",
                   published="2026-11-04")
    text = "The Company granted a security interest under an Intellectual Property " \
           "Security Agreement."
    modified = Change(document_key="k", source="sec_edgar", kind="modified",
                      added_text=text, previous_seen_at="2026-10-01T09:00:00Z")
    [s] = [x for x in engine.evaluate_documents([(doc, modified)], Entity(name="A"), [])
           if x.rule_id == "IPCOL-01"]
    assert s.change == ("Text added to this document since it was last read on 2026-10-01; "
                        "the evidence is in the new text.")
    doc.text = text
    new = Change(document_key="k", source="sec_edgar", kind="new")
    [s] = [x for x in engine.evaluate_documents([(doc, new)], Entity(name="A"), [])
           if x.rule_id == "IPCOL-01"]
    assert s.change == "A document first seen in this screen, filed 2026-11-04."


def test_an_award_record_change_says_from_what_to_what():
    [s] = engine.evaluate_contract_changes(
        [{"field": "country_of_incorporation", "label": "country of incorporation",
          "old": "USA", "new": "CHN", "contract_key": "FA1"}],
        Entity(name="A"), [Contract(award_id="FA1", piid="FA1")])
    assert s.change == ("On award FA1, the country of incorporation was “USA” and "
                        "is now “CHN”.")


def finding(**signal_fields):
    s = Signal(rule_id="EDGAR-8K-2.03", category="IP_COLLATERAL", severity="medium",
               score=12.0, title="8-K Item 2.03: Creation of a Direct Financial Obligation",
               rationale="r", evidence="e", source="sec_edgar", **signal_fields)
    other = Signal(rule_id="EDGAR-8K-1.01", category="IP_COLLATERAL", severity="low",
                   score=5.0, title="8-K Item 1.01: Entry into a Material Definitive "
                   "Agreement", rationale="r", evidence="f", source="sec_edgar")
    return Finding(entity=Entity(name="AEROVIRONMENT, INC", uei="U9"), signals=[s, other],
                   contracts=[Contract(award_id="W1", piid="W1", award_amount=1e6,
                                       awarding_sub_agency="Department of the Army",
                                       officer=ContractingOfficer())],
                   severity="medium", total_score=12.0)


def test_each_flag_reads_summary_then_action_items_then_details():
    f = finding(is_new=True, change="A document first seen in this screen, filed 2026-11-04.")
    item = {**flags.notice_parts({"entity_name": "AEROVIRONMENT, INC"}, f.to_dict(), {}, ""),
            "severity": "medium"}
    lines = flags.detail_lines(item)
    heads = [x.strip() for x in lines if x in ("     Summary:", "     Action items:",
                                                "     Details:")]
    assert heads == ["Summary:", "Action items:", "Details:"]
    text = "\n".join(lines)
    assert "• 2 findings: 1 medium, 1 low." in text
    assert ("• What changed since the last screen: 8-K Item 2.03: Creation of a Direct "
            "Financial Obligation.") in text
    assert "What changed: A document first seen in this screen, filed 2026-11-04." in text


def test_a_first_screen_says_so():
    item = flags.notice_parts({"entity_name": "A"}, finding().to_dict(), {}, "",
                              first_screen=True)
    assert item["summary"][1].startswith("What changed: this is the first screen")


def test_an_8k_is_named_for_what_it_is_in_the_flag_line():
    """Not "IP pledged as collateral": a material agreement is a reason to
    look, not a pledge."""
    item = flags.notice_parts({"entity_name": "AEROVIRONMENT, INC"}, finding().to_dict(),
                              {}, "")
    assert item["flag"].endswith("and 1 more finding: 8-K filings")


def test_the_officers_notice_says_what_changed():
    f = finding(is_new=True, change="A document first seen in this screen, filed 2026-11-04.")
    text = "\n".join(render.unwrap(render.render_text(f)))
    assert ("  - 8-K Item 2.03: Creation of a Direct Financial Obligation (SEC EDGAR): A "
            "document first seen in this screen, filed 2026-11-04.") in text


# ------------------------------------------------- boilerplate, and holders under 5%

@pytest.mark.parametrize("text", [
    "for failing banks, investment firms or other financial institutions or their "
    "affiliates (other than through liquidation, administration or other insolvency "
    "proceedings)",
    "the enforceability of this Agreement may be limited by applicable bankruptcy, "
    "insolvency, reorganization and similar laws",
])
def test_credit_agreement_boilerplate_is_not_distress(text):
    doc = Document(source="sec_edgar", key="k", text=text, doc_type="8-K")
    [s] = engine.rule_ip_transfer(doc, engine.RuleContext(entity=Entity(name="A"),
                                                          contracts=[]))
    assert s.severity == "info" and "standard credit-agreement wording" in s.rationale


def test_a_country_named_in_a_bail_in_clause_counts_for_little():
    doc = Document(source="sec_edgar", key="k", doc_type="8-K", text=(
        "EEA Member Country means any of the member states of the European Union, "
        "Iceland, Liechtenstein, and Norway."))
    signals = engine.rule_foci_jurisdiction(doc, engine.RuleContext(
        entity=Entity(name="A"), contracts=[]))
    assert all(s.severity in ("info", "low") and "bail-in" in s.rationale for s in signals)


def test_a_holder_reporting_under_5_percent_has_left():
    from test_ownership_iapd import (
        CIK,
        StubHttp,
        ok,
        person,
        schedule_xml,
        submissions,
        xml_route,
    )
    acc = "0000000003-26-000003"
    http = StubHttp({
        "submissions/CIK": submissions(("SCHEDULE 13G/A", "2026-08-14", acc, "p.xml")),
        xml_route(acc): ok(schedule_xml(
            person("Davidson Kempner Arbitrage, Equities & Relative Value LP", "E9", "PN",
                   "4.43"))),
    })
    assert EdgarConnector(http).ownership_filings(CIK) == []
