"""The contracting officer's notice, flag by flag.

Seen on a live notice (Amentum, 5 Nov 2026): "Why flagged" was each rule's
general rationale ("Language indicating intellectual property has been
pledged as security…"), so the reader could not tell at a glance what was
wrong; and "Basis: correlation | rule COMPOUND-01" meant nothing to anyone
outside the tool. Now each flag reads:

  Why flagged  what was found, in a sentence or two
  Details      what lies beyond it
  Source text  the passage, word for word
  Reference    the document
  Basis        the regulation it bears on (with its eCFR link), and the
               screen's rule and what makes it fire

and the HTML copy sets the flag headings and labels in bold.

The text is wrapped by hand with each wrapped line under its own column
("…a class of" / "shares in" had run back to the left margin), and a
notice is raised only when at least one flag reaches the threshold on its
own.
"""
from __future__ import annotations

import pathlib
import re

import pytest

from foci_screen.models import Change, Contract, Document, Entity, Finding, Signal
from foci_screen.notify import render
from foci_screen.policy import ScreeningPolicy, setting_note
from foci_screen.risk import catalogue, engine

ENTITY = Entity(name="AMENTUM TECHNOLOGY, INC.", uei="DTRJLHVLK8F4",
                sec_note="SEC filings read: those of Amentum Holdings, Inc., its parent.")
CONTRACT = Contract(award_id="HQ085825FE004", piid="HQ085825FE004",
                    awarding_sub_agency="Missile Defense Agency", award_amount=196e6,
                    ip_clause_hits=["DFARS 252.227-7013 (technical data)"])
BASE = "https://www.sec.gov/Archives/edgar/data/2011286/"


def logical(text: str) -> str:
    """The notice with its wrapping undone, as the HTML copy reads it."""
    return "\n".join(render.unwrap(text))


def holder(form="SCHEDULE 13G/A", code="D0", name="Invesco Ltd."):
    return Document(
        source="sec_edgar", key=f"13dg:2011286:{name}", title=f"{name} {form}",
        url=BASE + "000091420826000176/",
        text=(f"Form {form} filed 2026-05-07 reports {name} as a beneficial owner, 10.1% "
              f"of the class. Reporting person type: HC. Place of organisation (EDGAR "
              f"code): {code}."),
        published="2026-05-07", doc_type=form,
        meta={"ownership": True, "cik": "2011286", "form": form, "holder": name,
              "percent": 10.1, "place_code": code, "company": "Amentum Holdings, Inc."})


CREDIT_AGREEMENT = Document(
    source="sec_edgar", key="fts:ex10-1", title="Amentum 8-K EX-10.1",
    url=BASE + "000095015724001363/ex10-1.htm",
    text=("CREDIT AGREEMENT among Amentum Holdings, Inc., the Lenders and the Bank, as "
          "Administrative Agent and Collateral Agent. Exhibit D-2 – Form of First "
          "Lien/Second Lien Intercreditor Agreement Exhibit E – Form of Intellectual "
          "Property Security Agreement Exhibit F – [Reserved] Exhibit G – Form of "
          "Joinder Agreement Exhibit H – Form of Perfection Certificate. " * 2
          + "Banking Services Provider means any bank, investment firm or other "
            "financial institution or their affiliates (other than through liquidation, "
            "administration or other insolvency proceedings)."),
    published="2024-09-30", doc_type="8-K", meta={"cik": "2011286", "file_type": "EX-10.1"})


def screened(*docs: Document) -> Finding:
    signals = engine.evaluate_documents(
        [(d, Change(document_key=d.key, source=d.source, kind="new")) for d in docs],
        ENTITY, [CONTRACT])
    return engine.build_finding(ENTITY, [CONTRACT], signals, run_id="t")


def sentences(text: str) -> int:
    n = 0
    while text.strip():
        first = engine.first_sentence(text)
        text = text[len(first):]
        n += 1
    return n


# ------------------------------------------------------------- why flagged

