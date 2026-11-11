"""Evidence that says what it seems to, and reports that say where it is.

The passages are from real filings the live site screened (November 2026): a
venture-debt Loan and Security Agreement filed by an AFWERX contractor, and a
prime's 8-K on an unsecured revolving credit facility. Boilerplate in both was
raised as IP pledged or in distress.
"""
from __future__ import annotations

import pytest

from foci_screen import policy
from foci_screen.models import (
    Contract,
    ContractingOfficer,
    Document,
    Entity,
    Finding,
    Signal,
    signal_ref,
)
from foci_screen.notify import flags, render
from foci_screen.risk import engine

ENTITY = Entity(name="ACME LLC")


def doc(text, form="8-K", exhibit="EX-10.1", filed="2026-10-02"):
    return Document(source="sec_edgar", key="k", text=text, doc_type=form,
                    published=filed, meta={"file_type": exhibit})


def signals(text, **kw):
    return engine.evaluate_documents([(doc(text, **kw), None)], ENTITY, [])


def by_rule(text, rule, **kw):
    return [s for s in signals(text, **kw) if s.rule_id == rule]


# ----------------------------------------------------- loan-agreement boilerplate

DEFAULTS = ("(c) Borrower is unable to pay, or admits in writing its inability to pay, its "
            "debts as they become due; (d) Borrower makes a general assignment for the "
            "benefit of creditors; (e) Borrower files a petition for relief under any "
            "bankruptcy, insolvency or similar law")


def test_a_list_of_what_would_count_as_a_default_is_not_distress():
    [s] = by_rule(DEFAULTS, "IPXFER-01")
    assert s.severity == "info" and "list of what would count as a default" in s.rationale
    numbered = ("Events of default include (5) the bankruptcy or insolvency of the Company "
                "or a Material Subsidiary")
    [s] = by_rule(numbered, "IPXFER-01")
    assert s.severity == "info"


def test_an_actual_insolvency_still_counts():
    [s] = by_rule("On October 1, 2026 the Company filed a voluntary petition under "
                  "Chapter 11 of the Bankruptcy Code.", "IPXFER-01")
    [listed] = by_rule(DEFAULTS, "IPXFER-01")
    assert "Weight reduced" not in s.rationale and s.score > 2 * listed.score
    assert s.title.startswith("Insolvency or distress")


def test_common_phrases_that_only_sound_like_insolvency_do_not_count():
    assert by_rule("such further conveyances, assignments, agreements and instruments, as "
                   "Lender may at any time request in connection with the administration "
                   "and enforcement of this Agreement", "IPXFER-01") == []
    assert by_rule("The Series A Preferred carries a 1x liquidation preference.",
                   "IPXFER-01") == []
    [s] = by_rule("Upon the liquidation of the Company its patents were sold.", "IPXFER-01")
    assert s.title.startswith("Insolvency")


def test_further_assurances_are_weighed_as_paperwork():
    [s] = by_rule("Grantor shall execute any patent assignment as Lender may from time to "
                  "time reasonably request", "IPXFER-01")
    assert "further assurances" in s.rationale and s.severity == "info"


def test_an_unsecured_credit_facility_is_not_pledged_ip():
    """Lockheed Martin's 364-day revolver: borrowing, no collateral."""
    text = ("Wells Fargo Bank, National Association, as documentation agents, and Bank of "
            "America, N.A., as administrative agent. In connection with entering into the "
            "364-Day Revolving Credit Agreement, upon an event of default the lenders may "
            "accelerate.")
    assert by_rule(text, "IPCOL-01") == []


def test_an_ip_security_agreement_that_exists_is_not_marked_down_as_a_definition():
    text = ("(b) The IP Collateral as defined in the Intellectual Property Security "
            "Agreement attached hereto as Exhibit E (the IP Security Agreement).")
    [s] = by_rule(text, "IPCOL-01")
    assert "definitional" not in s.rationale and s.title.startswith("IP security agreement")


