"""A contractor's finances, read for one question: how likely is it to need money soon?

A company short of money has fewer choices about where it comes from. New
loans are usually secured on what the company owns, its patents among them —
an IP lien. New investors, when money is scarce, can include whoever offers,
foreign ones among them — foreign ownership, control or influence. So a
company that will soon need to borrow or sell shares is one whose next
filings are worth watching. This is an outlook, not a finding: nothing here
says a company has done anything, and the flags stay on the site (policy.
SITE_ONLY_CATEGORIES), rated no higher than MEDIUM.

**Public companies.** The SEC publishes every filer's financial statements as
structured data ("company facts", data.sec.gov/api/xbrl). From the latest
annual report (10-K) and the latest balance sheet:

  cash runway       how many months the cash lasts at the year's cash burn
                    (operating cash flow less capital spending), when it burns
  current ratio     what the company owns that turns to cash within a year,
                    against what it owes within a year
  debt to EBITDA    total debt against a year's earnings before interest,
                    tax, depreciation and amortisation: years of earnings to
                    repay it
  interest cover    earnings before interest and tax (EBIT) against interest
  debt service      EBITDA against a year's interest plus the debt that falls
  coverage (DSCR)   due within a year
  debt due          debt falling due within a year, against cash
  off the balance   guarantees, purchase commitments, letters of credit and
  sheet             supplier-finance programmes, which do not show as debt
  convertible debt  loans that can turn into shares, and so lenders into owners

Thresholds are lenders' usual ones, written below where each is used.

**Private companies** publish no statements. What they do publish is their Form
D: when they raised money, how much, and whether by selling shares or by
borrowing. From that: whether the latest raise was a loan or note, and whether
the time since the last raise is longer than the company's own pace — the
sign of a raise to come.

Nothing is read for a company whose financial statements are older than two
years; the card says so instead.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik10}.json"
SOURCE = "financials"
DAY = 24 * 3600
STALE_DAYS = 2 * 365

ANNUAL_FORMS = ("10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A", "10-KT")
INSTANT_FORMS = ANNUAL_FORMS + ("10-Q", "10-Q/A")

# The us-gaap tags each figure is reported under, most usual first. Companies
# move between them over the years; the latest period wins whichever it is.
TAGS = {
    "cash": ["CashAndCashEquivalentsAtCarryingValue",
             "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents", "Cash"],
    "short_term_investments": ["ShortTermInvestments", "MarketableSecuritiesCurrent",
                               "AvailableForSaleSecuritiesDebtSecuritiesCurrent"],
    "current_assets": ["AssetsCurrent"],
    "current_liabilities": ["LiabilitiesCurrent"],
    "debt_combined": ["DebtLongtermAndShorttermCombinedAmount",
                      "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities",
                      "LongTermDebt"],
    "debt_noncurrent": ["LongTermDebtNoncurrent", "LongTermDebtAndCapitalLeaseObligations"],
    "debt_current": ["LongTermDebtCurrent", "DebtCurrent",
                     "LongTermDebtAndCapitalLeaseObligationsCurrent"],
    "short_term_borrowings": ["ShortTermBorrowings", "LinesOfCreditCurrent",
                              "CommercialPaper"],
    "due_12m": ["LongTermDebtMaturitiesRepaymentsOfPrincipalInNextTwelveMonths"],
    "convertible": ["ConvertibleNotesPayable", "ConvertibleNotesPayableCurrent",
                    "ConvertibleDebtNoncurrent", "ConvertibleDebtCurrent", "ConvertibleDebt",
                    "ConvertibleSubordinatedDebt", "ConvertibleSeniorNotesPayable"],
    "equity": ["StockholdersEquity",
               "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"],
    "guarantees": ["GuaranteeObligationsMaximumExposure"],
    "purchase_obligations": ["UnrecordedUnconditionalPurchaseObligationBalanceSheetAmount",
                             "PurchaseObligation"],
    "letters_of_credit": ["LettersOfCreditOutstandingAmount"],
    "supplier_finance": ["SupplierFinanceProgramObligation",
                         "SupplierFinanceProgramObligationCurrent"],
    # A year's flows
    "revenue": ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                "SalesRevenueNet"],
    "ebit": ["OperatingIncomeLoss"],
    "depreciation": ["DepreciationDepletionAndAmortization", "DepreciationAndAmortization",
                     "DepreciationAmortizationAndAccretionNet"],
    "interest": ["InterestExpense", "InterestExpenseNonoperating", "InterestExpenseDebt",
                 "InterestPaidNet"],
    "operating_cash_flow": ["NetCashProvidedByUsedInOperatingActivities"],
    "capex": ["PaymentsToAcquirePropertyPlantAndEquipment"],
}
FLOWS = ("revenue", "ebit", "depreciation", "interest", "operating_cash_flow", "capex")


def _day(text: str) -> date | None:
    try:
        return date.fromisoformat(text[:10])
    except (TypeError, ValueError):
        return None


def _rows(facts: dict, tag: str) -> list[dict]:
    return ((facts.get(tag) or {}).get("units") or {}).get("USD") or []


def _annual_rows(facts: dict, tags: list[str]) -> list[tuple[dict, str]]:
    out = []
    for tag in tags:
        for r in _rows(facts, tag):
            start, end = _day(r.get("start") or ""), _day(r.get("end") or "")
            if not (start and end) or (r.get("form") or "") not in ANNUAL_FORMS:
                continue
            if 330 <= (end - start).days <= 400:
                out.append((r, tag))
    return out


def _latest(rows: list[tuple[dict, str]], tags: list[str], end: str = "") -> dict | None:
    """The newest period's figure, the latest filing's word on it, under the
    most usual tag reporting it. `end`: that period's end exactly."""
    if end:
        rows = [(r, t) for r, t in rows if (r.get("end") or "")[:10] == end]
    if not rows:
        return None
    r, tag = max(rows, key=lambda rt: ((rt[0].get("end") or ""), -tags.index(rt[1]),
                                       (rt[0].get("filed") or "")))
    return {"value": float(r["val"]), "end": r["end"][:10], "tag": tag,
            "form": r.get("form") or "", "filed": r.get("filed") or ""}


