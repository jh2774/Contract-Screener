"""An established company's ordinary business is not risk (18 November 2026).

Boeing Aerospace Operations was rated MEDIUM on the live site from Boeing's
debt ratios, two routine 8-Ks and its off-balance-sheet commitments; Booz Allen
the same way. The user's reading, after the AFWERX major's: a company that
size, with programmes of record, flagged with nothing in the news means the
rules are reading ordinary business as risk. Those flags are now kept and
shown, rated INFO; what would be news at any size still rates.
"""
from __future__ import annotations

import pytest

from foci_screen.models import Contract, Document, Entity, Signal
from foci_screen.pipeline import Screener
from foci_screen.risk import engine
from foci_screen.store import Store

BOEING = Entity(name="BOEING AEROSPACE OPERATIONS, INC.", uei="QL4CHNKHQQF4",
                cik="0000012927")
AWARDS = [Contract(award_id="A1", piid="FA864925P0001",
                   recipient_name="BOEING AEROSPACE OPERATIONS, INC.",
                   recipient_uei="QL4CHNKHQQF4", award_amount=1_250_000)]
WHY = "BOEING CO reported $66.5 billion in revenue for the year to 2025-12-31"


def finance(indicator: str, level: str, text: str) -> Document:
    return Document(source=engine.FINANCE_SOURCE, key=f"fin:QL4:{indicator}:2025",
                    title=indicator, text=text, doc_type="financial_outlook",
                    meta={"indicator": indicator, "level": level, "company": "BOEING CO"})


def boeing_flags() -> list[Signal]:
    """Boeing's standing flags on the live site, 17 November 2026, made by the rules."""
    ctx = engine.RuleContext(entity=BOEING, contracts=AWARDS)
    eight_k = Document(source="sec_edgar", key="8k:1", title="8-K", text="",
                       doc_type="8-K", published="2026-10-30",
                       meta={"item_codes": ["1.01", "2.03"], "company": "BOEING CO"})
    signals = engine.rule_edgar_8k_items(eight_k, ctx)
    for doc in (finance("FIN-LEVERAGE-01", "medium", "The company owes $47.5 billion, "
                        "7.6x last year's EBITDA ($6.2 billion)."),
                finance("FIN-DSCR-01", "medium", "EBITDA was 0.6x the year's interest "
                        "plus the debt due within a year."),
                finance("FIN-OFFBS-01", "low", "The company reports $5.8 billion in "
                        "purchase commitments.")):
        signals += engine.rule_financial_outlook(doc, ctx)
    return signals


def test_boeing_was_medium_and_is_now_minimal():
    before = engine.build_finding(BOEING, AWARDS, boeing_flags())
    assert before.severity == "medium", "as on the live site"

    after = engine.build_finding(BOEING, AWARDS, engine.as_established(boeing_flags(), WHY))
    assert after.severity == "info" and after.total_score == 0
    assert {s.rule_id for s in after.signals} == {s.rule_id for s in before.signals}, \
        "kept for the record, not removed"
    assert all(WHY in s.rationale for s in after.signals)


def hard(rule_id: str, category: str, severity: str, score: float, **kw) -> Signal:
    return Signal(rule_id=rule_id, category=category, severity=severity, score=score,
                  title=rule_id, rationale="", evidence=rule_id, source="test", **kw)


@pytest.mark.parametrize("signal", [
    hard("EXCL-SAM-01", "SANCTIONS", "high", 24.0),
    hard("SANCTION-01", "SANCTIONS", "critical", 30.0),
    hard("EDGAR-8K-5.01", "FOCI", "medium", 12.0),
    hard("EDGAR-8K-1.03", "IP_TRANSFER", "medium", 10.0),
    hard("EDGAR-8K-2.04", "IP_COLLATERAL", "medium", 9.1),
    hard("FIN-GOING-CONCERN-01", "FINANCE", "medium", 10.0),
    hard("STRUCT-FOREIGN-OWNED-01", "STRUCTURE", "low", 4.0),
    hard("FOCI-OWNER-01", "FOCI", "medium", 10.8, jurisdiction="Cayman Islands"),
    # Passive, but from a country of concern itself.
    Signal(rule_id="FOCI-OWNER-01", category="FOCI", severity="medium", score=10.8,
           title="", rationale="", evidence="SCHEDULE 13G filed by a holder",
           source="sec_edgar", jurisdiction="China"),
])
def test_what_would_be_news_at_any_size_still_rates(signal):
    rated = engine.as_established([signal], WHY)[0]
    assert rated.severity == signal.severity and rated.score > 0
    assert WHY not in rated.rationale