def test_why_flagged_says_what_was_found_not_what_the_rule_is():
    finding = screened(holder("SCHEDULE 13D", code="E9"), CREDIT_AGREEMENT)
    by_rule = {s.rule_id: s for s in finding.signals}
    assert by_rule["FOCI-OWNER-01"].summary == (
        "Invesco Ltd., organised in Cayman Islands, reports owning 10.1% of a class of "
        "shares in Amentum Holdings, Inc. (Schedule 13D filed 2026-05-07). A Schedule 13D "
        "means it has not ruled out seeking to influence control.")
    assert by_rule["IPCOL-01"].summary == (
        "The company appears to have pledged its intellectual property to lenders: an "
        "exhibit (EX-10.1) to a Form 8-K filed 2024-09-30 refers to an Intellectual "
        "Property Security Agreement.")
    for s in finding.signals:
        assert s.summary and sentences(s.summary) <= 2, s.summary


def test_wording_weighed_down_says_so_in_why_flagged():
    """The bail-in clause on the live notice read as "IP transfer or distress";
    its first lines now say it is boilerplate."""
    s = next(s for s in screened(CREDIT_AGREEMENT).signals if s.rule_id == "IPXFER-01")
    assert s.summary.endswith("It is standard credit-agreement wording that says nothing "
                              "about this company.")
    assert "Weight reduced" in s.rationale and "Weight reduced" not in s.summary


def test_insolvency_wording_in_a_loan_agreement_is_weighed_as_such():
    """Amentum's credit agreement gave, one after another, a bail-in clause, a
    Bankruptcy Event definition and a SOFR benchmark clause as "distress"."""
    benchmark = Document(
        source="sec_edgar", key="fts:ca", title="EX-10.1",
        url=BASE + "x/ex10-1.htm", published="2024-10-03", doc_type="8-K/A",
        meta={"file_type": "EX-10.1"},
        text=("CREDIT AGREEMENT dated as of September 27, 2024. " + "Terms. " * 40
              + "a public statement by the CME Term SOFR Administrator, the central bank "
                "for the Agreed Currency applicable to such Benchmark, an insolvency "
                "official with jurisdiction over the administrator for such Benchmark."))
    s = next(s for s in screened(benchmark).signals if s.rule_id == "IPXFER-01")
    assert s.severity in ("info", "low")
    assert s.summary.endswith("It is in a loan agreement, which names insolvency in its "
                              "definitions and defaults as a matter of course.")
    dip = Document(**{**benchmark.__dict__, "key": "fts:dip",
                      "text": "SENIOR SECURED SUPERPRIORITY DEBTOR-IN-POSSESSION CREDIT "
                              "AGREEMENT. The Borrower entered into insolvency proceedings."})
    s = next(s for s in screened(dip).signals if s.rule_id == "IPXFER-01")
    assert "loan agreement" not in s.rationale


def test_a_first_screen_is_not_scored_as_news():
    """Every document on a first screen is "new" to the store; scored as news,
    Amentum's first screen came out HIGH. The baseline takes the boost back."""
    signals = engine.evaluate_documents(
        [(d, Change(document_key=d.key, source=d.source, kind="new"))
         for d in (holder(), CREDIT_AGREEMENT)], ENTITY, [CONTRACT])
    before = {s.rule_id + s.title: s.score for s in signals}
    listed = Signal(rule_id="SANCTION-02", category="SANCTIONS", severity="high",
                    score=engine.NEW_EVIDENCE_MULTIPLIER * 10, title="Name on a list",
                    rationale="r", evidence="e", source="screening_lists", is_new=True)
    engine.as_baseline(signals + [listed])
    for s in signals:
        assert not s.is_new and not s.change
        assert s.score == pytest.approx(before[s.rule_id + s.title]
                                        / engine.NEW_EVIDENCE_MULTIPLIER, abs=0.01)
        assert s.severity == engine.band(s.score)
    assert listed.severity == "high", "a sanctions match is rated by the match, not the score"