def annual(facts: dict, name: str, end: str = "") -> dict | None:
    return _latest(_annual_rows(facts, TAGS[name]), TAGS[name], end)


def instant(facts: dict, name: str) -> dict | None:
    rows = [(r, t) for t in TAGS[name] for r in _rows(facts, t)
            if not r.get("start") and r.get("end") and (r.get("form") or "") in INSTANT_FORMS]
    return _latest(rows, TAGS[name])


def _v(fact: dict | None) -> float | None:
    return fact["value"] if fact else None


def _ratio(a: float | None, b: float | None) -> float | None:
    return round(a / b, 2) if a is not None and b and b > 0 else None


def statements(data: dict | None, now: datetime | None = None) -> dict:
    """The figures and ratios, from a company-facts document. {"source": "none"}
    when there are none, and "stale" when the latest are over two years old."""
    facts = ((data or {}).get("facts") or {}).get("us-gaap") or {}
    if not facts:
        return {"source": "none"}
    now = now or datetime.now(timezone.utc)
    # The year: the newest annual report giving operating income or cash flow.
    year = annual(facts, "ebit") or annual(facts, "operating_cash_flow")
    flows = {}
    if year:
        for name in FLOWS:
            flows[name] = annual(facts, name, year["end"])
    held = {name: instant(facts, name) for name in TAGS if name not in FLOWS}
    balance = held.get("current_assets") or held.get("cash")
    latest_end = max([f["end"] for f in [year, balance] if f] or [""])
    out = {"source": "xbrl", "company": (data or {}).get("entityName") or "",
           "year_end": year["end"] if year else "",
           "balance_sheet_date": balance["end"] if balance else "",
           "figures": {k: _v(v) for k, v in {**flows, **held}.items()},
           "tags": {k: v["tag"] for k, v in {**flows, **held}.items() if v}}
    end = _day(latest_end)
    if not end or (now.date() - end).days > STALE_DAYS:
        out["stale"] = True
        return out
    f = out["figures"]

    debt = _v(held.get("debt_combined"))
    if debt is not None and held["debt_combined"]["tag"] == "LongTermDebt":
        debt += f.get("short_term_borrowings") or 0
    elif debt is None and any(f.get(k) is not None for k in
                              ("debt_noncurrent", "debt_current", "short_term_borrowings")):
        debt = sum(f.get(k) or 0 for k in ("debt_noncurrent", "debt_current",
                                           "short_term_borrowings"))
    ebit, interest = f.get("ebit"), f.get("interest")
    ebitda = ebit + (f.get("depreciation") or 0) if ebit is not None else None
    due = f.get("due_12m") if f.get("due_12m") is not None else f.get("debt_current")
    if due is not None or f.get("short_term_borrowings") is not None:
        due = (due or 0) + (f.get("short_term_borrowings") or 0)
    cash = None
    if f.get("cash") is not None:
        cash = f["cash"] + (f.get("short_term_investments") or 0)
    fcf = None
    if f.get("operating_cash_flow") is not None:
        fcf = f["operating_cash_flow"] - (f.get("capex") or 0)
    off = {k: f.get(k) for k in ("guarantees", "purchase_obligations", "letters_of_credit",
                                 "supplier_finance") if f.get(k)}
    out["ratios"] = {
        "cash": cash,
        "total_debt": debt,
        "ebitda": ebitda,
        "ebitda_without_depreciation": ebit is not None and f.get("depreciation") is None,
        "free_cash_flow": fcf,
        "current_ratio": _ratio(f.get("current_assets"), f.get("current_liabilities")),
        "debt_to_ebitda": _ratio(debt, ebitda),
        "interest_cover": _ratio(ebit, interest),
        "dscr": _ratio(ebitda, (interest or 0) + (due or 0)) if (interest or due) else None,
        "debt_due_12m": due,
        "runway_months": (round(cash / (-fcf / 12), 1)
                          if cash is not None and fcf is not None and fcf < 0 else None),
        "off_balance_sheet": round(sum(off.values()), 2) if off else None,
        "off_balance_sheet_items": off,
        "convertible_debt": f.get("convertible"),
        "equity": f.get("equity"),
    }
    return out


