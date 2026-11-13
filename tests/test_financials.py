"""How likely a contractor is to need money soon (financials.py): ratios from
the SEC's structured statements for a public company, the Form D record for a
private one. Forecasts, never above MEDIUM, and on the site only."""
from __future__ import annotations

import importlib
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from foci_screen import financials as fin
from foci_screen.models import Change, Entity
from foci_screen.risk import engine
from foci_screen.store import Store

NOW = datetime(2026, 11, 13, tzinfo=timezone.utc)
FY = ("2025-01-01", "2025-12-31")
BS = "2026-09-30"


def year(val, start=FY[0], end=FY[1], form="10-K", filed="2026-02-20"):
    return {"start": start, "end": end, "val": val, "form": form, "fp": "FY",
            "filed": filed}


def at(val, end=BS, form="10-Q", filed="2026-11-05"):
    return {"end": end, "val": val, "form": form, "filed": filed}


def facts(**tags):
    return {"entityName": "ACME DYNAMICS INC", "facts": {"us-gaap": {
        tag: {"units": {"USD": rows}} for tag, rows in tags.items()}}}


STRAINED = facts(
    OperatingIncomeLoss=[year(8e6)], DepreciationDepletionAndAmortization=[year(2e6)],
    InterestExpense=[year(6e6)], NetCashProvidedByUsedInOperatingActivities=[year(-15e6)],
    PaymentsToAcquirePropertyPlantAndEquipment=[year(5e6)],
    CashAndCashEquivalentsAtCarryingValue=[at(18e6)], AssetsCurrent=[at(40e6)],
    LiabilitiesCurrent=[at(50e6)], LongTermDebt=[at(70e6)],
    LongTermDebtMaturitiesRepaymentsOfPrincipalInNextTwelveMonths=[at(25e6)],
    GuaranteeObligationsMaximumExposure=[at(9e6)], ConvertibleNotesPayable=[at(20e6)],
    StockholdersEquity=[at(12e6)])

HEALTHY = facts(
    OperatingIncomeLoss=[year(50e6)], DepreciationDepletionAndAmortization=[year(10e6)],
    InterestExpense=[year(2e6)], NetCashProvidedByUsedInOperatingActivities=[year(45e6)],
    PaymentsToAcquirePropertyPlantAndEquipment=[year(5e6)],
    CashAndCashEquivalentsAtCarryingValue=[at(80e6)], AssetsCurrent=[at(150e6)],
    LiabilitiesCurrent=[at(60e6)], LongTermDebt=[at(40e6)],
    LongTermDebtMaturitiesRepaymentsOfPrincipalInNextTwelveMonths=[at(5e6)],
    StockholdersEquity=[at(200e6)])


def test_the_ratios_from_the_statements():
    r = fin.statements(STRAINED, NOW)["ratios"]
    assert r["ebitda"] == 10e6 and r["total_debt"] == 70e6
    assert r["debt_to_ebitda"] == 7.0
    assert r["interest_cover"] == round(8 / 6, 2)
    assert r["dscr"] == round(10 / (6 + 25), 2)
    assert r["current_ratio"] == 0.8
    assert r["free_cash_flow"] == -20e6
    assert r["runway_months"] == round(18e6 / (20e6 / 12), 1)      # about 10.8 months
    assert r["off_balance_sheet"] == 9e6 and r["convertible_debt"] == 20e6


def test_each_line_and_its_rating():
    found = {i["id"]: i["level"] for i in fin.indicators(fin.statements(STRAINED, NOW))}
    assert found == {"FIN-CASH-01": "medium", "FIN-LIQUIDITY-01": "low",
                     "FIN-LEVERAGE-01": "medium", "FIN-COVERAGE-01": "medium",
                     "FIN-DSCR-01": "medium", "FIN-MATURITY-01": "medium",
                     "FIN-OFFBS-01": "low", "FIN-CONVERT-01": "low"}
    assert all(i["level"] in ("low", "medium") for i in fin.indicators(
        fin.statements(STRAINED, NOW))), "forecasts are never rated above medium"