@pytest.mark.parametrize("signal", [
    hard("IPCOL-01", "IP_COLLATERAL", "low", 7.0),
    hard("FOCI-MENTION-01", "FOCI", "low", 5.0, jurisdiction="China"),
    hard("STRUCT-FOREIGN-FUNDING-01", "STRUCTURE", "low", 4.0),
    hard("EDGAR-8K-2.01", "IP_TRANSFER", "low", 7.5),
    Signal(rule_id="FOCI-OWNER-01", category="FOCI", severity="low", score=6.5,
           title="", rationale="", evidence="SCHEDULE 13G filed by Invesco Ltd.",
           source="sec_edgar", jurisdiction="Bermuda"),
])
def test_ordinary_business_is_shown_not_rated(signal):
    rated = engine.as_established([signal], WHY)[0]
    assert (rated.severity, rated.score) == ("info", 0.0)


def test_one_real_flag_among_routine_ones_rates_on_its_own():
    """An exclusion at a large company is rated as an exclusion, not raised
    by its credit agreements."""
    flags = boeing_flags() + [hard("EXCL-SAM-01", "SANCTIONS", "high", 24.0)]
    finding = engine.build_finding(BOEING, AWARDS, engine.as_established(flags, WHY))
    assert finding.severity == "high"
    assert finding.total_score == 24.0


def test_a_small_company_is_rated_as_before():
    """Nothing changes without a reason: Virtuix, Safe Pro and the rest."""
    assert engine.as_established(boeing_flags(), "") == boeing_flags()


# ------------------------------------------------- who counts as established

@pytest.fixture()
def screener(tmp_path):
    s = Screener.__new__(Screener)
    s.store = Store(str(tmp_path / "e.db"), tenant_id="acme")
    yield s
    s.store.close()


def statements(revenue: float | None, **kw) -> dict:
    return {"cik": "0000012927", "statements": {
        "source": "xbrl", "company": "BOEING CO", "year_end": "2025-12-31",
        "figures": {"revenue": revenue}, **kw}}


def test_a_billion_in_revenue_is_established(screener):
    screener.store.save_financials(BOEING.key(), statements(66_517_000_000))
    assert screener._established(BOEING, AWARDS) == WHY


@pytest.mark.parametrize("payload", [
    statements(850_000_000),                    # under the line
    statements(66_517_000_000, stale=True),     # over two years old
    statements(None),                           # no revenue reported
])
def test_not_without_a_current_billion(screener, payload):
    screener.store.save_financials(BOEING.key(), payload)
    assert screener._established(BOEING, AWARDS) == ""


def test_or_a_billion_in_awards_read_for_it(screener):
    """A private prime has no SEC statements; its awards say it."""
    booz = Entity(name="BOOZ ALLEN HAMILTON INC", uei="JCBMLGPE6Z71")
    big = [Contract(award_id=str(i), piid=str(i), recipient_uei="JCBMLGPE6Z71",
                    award_amount=535_179_925) for i in range(20)]
    assert screener._established(booz, big) == \
        "it holds $10.7 billion in the federal awards read for it"
    # Subawards are the prime's report of what it passed on, not this company's.
    subs = [Contract(award_id="s", piid="s", award_amount=5e9, is_subaward=True)]
    assert screener._established(booz, subs) == ""


def test_statements_of_a_registrant_no_longer_linked_do_not_count(screener):
    """Store.financials shows a reading only while the link names its CIK; a
    rejected link takes the size away with it."""
    screener.store.save_financials(BOEING.key(), statements(66_517_000_000))
    screener.store.set_entity_link(BOEING.key(), status="rejected", cik="0000012927",
                                   note="", matched_title="BOEING CO", decided_by="test")
    screener.store.set_entity_link(BOEING.key(), status="confirmed", cik="0000099999",
                                   note="", matched_title="OTHER CO", decided_by="test")
    assert screener._established(BOEING, AWARDS) == ""