# ------------------------------------------------------------ what it suggests

def _money(v: float | None) -> str:
    if v is None:
        return "an unreported amount"
    a = abs(v)
    text = (f"${a / 1e9:,.1f} billion" if a >= 1e9 else f"${a / 1e6:,.1f} million"
            if a >= 1e6 else f"${a:,.0f}")
    return ("minus " if v < 0 else "") + text


def _x(v: float) -> str:
    return f"{v:,.1f}x"


def indicators(stmt: dict) -> list[dict]:
    """[{id, level, title, summary}] — what the statements suggest about a
    need for money, LOW or MEDIUM; never higher, being forecasts."""
    r = stmt.get("ratios") or {}
    if stmt.get("source") != "xbrl" or stmt.get("stale") or not r:
        return []
    out: list[dict] = []

    def add(rule, level, title, summary):
        out.append({"id": rule, "level": level, "title": title, "summary": summary})

    months = r.get("runway_months")
    if months is not None and months < 24:
        add("FIN-CASH-01", "medium" if months < 12 else "low",
            f"Cash lasts about {months:,.0f} months at last year's burn",
            f"The company spent {_money(-r['free_cash_flow'])} more than it took in last year "
            f"(operating cash flow less capital spending), and holds "
            f"{_money(r['cash'])} in cash and short-term investments: about {months:,.0f} "
            f"months at that rate. Under 12 months a company usually has to raise money "
            f"or borrow within the year.")
    ratio = r.get("current_ratio")
    if ratio is not None and ratio < 1:
        add("FIN-LIQUIDITY-01", "low", f"Owes more within a year than it holds to pay it "
            f"(current ratio {_x(ratio)})",
            f"What the company expects to turn into cash within a year is {_x(ratio)} what it "
            f"owes within a year. Below 1, it relies on new money or credit to pay its bills.")
    debt, ebitda = r.get("total_debt"), r.get("ebitda")
    lev = r.get("debt_to_ebitda")
    if debt and ebitda is not None and ebitda <= 0:
        add("FIN-LEVERAGE-01", "medium", "Debt with no operating earnings to repay it",
            f"The company owes {_money(debt)} and its earnings before interest, tax, "
            f"depreciation and amortisation (EBITDA) were {_money(ebitda)} last year: nothing "
            f"from its operations to repay debt, which then needs new borrowing or investors.")
    elif lev is not None and lev > 4:
        add("FIN-LEVERAGE-01", "medium" if lev > 6 else "low",
            f"Debt is {_x(lev)} a year's earnings (EBITDA)",
            f"The company owes {_money(debt)}, {_x(lev)} last year's EBITDA "
            f"({_money(ebitda)}). Lenders usually treat above 4x as heavily borrowed and "
            f"above 6x as distressed; more debt then comes on harder terms, often secured "
            f"on the company's assets.")
    cover = r.get("interest_cover")
    if cover is not None and cover < 3:
        add("FIN-COVERAGE-01", "medium" if cover < 1.5 else "low",
            f"Earnings cover interest {_x(cover)}",
            f"Operating earnings (EBIT) were {_x(cover)} the year's interest. Below 1.5x a "
            f"company is close to not meeting its interest from earnings; below 3x lenders "
            f"usually want more security.")
    dscr = r.get("dscr")
    if dscr is not None and dscr < 1.25:
        add("FIN-DSCR-01", "medium" if dscr < 1 else "low",
            f"Earnings cover the year's debt payments {_x(dscr)}",
            f"EBITDA was {_x(dscr)} the year's interest plus the debt due within a year "
            f"(the debt service coverage ratio). Lenders usually ask for 1.25x; below 1, "
            f"the payments need new money.")
    due, cash = r.get("debt_due_12m"), r.get("cash")
    if due and cash is not None and due > cash:
        add("FIN-MATURITY-01", "medium", "More debt falls due within a year than it holds in "
            "cash", f"{_money(due)} of debt falls due within a year, against "
            f"{_money(cash)} in cash and short-term investments: it will have to be "
            f"refinanced or repaid from new money.")
    off = r.get("off_balance_sheet")
    base = max(cash or 0, r.get("equity") or 0)
    if off and base and off > 0.25 * base:
        parts = {"guarantees": "guarantees", "purchase_obligations": "purchase commitments",
                 "letters_of_credit": "letters of credit",
                 "supplier_finance": "supplier-finance programmes"}
        what = ", ".join(parts[k] for k in r.get("off_balance_sheet_items") or {})
        add("FIN-OFFBS-01", "low", "Commitments that do not show as debt",
            f"The company reports {_money(off)} in {what} — obligations that are not on its "
            f"balance sheet as debt, against {_money(cash)} in cash. They can call for money "
            f"at short notice.")
    conv = r.get("convertible_debt")
    if conv:
        add("FIN-CONVERT-01", "low", "Loans that can become shares",
            f"The company reports {_money(conv)} in convertible debt: loans its lenders "
            f"can turn into shares, so whoever holds them can become an owner.")
    return out