def test_a_healthy_company_suggests_nothing():
    assert fin.indicators(fin.statements(HEALTHY, NOW)) == []


def test_debt_with_no_earnings_to_set_against_it():
    losing = facts(OperatingIncomeLoss=[year(-4e6)], CashAndCashEquivalentsAtCarryingValue=[
        at(30e6)], LongTermDebt=[at(10e6)])
    [lev] = [i for i in fin.indicators(fin.statements(losing, NOW))
             if i["id"] == "FIN-LEVERAGE-01"]
    assert lev["level"] == "medium" and "nothing from its operations" in lev["summary"]


def test_the_latest_period_wins_whichever_tag_reports_it():
    moved = facts(Revenues=[year(10e6, "2023-01-01", "2023-12-31", filed="2024-02-01")],
                  RevenueFromContractWithCustomerExcludingAssessedTax=[year(30e6)],
                  OperatingIncomeLoss=[year(1e6)])
    assert fin.statements(moved, NOW)["figures"]["revenue"] == 30e6


def test_statements_over_two_years_old_are_not_judged():
    old = facts(OperatingIncomeLoss=[year(-9e6, "2021-01-01", "2021-12-31")],
                CashAndCashEquivalentsAtCarryingValue=[at(1e6, "2021-12-31", "10-K")])
    stmt = fin.statements(old, NOW)
    assert stmt["stale"] is True and fin.indicators(stmt) == []


def test_a_quarter_is_not_a_year():
    quarter = facts(OperatingIncomeLoss=[year(1e6, "2026-07-01", "2026-09-30", form="10-Q")])
    assert fin.statements(quarter, NOW)["year_end"] == ""


# ------------------------------------------------------------ private companies

def filing(filed, sold, securities, form="D", amends=""):
    return {"accession": filed, "form": form, "filed": filed, "amends": amends,
            "read_ok": True, "amount_sold": sold, "offering_amount": sold * 2,
            "securities": securities}


PRIVATE = {"name": "ACME DYNAMICS INC", "filings": [
    filing("2025-01-15", 5e6, ["loans or notes (debt)", "options or warrants"]),
    filing("2024-03-01", 8e6, ["shares (equity)"]),
    filing("2023-04-01", 3e6, ["shares (equity)"]),
    filing("2025-06-01", 5e6, ["loans or notes (debt)"], form="D/A", amends="2025-01-15"),
]}


def test_a_private_companys_form_d_record():
    fd = fin.form_d(PRIVATE, NOW)
    assert (fd["raises"], fd["latest_filed"], fd["total_raised"]) == (3, "2025-01-15", 16e6)
    assert fd["pace_months"] == pytest.approx(11, abs=0.6)
    assert fd["months_since"] == pytest.approx(22, abs=0.6)
    found = {i["id"] for i in fin.form_d_indicators(fd)}
    assert found == {"FIN-RAISE-01", "FIN-RAISE-02"}


def test_statements_come_first_and_the_form_d_stands_in_for_them():
    with_statements = fin.outlook(HEALTHY, PRIVATE, "1", NOW)
    assert with_statements["indicators"] == [], "the statements say nothing is needed"
    without = fin.outlook(None, PRIVATE, "1", NOW)
    assert {i["id"] for i in without["indicators"]} == {"FIN-RAISE-01", "FIN-RAISE-02"}
    assert all("From the Form D notices of ACME DYNAMICS INC." in s.summary
               for s in flags(without)), "not its financial statements: it has none"


# ------------------------------------------------------------------ the flags

def flags(result):
    docs = fin.documents(result, "UEI1")
    return engine.evaluate_documents(
        [(d, Change(document_key=d.key, source=d.source, kind="new")) for d in docs],
        Entity(name="ACME DYNAMICS INC"), [])