def test_details_extend_beyond_why_flagged():
    s = next(s for s in screened(holder()).signals if s.rule_id == "FOCI-OWNER-01")
    assert "10.1%" in s.summary and "10.1%" not in s.rationale
    assert "SF 328" in s.rationale and "32 CFR 117.11" in s.rationale


def test_first_sentence_does_not_stop_at_inc_or_us():
    assert engine.first_sentence("Acme Holdings, Inc. (13G). Then more.") == \
        "Acme Holdings, Inc. (13G)."
    assert engine.first_sentence("A U.S. Navy award. Then more.") == "A U.S. Navy award."
    assert engine.first_sentence("No full stop") == "No full stop"


# ----------------------------------------------------------------- compound

def test_a_compound_flag_says_both_facts_and_points_to_their_flags():
    finding = screened(holder("SCHEDULE 13D", code="E9"), CREDIT_AGREEMENT)
    compound = next(s for s in finding.signals if s.rule_id == "COMPOUND-01")
    assert compound.title == ("Compound risk: a Cayman Islands connection and IP pledged "
                              "to lenders")
    assert sentences(compound.summary) == 2
    assert compound.summary.startswith("Invesco Ltd., organised in Cayman Islands")
    assert "Intellectual Property Security Agreement" in compound.summary

    text = logical(render.render_text(finding))
    start = re.search(r"\d+\. \[[A-Z]+\] Compound risk", text).start()
    block = text[start:].split("\n\n")[0]
    numbers = {line.split(".")[0].strip(): line for line in text.splitlines()
               if re.match(r"\s+\d+\. \[", line)}
    see = re.search(r"See flags (\d+) and (\d+)\.", block)
    assert see, block
    assert "Beneficial owner" in numbers[see.group(1)]
    assert "IP security agreement" in numbers[see.group(2)]
    assert "Source text:" not in block, "the screen wrote that text; it quotes nothing"


def test_a_passive_holding_is_not_half_of_a_compound_flag():
    """Invesco, organised in Bermuda and run from Atlanta, holds 10% of Amentum
    passively; with an ordinary secured credit facility it made a HIGH notice."""
    finding = screened(holder("SCHEDULE 13G/A"), CREDIT_AGREEMENT)
    rules = {s.rule_id for s in finding.signals}
    assert "FOCI-OWNER-01" in rules and "IPCOL-01" in rules
    assert "COMPOUND-01" not in rules


# -------------------------------------------------------------- the notice

def test_each_flag_reads_why_details_source_reference_basis():
    finding = screened(holder(), CREDIT_AGREEMENT)
    text = logical(render.render_text(finding))
    start = re.search(r"\d+\. \[[A-Z]+\] Beneficial owner of the contractor organised "
                      r"in Bermuda", text).start()
    block = text[start:].split("\n\n")[0].splitlines()
    labels = [line.strip().split(":")[0] + ":" for line in block[1:]
              if re.match(r"     \S", line)]
    assert labels == ["Why flagged:", "Details:", "Source text:", "Reference:", "Basis:"]
    basis = "\n".join(block[block.index(next(x for x in block if "Basis:" in x)):])
    assert "Regulation: 32 CFR 117.11 (foreign ownership, control or influence of a " \
           "cleared contractor) https://www.ecfr.gov/current/title-32/section-117.11" in basis
    assert "Screen rule: FOCI-OWNER-01 (Contract Screener Rules page), which fires when a " \
           "holder of 5% or more" in basis
    assert "correlation |" not in text and "composite score" not in text
    assert "SEC filings read: those of Amentum Holdings, Inc., its parent." in text
    assert render.has_disclaimer(text)


def test_the_notice_says_which_setting_raised_it():
    finding = screened(holder(), CREDIT_AGREEMENT)
    note = setting_note(ScreeningPolicy(), finding.severity, "A finding…", strong=1)
    text = logical(render.render_text(finding, setting=note))
    assert (f"WHY THIS NOTICE WAS RAISED\n  The finding is rated "
            f"{finding.severity.upper()}, and one flag in it is rated MEDIUM or above "
            f"on its own.") in text
    assert "set to raise a notice when at least one flag is rated MEDIUM or above" in text
    assert "2 flags in it are rated HIGH or above on their own" in setting_note(
        ScreeningPolicy(notice_min_severity="high"), "critical", "A finding…", strong=2)
    always = setting_note(ScreeningPolicy(), "low",
                          "Always notify: an award moves to a different contractor.")
    assert always.startswith("Always notify: an award moves") and "Always notify" in always