def test_the_most_telling_passage_is_quoted_not_the_first():
    text = (DEFAULTS + ". " + "x " * 400 + "On September 30, 2026 the Company entered "
            "into a patent assignment with Northwind Holdings.")
    [s] = by_rule(text, "IPXFER-01")
    assert "entered into a patent assignment" in s.evidence


# ------------------------------------------------------------------ saying where

def test_a_title_names_the_document():
    assert engine.describe(doc("x")) == "an exhibit (EX-10.1) to a Form 8-K filed 2026-10-02"
    assert engine.describe(doc("x", exhibit="")) == "a Form 8-K filed 2026-10-02"
    web = Document(source="web", key="w", text="x", doc_type="press_release",
                   published="2026-09-01")
    assert engine.describe(web) == "a company release of 2026-09-01"
    [s] = by_rule("The Company granted a security interest in its patents under an "
                  "Intellectual Property Security Agreement.", "IPCOL-01")
    assert s.title == ("IP security agreement found in an exhibit (EX-10.1) to a Form 8-K "
                       "filed 2026-10-02")


def test_a_bare_country_mention_says_what_kind_of_mention_it_is():
    [s] = by_rule("Virtuix Manufacturing Limited, a limited company incorporated in Hong "
                  "Kong, as borrowers", "FOCI-MENTION-01", form="1-A", exhibit="")
    assert s.title.startswith("A company incorporated in Hong Kong is named in a Form 1-A")
    assert "subsidiary or affiliate" in s.rationale
    [s] = by_rule("Virtuix Manufacturing Limited: 8 Pingdong 2 nd Road, Zhuhai, Guangdong, "
                  "China 519060", "FOCI-MENTION-01", form="1-A", exhibit="")
    assert s.title.startswith("An address in China appears in a Form 1-A")


# ------------------------------------------------------------------ the reports

EXCLUSION = ("SAM.gov exclusion record (SAM_Exclusions_Public_Extract_V2_26308.ZIP):\n"
             "Classification: Firm\nName: BEACON INDUSTRIES, INC.\nAddress 1: 549 Cedar "
             "Street\nUnique Entity ID: CDXXNKM674G5\nExcluding Agency: USAF\nExclusion "
             "Type: Ineligible (Proceedings Pending)\nActive Date: 2026-07-17\n"
             "Termination Date: Indefinite")


def test_an_exclusion_record_is_summed_up_by_who_by_whom_and_until_when():
    found = flags.found_text({"source": "sam_exclusions", "evidence": EXCLUSION})
    assert found == ("Name: BEACON INDUSTRIES, INC.; Unique Entity ID: CDXXNKM674G5; "
                     "Excluding Agency: USAF; Exclusion Type: Ineligible (Proceedings "
                     "Pending); Active Date: 2026-07-17; Termination Date: Indefinite")


def test_the_officers_notice_names_sources_and_says_what_was_not_checked():
    finding = Finding(
        entity=Entity(name="ACME LLC", uei="U1"),
        signals=[Signal(rule_id="FOCI-MENTION-01", category="FOCI", severity="medium",
                        score=9.0, title="China named in sec_edgar document", rationale="r",
                        evidence="China", source="sec_edgar")],
        contracts=[Contract(award_id="A1", piid="A1", officer=ContractingOfficer())],
        severity="medium", total_score=9.0,
        coverage={"SEC filings": "checked",
                  "USPTO patent liens": "not checked: the site has no USPTO key"})
    text = "\n".join(render.unwrap(render.render_text(finding)))
    assert "China named in an SEC filing" in text
    assert ("Basis:       Regulation: 32 CFR 117.11 (foreign ownership, control or "
            "influence of a cleared contractor) https://www.ecfr.gov/current/title-32/"
            "section-117.11") in text
    assert "Screen rule: FOCI-MENTION-01 (Contract Screener Rules page)" in text
    assert "SOURCES NOT FULLY CHECKED\n  - USPTO patent liens: not checked" in text
    assert render.has_disclaimer(text), "the limitations statement is unchanged"


# --------------------------------------------------------- the review's fixes