def test_the_flags_are_finance_and_nothing_else():
    signals = flags(fin.outlook(STRAINED, None, "1", NOW))
    assert {s.category for s in signals} == {"FINANCE"}, \
        "'debt' and 'convertible' in a summary are not a filing about them"
    assert max(s.severity for s in signals) in ("medium", "low")
    cash = next(s for s in signals if s.rule_id == "FIN-CASH-01")
    assert "From the financial statements of ACME DYNAMICS INC" in cash.summary
    assert "a forecast, not a finding" in cash.rationale.lower()
    after = engine.as_baseline(flags(fin.outlook(STRAINED, None, "1", NOW)))
    assert {s.rule_id: s.severity for s in after}["FIN-CASH-01"] == "medium", \
        "a first screen keeps the rating"


def test_a_forecast_takes_a_company_to_medium_at_most():
    """Eight flags agreeing would lift a finding a band; for a forecast they
    may not take it past MEDIUM. Evidence beside them still rates as ever."""
    signals = flags(fin.outlook(STRAINED, None, "1", NOW))
    assert engine.build_finding(Entity(name="ACME"), [], signals).severity == "medium"
    from foci_screen.models import Signal
    sanctioned = Signal(rule_id="SANCTION-01", category="SANCTIONS", severity="critical",
                        score=31.2, title="t", rationale="r", evidence="e",
                        source="screening_lists")
    assert engine.build_finding(Entity(name="ACME"), [], signals + [sanctioned]).severity \
        == "critical"


def test_a_new_year_is_news_and_the_same_year_is_not():
    a = {d.key for d in fin.documents(fin.outlook(STRAINED, None, "1", NOW), "UEI1")}
    # The next filing moves the whole balance sheet on.
    later = facts(**{k: [{**r, "end": "2026-12-31", "filed": "2027-02-20"} if "start" not in r
                         else r for r in v["units"]["USD"]]
                     for k, v in STRAINED["facts"]["us-gaap"].items()})
    b = {d.key for d in fin.documents(fin.outlook(later, None, "1", NOW), "UEI1")}
    again = {d.key for d in fin.documents(fin.outlook(STRAINED, None, "1", NOW), "UEI1")}
    assert again == a, "the same reading is the same document"
    assert a and a != b


def test_they_stay_on_the_site():
    from foci_screen import jobs
    from foci_screen import policy as pol
    from foci_screen.models import Finding
    signals = flags(fin.outlook(STRAINED, None, "1", NOW))
    finding = Finding(entity=Entity(name="ACME"), signals=signals, contracts=[],
                      total_score=30, severity="high", run_id="r")
    assert jobs.for_notice(finding).signals == []
    assert pol.decide_notice("high", signals, pol.ScreeningPolicy(), set()).raise_notice \
        is False


# ------------------------------------------------------------------ the screen

def test_the_screen_reads_them_and_keeps_the_reading(tmp_path):
    from test_screening_quality import bare_screener

    from foci_screen.pipeline import ScreenOptions
    store = Store(str(tmp_path / "f.db"), tenant_id="default")
    asked = []

    def get(url, **kw):
        asked.append(url)
        return {"status": 200, "json": STRAINED}
    screener = bare_screener(http=SimpleNamespace(get=get),
                             edgar=SimpleNamespace(recent_filings=lambda cik, limit: [],
                                                   full_text_search=lambda *a, **k: [],
                                                   ownership_filings=lambda cik: []),
                             iapd=SimpleNamespace(find_adviser=lambda *a, **k: []))
    screener.store = store
    coverage: dict = {}
    docs = screener._gather(Entity(name="ACME DYNAMICS INC", uei="UEI1", cik="320193"),
                            ScreenOptions(agency="x", skip_web=True,
                                          fetch_filing_bodies=False),
                            lambda m: None, coverage)
    assert asked == [fin.FACTS_URL.format(cik10="0000320193")]
    assert coverage["The company's finances"] == "checked"
    assert {d.meta["indicator"] for d in docs if d.source == "financials"} >= {"FIN-CASH-01"}
    kept = store.financials("UEI1")
    assert kept["statements"]["ratios"]["debt_to_ebitda"] == 7.0 or kept["statements"].get(
        "stale")

    coverage = {}
    screener._gather(Entity(name="SMALL CO", uei="UEI2"), ScreenOptions(
        agency="x", skip_web=True), lambda m: None, coverage)
    assert coverage["The company's finances"].startswith("not checked: no SEC record")
    store.close()