def test_a_queued_notice_carries_the_setting(tmp_path):
    from foci_screen.jobs import raise_notices
    from foci_screen.store import Store
    store = Store(str(tmp_path / "n.db"), tenant_id="t")
    try:
        finding = screened(holder(), CREDIT_AGREEMENT)
        raised, _ = raise_notices(store, [finding], "run1")
        body = store.get_notice(raised[0])["body_text"]
        assert "WHY THIS NOTICE WAS RAISED" in body and render.has_disclaimer(body)
    finally:
        store.close()


def test_the_html_copy_bolds_the_headings_and_labels():
    text = render.render_text(screened(holder(), CREDIT_AGREEMENT))
    page = render.notice_html(text + "\n     Details:     <script>x</script>")
    assert re.search(r"<strong>\d+\.</strong></td><td [^>]*><strong>\[MEDIUM\] Beneficial "
                     r"owner of the contractor organised in Bermuda</strong>", page)
    for label in ("Why flagged:", "Details:", "Reference:", "Basis:"):
        assert f"<strong>{label}</strong>" in page
    assert "<strong>Source text:</strong>" not in page
    assert "<strong>AFFECTED CONTRACT ACTIONS</strong>" in page
    assert ('<a href="https://www.ecfr.gov/current/title-32/section-117.11">'
            in page)
    assert "<script>" not in page and "&lt;script&gt;" in page


# --------------------------------------------------------------- the layout

def test_a_wrapped_line_starts_under_its_own_column():
    """Each value wraps under its label's value column, each bullet under its
    text, each flag title after its number; nothing runs back to the margin."""
    finding = screened(holder(), CREDIT_AGREEMENT)
    text = render.render_text(finding, setting=setting_note(
        ScreeningPolicy(), finding.severity, "A finding…", strong=1))
    lines = text.split("\n")
    for line in lines:
        if len(line.rstrip()) > render.WIDTH:   # the space after it marks a wrap
            assert len(line.split()) <= 2 and "://" in line, line   # a link, unbroken
    column = None   # where the next line must start, when this one wrapped
    wrapped = 0
    for line in lines:
        if column is not None:
            assert len(line) - len(line.lstrip()) == column, (column, line)
            wrapped += 1
        if not (line.strip() and line.endswith(" ")):
            column = None
        elif column is None:   # a paragraph's first line: after its label, number or mark
            column = len(re.match(r"( {5}(?:Why flagged|Details|Source text|Reference|"
                                  r"Basis): +| +\d+\. | +[-*] | *)", line).group(1))
    assert wrapped > 20
    why = next(line for line in logical(text).split("\n") if "Why flagged: Invesco" in line)
    assert why == ("     Why flagged: Invesco Ltd., organised in Bermuda, reports owning "
                   "10.1% of a class of shares in Amentum Holdings, Inc. (Schedule 13G/A "
                   "filed 2026-05-07). Its Schedule 13G certifies a passive investment.")
    assert render.has_disclaimer(text)


def test_the_html_copy_joins_the_wrapped_lines_and_keeps_the_meant_ones():
    text = render.render_text(screened(holder(), CREDIT_AGREEMENT))
    page = render.notice_html(text)
    assert ("Invesco Ltd., organised in Bermuda, reports owning 10.1% of a class of "
            "shares in Amentum Holdings, Inc.") in page
    # Basis: the regulation and the screen rule stay on lines of their own.
    assert re.search(r"section-117\.11</a><br>Regulation: 32 CFR 117\.8 .*section-117\.8"
                     r"</a><br>Screen rule: FOCI-OWNER-01", page)
    # A reviewer's text with no wrapping marks keeps its line breaks, aligned.
    edited = "  - one step\n    still the first step\n  - two"
    rows = render.notice_html(edited)
    assert "one step<br>still the first step</td>" in rows and rows.count("<tr>") == 2