def test_insolvency_in_the_default_list_does_not_lift_a_licence():
    text = (DEFAULTS + ". " + "x " * 300 + "On September 30, 2026 the Company granted "
            "Northwind an exclusive license to its patents.")
    [s] = by_rule(text, "IPXFER-01")
    assert s.title.startswith("IP sale, assignment or exclusive licence")
    assert "Distress vocabulary" not in s.rationale
    licence_only = by_rule("On September 30, 2026 the Company granted Northwind an "
                           "exclusive license to its patents.", "IPXFER-01")[0]
    assert s.score == licence_only.score, "the default list adds nothing"


def test_the_quoted_collateral_passage_is_one_that_secures_something():
    text = ("Bank of America, N.A., as administrative agent, signed the agreement. "
            + "x " * 300 + "The lenders may become a secured party if the Company "
            "borrows further.")
    [s] = by_rule(text, "IPCOL-01")
    assert "secured party" in s.evidence and "administrative agent" not in s.evidence


def test_incorporated_and_address_refer_to_the_country_named():
    [s] = by_rule("Acme Inc., incorporated in Delaware, sources parts from a supplier "
                  "in China.", "FOCI-MENTION-01", form="1-A", exhibit="")
    assert s.title.startswith("China named in")
    [s] = by_rule("The Company, established in 2015, opened a sales office in Russia.",
                  "FOCI-MENTION-01", form="1-A", exhibit="")
    assert s.title.startswith("Russia named in")


def test_a_late_operative_passage_is_still_found():
    """Fifteen definitions of the agreement, then the grant itself."""
    definitions = " ".join(
        f"({i}) as defined in the Intellectual Property Security Agreement." for i in range(15))
    text = (definitions + " " + "x " * 200 + "The Borrower has granted the Lender a "
            "security interest under the Intellectual Property Security Agreement dated "
            "as of May 1, 2026.")
    [s] = by_rule(text, "IPCOL-01")
    assert "has granted the Lender" in s.evidence and "Weight reduced" not in s.rationale


def test_upon_the_occurrence_of_an_event_is_not_a_default_list():
    [s] = by_rule("Upon the occurrence of the Closing, all patents were assigned to "
                  "Northwind Holdings Ltd. under a patent assignment.", "IPXFER-01")
    assert "list of what would count as a default" not in s.rationale
    [s] = by_rule("Upon the occurrence of an Event of Default, the Lender may enforce "
                  "the patent assignment.", "IPXFER-01")
    assert "list of what would count as a default" in s.rationale


def test_a_better_quotation_of_an_unchanged_document_is_not_news():
    """Notices are keyed on the passage quoted; when the rules quote a better
    passage of the same document, the reviewer's decision still stands."""
    old = Signal(rule_id="IPCOL-01", category="IP_COLLATERAL", severity="high",
                 score=20.0, title="t", rationale="r", evidence="the old passage",
                 source="sec_edgar", document_key="doc1")
    new = Signal(rule_id="IPCOL-01", category="IP_COLLATERAL", severity="high",
                 score=20.0, title="t", rationale="r", evidence="a better passage",
                 source="sec_edgar", document_key="doc1")
    covered = {old.key(), signal_ref("IPCOL-01", "doc1")}
    p = policy.ScreeningPolicy()
    assert policy.decide_notice("high", [new], p, covered).raise_notice is False
    new.is_new = True               # the document changed: its new text is news
    assert policy.decide_notice("high", [new], p, covered).raise_notice is True


def test_a_notice_covers_its_findings_rules_and_documents(tmp_path):
    from foci_screen.store import Store
    store = Store(str(tmp_path / "n.db"), tenant_id="t")
    store.start_run("x", {}, run_id="r1")
    store.save_finding(Finding(
        entity=Entity(name="ACME LLC", uei="U1"), run_id="r1", severity="high",
        signals=[Signal(rule_id="IPCOL-01", category="IP_COLLATERAL", severity="high",
                        score=20.0, title="t", rationale="r", evidence="e",
                        source="sec_edgar", document_key="doc1")]))
    store.create_notice(run_id="r1", entity_key="U1", entity_name="ACME LLC",
                        severity="high", recipient="", officer_confidence="unresolved",
                        subject="s", body_text="b", signal_ids=["abc"], status="rejected")
    assert signal_ref("IPCOL-01", "doc1") in store.notified_signal_ids("U1")
    store.close()