def test_the_reading_is_on_the_page(tmp_path, monkeypatch):
    for name in ("DATABASE_URL", "REDIS_URL"):
        monkeypatch.delenv(name, raising=False)
    for k, v in {"FOCI_DB": str(tmp_path / "a.db"), "FOCI_CACHE": str(tmp_path / "c"),
                 "FOCI_OUT": str(tmp_path / "o"), "FOCI_PUBLIC": "true",
                 "FOCI_API_KEYS": "default:admin-key"}.items():
        monkeypatch.setenv(k, v)
    from foci_screen.api import app as app_module
    importlib.reload(app_module)
    c = TestClient(app_module.app)
    assert c.get("/v1/entities/UEI1/financials").json()["read"] is False
    app_module.store_for("default").save_financials("UEI1", fin.outlook(STRAINED, None, "1",
                                                                         NOW))
    body = c.get("/v1/entities/UEI1/financials").json()
    assert body["read"] is True and body["statements"]["source"] == "xbrl"
    assert {i["id"] for i in body["indicators"]} >= {"FIN-MATURITY-01"}


# ------------------------------------------------------------ going concern

AUDITOR = ("The accompanying financial statements have been prepared assuming that the "
           "Company will continue as a going concern. As discussed in Note 2, the Company has "
           "suffered recurring losses from operations and has a net capital deficiency that "
           "raise substantial doubt about its ability to continue as a going concern. The "
           "financial statements do not include any adjustments that might result from the "
           "outcome of this uncertainty.")
ONE_SENTENCE = ("These conditions raise substantial doubt about the Company's ability to "
                "continue as a going concern within one year after the date that the financial "
                "statements are issued, and the financial statements do not include any "
                "adjustments that might be necessary should the Company be unable to continue.")
RISK_FACTOR = ("If we are unable to raise additional capital, there could be substantial doubt "
               "about our ability to continue as a going concern. Our auditors may issue an "
               "opinion that raises substantial doubt about our ability to continue as a going "
               "concern.")
ALLEVIATED = ("Management's plans, including the credit facility entered into in May, "
              "alleviate the substantial doubt about the Company's ability to continue as a "
              "going concern.")


@pytest.mark.parametrize("text,kind", [
    (AUDITOR, "raised"),
    (ONE_SENTENCE, "raised"),          # "might be necessary" after the doubt says nothing
    (RISK_FACTOR, ""),                 # a risk factor's "could", and "may issue"
    (ALLEVIATED, "alleviated"),
    (ALLEVIATED + " " + AUDITOR, "raised"),
    ("Nothing here about it.", ""),
])
def test_a_doubt_raised_is_told_from_one_imagined(text, kind):
    found, sentence = fin.going_concern_in(text)
    assert found == kind
    if kind == "raised":
        assert sentence.startswith(("As discussed in Note 2", "These conditions"))
        assert "prepared assuming" not in sentence, "the sentence, not the paragraph"


def test_a_long_filing_is_read_from_the_phrase_outwards():
    """A 10-K's tables run for pages without a full stop."""
    text = "Revenue 1 2 3 Cost 4 5 6 " * 40_000 + AUDITOR + " substantial doubt " * 3
    assert fin.going_concern_in(text)[0] == "raised"


def filed(text, when, form="10-K", acc="0001-26-1"):
    from foci_screen.models import Document
    return Document(source="sec_edgar", key=f"fts:{acc}", title="ACME 10-K", text=text,
                    published=when, doc_type=form,
                    url=f"https://www.sec.gov/Archives/edgar/data/1/{acc}.htm")