# ------------------------------------------------------------ going concern
# When a company's auditor, or its management, doubts it can keep going for
# another year, its 10-K or 10-Q must say so (ASC 205-40), in words close to
# "these conditions raise substantial doubt about the Company's ability to
# continue as a going concern". It is the plainest public sign that money is
# needed. Found with EDGAR's full-text search, the filing then read: what is
# quoted is the filing's own sentence, never the search phrase.

GOING_CONCERN_QUERY = '"substantial doubt" "going concern"'
GOING_CONCERN_FORMS = "10-K,10-K/A,10-Q,10-Q/A,20-F"
GOING_CONCERN_MONTHS = 18
_DOUBT = re.compile(r"\bsubstantial\s+doubt\b", re.I)
_LONGEST = 600                         # past this it is a table or headings, not a sentence
# A risk factor's "could raise substantial doubt", not a doubt raised.
_HYPOTHETICAL = re.compile(
    r"\b(could|may|might|would|if)\b(\s+\w+){0,4}\s+(raise|be|exist|cause)", re.I)
_RAISED = re.compile(r"\b(raises?|raised|there is|there was|exists?|existed)\b(\s+\w+){0,2}\s+"
                     r"substantial doubt|substantial doubt (exists|existed|remains)", re.I)
_ALLEVIATED = re.compile(r"alleviat|\bno substantial doubt\b|\bnot raise substantial doubt\b|"
                         r"\bno longer\b[^.]*substantial doubt", re.I)