def test_the_same_finding_in_several_filings_is_one_point():
    def mention(doc):
        return {"rule_id": "FOCI-MENTION-01", "jurisdiction": "Hong Kong",
                "severity": "medium", "score": 9, "category": "FOCI",
                "title": f"A company incorporated in Hong Kong is named in {doc} "
                         f"(no transaction identified)", "evidence": doc}
    finding = {"signals": [mention("a Form 1-A filed 2020-12-10"),
                           mention("an exhibit (EX-10.1) to a Form 8-K filed 2025-09-01"),
                           mention("a Form 10-K filed 2026-03-01")]}
    parts = flags.notice_parts({"entity_name": "VIRTUIX INC"}, finding, {}, "")
    [point] = parts["points"]
    assert point["also"] == 2 and "more finding" not in parts["flag"]


def test_an_agreement_dated_in_may_is_not_hedged():
    [s] = by_rule("The Company entered into a Patent Security Agreement dated May 3, 2026.",
                  "IPCOL-01")
    assert "conditionally" not in s.rationale
    [s] = by_rule("The Company may enter into a Patent Security Agreement.", "IPCOL-01")
    assert "conditionally" in s.rationale


# ------------------------------------------------------- U.S. places and next steps

@pytest.mark.parametrize("text", [
    "Our engineers support NSWC Panama City Division in Panama City, Florida.",
    "The company's research office is in Moscow, Idaho, near the university.",
    "Fabrication takes place in Malta, NY.",
    "Headquartered in Dublin, Ohio.",
    "A field office in Nassau County serves the Navy.",
    "Operations in American Samoa and Guam.",
    "The plant is in Lake Zurich, Illinois.",
])
def test_a_us_place_is_not_the_foreign_jurisdiction_it_shares_a_name_with(text):
    from foci_screen.risk import lexicon
    assert lexicon.find_jurisdictions(text) == []


@pytest.mark.parametrize("text,country", [
    ("A subsidiary in Moscow, Russia, was sold.", "Russia"),
    ("The fund is registered in Panama.", "Panama"),
    ("Offices in Valletta, Malta.", "Malta"),
    ("Its Irish holding company is in Dublin.", "Ireland"),
    ("A trust in Nassau holds the shares.", "Bahamas"),
])
def test_the_foreign_places_themselves_still_count(text, country):
    from foci_screen.risk import lexicon
    assert country in [name for name, _ in lexicon.find_jurisdictions(text)]


def test_what_to_check_fits_the_finding():
    excluded = flags.next_steps({"SANCTIONS"}, {"EXCL-SAM-01"}, brief=True)
    assert excluded[0].startswith("Read the SAM.gov exclusion record")
    assert not any("name similarity" in s for s in excluded), "an ID match is no name match"
    listed = flags.next_steps({"SANCTIONS", "FOCI"}, {"SANCTION-02", "FOCI-JURIS-01"},
                              brief=True)
    assert listed[0].startswith("Adjudicate the sanctions name match")
    assert listed[1].startswith("Confirm the contractor's current ownership chain")
    assert len(flags.next_steps({"FOCI", "IP_COLLATERAL"}, set())) == 6


def test_the_email_says_what_to_check_and_what_ratings_mean():
    finding = {"signals": [{"rule_id": "IPCOL-01", "category": "IP_COLLATERAL",
                            "severity": "high", "score": 20, "title": "IP security "
                            "agreement found in a Form 8-K filed 2026-10-02",
                            "evidence": "e"}]}
    item = {**flags.notice_parts({"entity_name": "ACME LLC"}, finding, {}, ""),
            "severity": "high"}
    text = flags.text_body("Watch", [item], "footer")
    assert "     Action items:\n       • Confirm that Government data" in text
    assert "Ratings: CRITICAL and HIGH" in text