def test_the_newest_filing_that_says_so_and_its_flag():
    doubt = fin.going_concern([filed(AUDITOR, "2025-03-01", acc="a"),
                               filed(RISK_FACTOR, "2026-08-10", "10-Q", acc="b"),
                               filed(ONE_SENTENCE, "2026-05-09", "10-Q", acc="c")])
    assert (doubt["kind"], doubt["form"], doubt["filed"]) == ("raised", "10-Q", "2026-05-09")
    result = fin.outlook(HEALTHY, None, "1", NOW, filings=[filed(ONE_SENTENCE, "2026-05-09",
                                                                  "10-Q", acc="c")])
    [signal] = flags(result)
    assert (signal.rule_id, signal.severity, signal.category) == \
        ("FIN-GOING-CONCERN-01", "medium", "FINANCE")
    assert "These conditions raise substantial doubt" in signal.summary
    assert "financial statements of" not in signal.summary, "it names its own filing"
    assert signal.source_url.endswith("/c.htm"), "the filing itself"
    eased = fin.outlook(HEALTHY, None, "1", NOW, filings=[filed(ALLEVIATED, "2026-08-10")])
    assert [(s.rule_id, s.severity) for s in flags(eased)] == [("FIN-GOING-CONCERN-01", "low")]
    assert fin.going_concern_since(NOW) == "2025-05-22", "a year and a half back"


def test_the_screen_searches_its_own_filings_for_it(tmp_path):
    from test_screening_quality import bare_screener

    from foci_screen.pipeline import ScreenOptions
    store = Store(str(tmp_path / "g.db"), tenant_id="default")
    asked, answered = [], [True]

    def search(name, **kw):
        asked.append(kw)
        if "report" in kw:
            kw["report"]["answered"] = answered[0]
        return [filed(AUDITOR, "2026-03-02")] if answered[0] else []
    screener = bare_screener(http=SimpleNamespace(get=lambda url, **kw: {"status": 404}),
                             edgar=SimpleNamespace(recent_filings=lambda cik, limit: [],
                                                   full_text_search=search,
                                                   ownership_filings=lambda cik: []),
                             iapd=SimpleNamespace(find_adviser=lambda *a, **k: []))
    screener.store = store
    docs = screener._gather(Entity(name="ACME DYNAMICS INC", uei="UEI1", cik="320193"),
                            ScreenOptions(agency="x", skip_web=True, fetch_filing_bodies=False),
                            lambda m: None, {})
    [ours] = [kw for kw in asked if kw.get("queries") == [fin.GOING_CONCERN_QUERY]]
    assert ours["cik"] == "320193" and ours["forms"] == fin.GOING_CONCERN_FORMS
    assert ours["since"] == fin.going_concern_since()
    kept = store.financials("UEI1")
    assert kept["going_concern"]["kind"] == "raised" and kept["going_concern_checked"] is True
    assert "FIN-GOING-CONCERN-01" in {d.meta.get("indicator") for d in docs}

    # EDGAR did not answer: the card must not say none of its filings doubts it.
    answered[0] = False
    screener._gather(Entity(name="ACME DYNAMICS INC", uei="UEI1", cik="320193"),
                     ScreenOptions(agency="x", skip_web=True, fetch_filing_bodies=False),
                     lambda m: None, {})
    kept = store.financials("UEI1")
    assert kept["going_concern"] is None and kept["going_concern_checked"] is False
    store.close()


def test_the_search_says_whether_edgar_answered():
    from foci_screen.connectors.sec_edgar import EdgarConnector
    hit = {"_id": "0001-26-000001:q.htm", "_source": {"ciks": ["0000320193"],
                                                      "file_date": "2026-05-09",
                                                      "form": "10-Q"}}
    for search_status, body_status, answered in ((200, 200, True), (403, 200, False),
                                                 (200, 404, False)):
        def get(url, params=None, _s=search_status, _b=body_status, **kw):
            if params is not None:
                return {"status": _s, "json": {"hits": {"hits": [hit]}} if _s == 200 else None}
            return {"status": _b, "text": f"<p>{ONE_SENTENCE}</p>" if _b == 200 else ""}
        report: dict = {}
        docs = EdgarConnector(SimpleNamespace(get=get)).full_text_search(
            "ACME", cik="320193", queries=[fin.GOING_CONCERN_QUERY], report=report)
        assert report["answered"] is answered, (search_status, body_status)
        assert bool(docs) is (search_status == body_status == 200)