def test_a_mailbox_name_is_not_a_greeting():
    """FPDS gives an address; the name is read off it. "jgoodwin@…" made
    "Dear Jgoodwin," on the Amentum notice."""
    from foci_screen.models import ContractingOfficer
    for name, greeting in (("Jgoodwin", "Dear Contracting Officer,"),
                           ("Jane Doe", "Dear Jane Doe,"), ("", "Dear Contracting Officer,")):
        officer = ContractingOfficer(name=name, email="x@mail.mil", confidence="high")
        contract = Contract(award_id="A1", piid="A1", award_amount=1.0, officer=officer)
        text = render.render_text(Finding(entity=ENTITY, contracts=[contract], signals=[],
                                          severity="medium", total_score=9.0))
        assert text.startswith(greeting + "\n"), (name, text[:40])


def test_a_link_stops_at_a_closing_quote():
    line = render.notice_line_html('     Source text: "see https://x.example/a."')
    assert '<a href="https://x.example/a">https://x.example/a</a>.&quot;' in line


# ---------------------------------------------------------------- catalogue

def test_every_rule_the_engine_can_raise_is_in_the_catalogue():
    source = pathlib.Path(engine.__file__).read_text(encoding="utf-8")
    ids = set(re.findall(r'"((?:[A-Z]+-)+\d\d)"', source))
    ids |= {f"EDGAR-8K-{code}" for code in engine.EIGHT_K_ITEMS}
    ids |= {rule for rule, *_ in engine.SANCTION_MATCHES.values()}
    # The finance flags take their ids from financials.py's indicators.
    from foci_screen import financials
    ids |= set(re.findall(r'"(FIN-[A-Z]+-\d\d)"',
                          pathlib.Path(financials.__file__).read_text(encoding="utf-8")))
    missing = sorted(i for i in ids if i not in catalogue.RULES)
    assert not missing, missing
    for rule_id, rule in catalogue.RULES.items():
        assert all(k in catalogue.REGULATIONS for k in rule.regulations), rule_id
    for reg in catalogue.REGULATIONS.values():
        assert reg.url.startswith("https://www.ecfr.gov/current/title-"), reg


def test_distress_and_export_lists_cite_their_own_rules():
    distress = {"rule_id": "IPXFER-01", "title": "Insolvency or distress wording found in x"}
    assert [r.cite for r in catalogue.regulations_for(distress)] == \
        ["FAR 52.242-13", "FAR 9.104-1"]
    listed = {"rule_id": "SANCTION-02", "title": "Name on the Commerce Entity List: X"}
    assert [r.cite for r in catalogue.regulations_for(listed)] == ["15 CFR part 744"]
    eight_k = catalogue.basis_lines({"rule_id": "EDGAR-8K-1.01"})
    assert eight_k[0].startswith("Regulation: none on its own")


AUTH = {"X-API-Key": "secret-key"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FOCI_API_KEYS", "acme:secret-key")
    monkeypatch.setenv("FOCI_DB", str(tmp_path / "api.db"))
    monkeypatch.setenv("FOCI_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("FOCI_OUT", str(tmp_path / "out"))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)

    import importlib

    from fastapi.testclient import TestClient

    from foci_screen.api import app as app_module
    importlib.reload(app_module)
    return TestClient(app_module.app), app_module


def test_the_rules_page_says_what_each_rule_checks(client):
    c, app_module = client
    app_module.store_for("acme").set_rule_setting("FOCI-OWNER-01", enabled=True, weight=0.5)
    rows = {r["rule_id"]: r for r in c.get("/v1/rules", headers=AUTH).json()["rules"]}
    row = rows["FOCI-OWNER-01"]
    assert row["fires"].startswith("a holder of 5% or more")
    assert row["regulations"][0]["cite"] == "32 CFR 117.11"
    assert row["weight"] == 0.5