def going_concern_in(text: str) -> tuple[str, str]:
    """("raised" | "alleviated" | "", the sentence that says so) for a
    filing's text. A doubt raised outweighs one alleviated; a risk factor's
    "could" is neither."""
    best = ("", "")
    for sentence in _doubt_sentences(text or ""):
        # Only what leads up to the doubt decides whether it is a risk
        # factor's "could raise": an auditor's sentence often ends "...any
        # adjustments that might be necessary", which says nothing of it.
        lead = sentence[:sentence.lower().find("substantial doubt")]
        if _ALLEVIATED.search(sentence):
            if not best[0]:
                best = ("alleviated", sentence)
        elif _RAISED.search(sentence) and not _HYPOTHETICAL.search(lead):
            return "raised", sentence
    return best


def _doubt_sentences(text: str):
    """Each sentence that says "substantial doubt" and "going concern", once.
    Found from the phrase outwards, a few hundred characters either way: a
    10-K runs to megabytes, and a pattern that scanned for whole sentences
    would read its tables over and over."""
    seen = set()
    for m in _DOUBT.finditer(text):
        back = max(text.rfind(c, max(0, m.start() - _LONGEST), m.start()) for c in ".!?")
        ahead = [i for i in (text.find(c, m.end(), m.end() + _LONGEST) for c in ".!?")
                 if i != -1]
        if not ahead:
            continue
        sentence = " ".join(text[back + 1:min(ahead) + 1].split())
        if len(sentence) > _LONGEST or sentence in seen:
            continue
        seen.add(sentence)
        if "going concern" in sentence.lower():
            yield sentence


def going_concern(filings: list) -> dict | None:
    """The newest filing that says so, from documents the full-text search
    returned (each with the filing's own text): {kind, sentence, form, filed,
    url}, or None."""
    for doc in sorted(filings or [], key=lambda d: d.published or "", reverse=True):
        kind, sentence = going_concern_in(doc.text)
        if kind:
            return {"kind": kind, "sentence": sentence, "form": doc.doc_type or "",
                    "filed": doc.published or "", "url": doc.url or ""}
    return None


def going_concern_indicator(found: dict | None) -> list[dict]:
    if not found:
        return []
    if found["kind"] == "raised":
        return [{"id": "FIN-GOING-CONCERN-01", "level": "medium",
                 "title": "Its filings doubt it can keep going another year",
                 "summary": f"The company's {found['form']} filed {found['filed']} says: "
                            f"“{found['sentence'][:420]}” A company whose own "
                            f"filings doubt it can continue for a year needs new money soon, "
                            f"and has little choice over where it comes from."}]
    return [{"id": "FIN-GOING-CONCERN-01", "level": "low",
             "title": "Its filings raised a doubt it could keep going, then set it aside",
             "summary": f"The company's {found['form']} filed {found['filed']} says: "
                        f"“{found['sentence'][:420]}” The doubt was raised and then "
                        f"answered by its plans — which usually means new money it expects "
                        f"to raise or borrow."}]


# ------------------------------------------------------------ private companies

def _months(a: date, b: date) -> float:
    return (b - a).days / 30.44


def form_d(snapshot: dict | None, now: datetime | None = None) -> dict:
    """What a private company's Form D notices say about its money: its raises,
    the latest, how long since, and its pace."""
    filings = [f for f in (snapshot or {}).get("filings") or [] if f.get("read_ok", True)]
    if not filings:
        return {"source": "none"}
    now = now or datetime.now(timezone.utc)
    raises = sorted((f for f in filings if f.get("form") == "D" and not f.get("amends")),
                    key=lambda f: f.get("filed") or "")
    latest = raises[-1] if raises else max(filings, key=lambda f: f.get("filed") or "")
    days = [d for d in (_day(f.get("filed") or "") for f in raises) if d]
    gaps = [_months(a, b) for a, b in zip(days, days[1:], strict=False)]
    pace = sorted(gaps)[len(gaps) // 2] if gaps else None
    last = _day(latest.get("filed") or "")
    sold, aim = latest.get("amount_sold"), latest.get("offering_amount")
    return {"source": "form_d", "company": (snapshot or {}).get("name") or "",
            "raises": len(raises), "latest_filed": latest.get("filed") or "",
            "latest_amount": sold, "latest_aim": aim,
            "still_raising": bool(aim and sold is not None and sold < aim
                                  and not latest.get("offering_indefinite")),
            "latest_securities": latest.get("securities") or [],
            "months_since": round(_months(last, now.date()), 1) if last else None,
            "pace_months": round(pace, 1) if pace is not None else None,
            "total_raised": sum(f.get("amount_sold") or 0 for f in raises)}


def form_d_indicators(fd: dict) -> list[dict]:
    if fd.get("source") != "form_d":
        return []
    out = []
    kinds = " ".join(fd.get("latest_securities") or [])
    if "debt" in kinds and (fd.get("months_since") or 99) <= 24:
        out.append({"id": "FIN-RAISE-01", "level": "low",
                    "title": "Its latest raise was a loan or note",
                    "summary": f"The company's latest Form D ({fd['latest_filed']}) sells "
                               f"loans or notes (debt)"
                               + (", with options or warrants" if "option" in kinds else "")
                               + ". Notes of that kind often turn into shares, and loans are "
                                 "often secured on what the company owns."})
    since, pace = fd.get("months_since"), fd.get("pace_months")
    if fd.get("raises", 0) >= 2 and since is not None and pace is not None \
            and since > max(18, 1.25 * pace):
        out.append({"id": "FIN-RAISE-02", "level": "low",
                    "title": "Due to raise money again, by its own pace",
                    "summary": f"The company has raised money {fd['raises']} times, about "
                               f"every {pace:,.0f} months; its last Form D was "
                               f"{since:,.0f} months ago ({fd['latest_filed']}). A company "
                               f"that raises at a pace usually needs to again before long."})
    return out


# ------------------------------------------------------------------ the screen

def fetch(http, cik: str) -> dict | None:
    """The SEC's company facts for a CIK, or None (none filed, or no answer)."""
    try:
        cik10 = str(int(str(cik).strip())).zfill(10)
    except ValueError:
        return None
    resp = http.get(FACTS_URL.format(cik10=cik10), cache_ttl=DAY, timeout=60, max_retries=2)
    if resp.get("status") != 200:
        return None
    return resp.get("json")


def going_concern_since(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    return (now - timedelta(days=GOING_CONCERN_MONTHS * 30)).strftime("%Y-%m-%d")


def outlook(facts: dict | None, snapshot: dict | None, cik: str = "",
            now: datetime | None = None, filings: list | None = None) -> dict:
    """Everything the card shows and the flags come from: the statements when
    there are any, else the Form D record; and a going-concern doubt in
    `filings`, the full-text search's 10-Ks and 10-Qs."""
    stmt = statements(facts, now)
    found = indicators(stmt)
    fd = form_d(snapshot, now)
    if stmt.get("source") != "xbrl" or stmt.get("stale"):
        found += form_d_indicators(fd)
    doubt = going_concern(filings)
    found += going_concern_indicator(doubt)
    return {"cik": cik, "statements": stmt, "form_d": fd, "going_concern": doubt,
            "indicators": found}


def documents(result: dict, key: str) -> list:
    """One document per indicator, keyed by the period it was read for: the
    same reading of the same year is not news; a new year's is."""
    from .models import Document
    stmt, fd = result.get("statements") or {}, result.get("form_d") or {}
    doubt = result.get("going_concern") or {}
    period = stmt.get("balance_sheet_date") or stmt.get("year_end") or fd.get("latest_filed")
    who = stmt.get("company") or fd.get("company") or ""
    company_url = (f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK="
                   f"{result['cik']}" if result.get("cik") else "")
    out = []
    for i in result.get("indicators") or []:
        # A going-concern doubt is the filing's, dated by it; the rest are
        # readings of a period.
        when = doubt.get("filed") if i["id"] == "FIN-GOING-CONCERN-01" else period
        # Where it is read from, for the flag to say: the doubt names its
        # filing already.
        origin = ("" if i["id"] == "FIN-GOING-CONCERN-01" else
                  f"From the Form D notices of {who}." if i["id"].startswith("FIN-RAISE")
                  else f"From the financial statements of {who}.") if who else ""
        out.append(Document(
            source=SOURCE, key=f"fin:{key}:{i['id']}:{when}", title=i["title"],
            text=i["summary"], published=when or "", doc_type="financial_outlook",
            url=(doubt.get("url") or company_url) if i["id"] == "FIN-GOING-CONCERN-01"
            else company_url,
            meta={"indicator": i["id"], "level": i["level"], "company": who,
                  "period": when or "", "origin": origin}))
    return out
