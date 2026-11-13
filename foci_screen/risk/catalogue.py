"""What each rule checks, and the regulation it bears on.

A notice's "Basis" line used to read "correlation | rule COMPOUND-01": the
screen's own source and rule names, which mean nothing to a contracting
officer. Each rule is set out here once, in words: what makes it fire (the
same rule, under the same id, as on the site's Rules page, where it can be
weighted or switched off) and the regulation that makes the finding matter.

The regulations are the ones that make a finding worth a contracting
officer's time, not violations: owning shares from Bermuda breaks no rule, and
the screen cannot tell whether the contractor told DCSA. Each citation was
checked against eCFR's text; the links are eCFR's own, short form.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Regulation:
    cite: str        # "32 CFR 117.11"
    subject: str     # what it is about, in a few words
    url: str

    def line(self) -> str:
        return f"{self.cite} ({self.subject}) {self.url}"


def _ecfr(title: int, section: str) -> str:
    kind = "subpart" if section.startswith("subpart-") else "section"
    return (f"https://www.ecfr.gov/current/title-{title}/"
            + (section if kind == "subpart" else f"section-{section}"))


REGULATIONS: dict[str, Regulation] = {
    "foci": Regulation("32 CFR 117.11", "foreign ownership, control or influence of a "
                       "cleared contractor", _ecfr(32, "117.11")),
    "reporting": Regulation("32 CFR 117.8", "a cleared contractor reports changes in "
                            "ownership or control to DCSA", _ecfr(32, "117.8")),
    "novation": Regulation("FAR 42.1204", "novation when a contract passes to another "
                           "company", _ecfr(48, "42.1204")),
    "bankruptcy": Regulation("FAR 52.242-13", "the contractor tells the contracting "
                             "officer within five days of a bankruptcy filing",
                             _ecfr(48, "52.242-13")),
    "responsibility": Regulation("FAR 9.104-1", "a contractor must have the financial "
                                 "resources to perform", _ecfr(48, "9.104-1")),
    "data": Regulation("DFARS 252.227-7013", "Government rights in technical data",
                       _ecfr(48, "252.227-7013")),
    "software": Regulation("DFARS 252.227-7014", "Government rights in computer software",
                           _ecfr(48, "252.227-7014")),
    "patents": Regulation("DFARS 252.227-7038", "the Government's licence in inventions "
                          "made under the contract", _ecfr(48, "252.227-7038")),
    "exclusion": Regulation("FAR 9.405", "no new awards to an excluded contractor",
                            _ecfr(48, "9.405")),
    "exclusion-current": Regulation("FAR 9.405-1", "contracts already in place with an "
                                    "excluded contractor", _ecfr(48, "9.405-1")),
    "sanctions": Regulation("FAR 52.225-13", "no supplies or services from sanctioned "
                            "persons", _ecfr(48, "52.225-13")),
    "export": Regulation("15 CFR part 744", "export licences for listed end users",
                         "https://www.ecfr.gov/current/title-15/part-744"),
    "adversaries": Regulation("15 CFR 791.4", "the foreign adversaries of the United States",
                              _ecfr(15, "791.4")),
    "itar": Regulation("22 CFR 127.7", "debarment from exporting defence articles",
                       _ecfr(22, "127.7")),
    "foreign-government": Regulation("DFARS 252.209-7002", "disclosure of ownership or "
                                     "control by a foreign government",
                                     _ecfr(48, "252.209-7002")),
    "fms": Regulation("DFARS subpart 225.73", "acquisitions for Foreign Military Sales",
                      _ecfr(48, "subpart-225.73")),
}


@dataclass(frozen=True)
class Rule:
    fires: str                   # what makes it fire, after "fires when"
    regulations: tuple[str, ...] = ()


_8K = "an 8-K filed with the SEC reports "
RULES: dict[str, Rule] = {
    "FOCI-OWNER-01": Rule("a holder of 5% or more of the company's shares (Schedule 13D or "
                          "13G) gives a place of organisation on the screen's list of "
                          "foreign jurisdictions", ("foci", "reporting")),
    "FOCI-IAPD-01": Rule("an SEC-registered investment adviser holding the contractor has "
                         "its office in a listed foreign jurisdiction", ("foci",)),
    "FOCI-JURIS-01": Rule("a listed foreign jurisdiction is named within about a paragraph "
                          "of ownership or investment wording", ("foci", "reporting")),
    "FOCI-JURIS-02": Rule("new text describes an ownership or control event at a contractor "
                          "whose documents already name a listed foreign jurisdiction",
                          ("reporting", "foci")),
    "FOCI-MENTION-01": Rule("a listed foreign jurisdiction is named with no ownership "
                            "wording nearby", ("foci",)),
    "COMPOUND-01": Rule("a foreign-ownership flag and an IP flag, each rated MEDIUM or "
                        "higher, are on the same contractor", ("foci", "data")),
    "IPCOL-01": Rule("a document names an IP security agreement, or uses secured-lending "
                     "wording (scored lower when no IP agreement is named)",
                     ("data", "patents")),
    "IPCOL-USPTO-01": Rule("USPTO has a security interest recorded against the "
                           "contractor's patents", ("patents",)),
    "IPXFER-01": Rule("a document names an IP sale, assignment or exclusive licence, or "
                      "uses insolvency wording", ("data", "patents")),
    "EDGAR-8K-5.01": Rule(_8K + "Item 5.01, a change in control", ("reporting", "novation")),
    "EDGAR-8K-1.03": Rule(_8K + "Item 1.03, bankruptcy or receivership",
                          ("bankruptcy", "responsibility")),
    "EDGAR-8K-2.01": Rule(_8K + "Item 2.01, significant assets bought or sold",
                          ("novation", "data")),
    "EDGAR-8K-2.03": Rule(_8K + "Item 2.03, a significant new debt", ("responsibility",)),
    "EDGAR-8K-2.04": Rule(_8K + "Item 2.04, a debt accelerated or increased",
                          ("responsibility",)),
    "EDGAR-8K-3.02": Rule(_8K + "Item 3.02, shares sold outside a registered offering",
                          ("foci",)),
    "EDGAR-8K-1.01": Rule(_8K + "Item 1.01, a significant agreement signed"),
    "SANCTION-01": Rule("the name of the contractor, its parent or a 5% holder is the same "
                        "as an entry on a U.S. sanctions or export list", ("sanctions",)),
    "SANCTION-02": Rule("the distinctive words of the name of the contractor, its parent "
                        "or a 5% holder match an entry on a U.S. sanctions or export list",
                        ("sanctions",)),
    "SANCTION-03": Rule("the name of the contractor, its parent or a 5% holder is close "
                        "to an entry on a U.S. sanctions or export list, or shares one "
                        "distinctive word with it while the contractor is abroad or the "
                        "listed company is in the U.S.", ("sanctions",)),
    "SANCTION-04": Rule("a name is like that of a listed company abroad, with nothing to "
                        "mark the contractor as its U.S. arm (kept on the record only)",
                        ("sanctions",)),
    "PERSON-PLACE-01": Rule("a director, officer or promoter on the company's Form D gives an "
                            "address in a foreign adversary under 15 CFR 791.4 (on the site "
                            "only, for now)", ("foci", "adversaries")),
    "PERSON-PLACE-02": Rule("a director, officer or promoter on the company's Form D gives an "
                            "address in Belarus, Syria, the UAE, the British Virgin Islands, "
                            "the Cayman Islands or the Seychelles (on the site only, for now)",
                            ("foci",)),
    "FIN-CASH-01": Rule("the company's cash lasts under two years at last year's burn (a "
                        "forecast, on the site only)", ("responsibility",)),
    "FIN-LIQUIDITY-01": Rule("the company owes more within a year than it expects to turn "
                             "into cash (a forecast, on the site only)", ("responsibility",)),
    "FIN-LEVERAGE-01": Rule("debt is over 4x a year's EBITDA, or EBITDA is nil (a forecast, "
                            "on the site only)", ("responsibility",)),
    "FIN-COVERAGE-01": Rule("operating earnings cover interest under 3x (a forecast, on the "
                            "site only)", ("responsibility",)),
    "FIN-DSCR-01": Rule("earnings cover a year's interest and maturing debt under 1.25x (a "
                        "forecast, on the site only)", ("responsibility",)),
    "FIN-MATURITY-01": Rule("more debt falls due within a year than the company holds in cash "
                            "(a forecast, on the site only)", ("responsibility",)),
    "FIN-OFFBS-01": Rule("guarantees and commitments off the balance sheet are large against "
                         "cash (a forecast, on the site only)", ("responsibility",)),
    "FIN-CONVERT-01": Rule("the company has convertible debt, whose lenders can become owners "
                           "(a forecast, on the site only)", ("foci",)),
    "FIN-GOING-CONCERN-01": Rule("the company's own 10-K or 10-Q says there is substantial "
                                 "doubt it can continue as a going concern (a forecast, on "
                                 "the site only)", ("bankruptcy", "responsibility")),
    "FIN-RAISE-01": Rule("a private company's latest Form D raises money by loans or notes (a "
                         "forecast, on the site only)", ("foci",)),
    "FIN-RAISE-02": Rule("a private company is past its usual pace for raising money (a "
                         "forecast, on the site only)", ("foci",)),
    "PERSON-FARA-01": Rule("a director, officer or promoter on the company's Form D has the "
                           "same name and state as a person registered under the Foreign "
                           "Agents Registration Act (on the site only, for now)", ("foci",)),
    "PERSON-OFFSHORE-01": Rule("a director, officer or promoter on the company's Form D has "
                               "the same name and country as an officer in ICIJ's Offshore "
                               "Leaks Database (on the site only, for now)", ("foci",)),
    "PERSON-OPENSANCTIONS-01": Rule("a director, officer or promoter on the company's Form D "
                                    "has the same name and country as a person OpenSanctions "
                                    "lists (on the site only, for now)",
                                    ("foci", "sanctions")),
    "PERSON-LIST-01": Rule("a director, officer or promoter on the company's Form D has the "
                           "same name and country as an individual on a U.S. sanctions or "
                           "export list (on the site only, for now)", ("sanctions",)),
    "EXCL-SAM-01": Rule("SAM.gov's exclusion list matches the contractor by UEI or CAGE",
                        ("exclusion", "exclusion-current")),
    "EXCL-SAM-PARENT-01": Rule("SAM.gov's exclusion list matches the contractor's parent "
                               "by UEI", ("exclusion", "exclusion-current")),
    "EXCL-SAM-NAME-01": Rule("an excluded party in SAM.gov has the contractor's name, with "
                             "no UEI or CAGE to tie them", ("exclusion",)),
    "STRUCT-COUNTRY-01": Rule("the award record gives the contractor's address or country "
                              "of incorporation in a listed foreign jurisdiction", ("foci",)),
    "STRUCT-FOREIGN-OWNED-01": Rule("the award record shows the contractor certified "
                                    "itself as foreign owned and located", ("foci",)),
    "STRUCT-FOREIGN-GOV-01": Rule("the award record shows the awardee is a foreign "
                                  "government", ("foreign-government",)),
    "STRUCT-FOREIGN-FUNDING-01": Rule("the award record shows foreign funds paying for the "
                                      "award", ("fms",)),
    "CHANGE-NOVATION-01": Rule("an award is recorded against a different contractor than "
                               "at the last screen", ("novation", "reporting")),
    "CHANGE-COUNTRY-01": Rule("the contractor's country on an award changed since the last "
                              "screen", ("reporting",)),
    "CHANGE-FOREIGN-OWNED-01": Rule("the contractor newly certifies itself as foreign owned "
                                    "and located", ("foci", "reporting")),
    "RELEASE-LEGAL-01": Rule("the company publishes a new legal release"),
    "RELEASE-FINANCIAL-01": Rule("the company publishes a new financial release"),
}

# Insolvency wording bears on the bankruptcy notice and on whether the
# contractor can still perform, not on data rights.
DISTRESS_REGULATIONS = ("bankruptcy", "responsibility")

# What each screening list's own rules are.
LIST_REGULATIONS = (
    ("Commerce", "export"),
    ("ITAR", "itar"),
)


def rule_for(rule_id: str) -> Rule | None:
    return RULES.get(rule_id)


def regulations_for(signal: dict) -> list[Regulation]:
    """The regulations a signal bears on, most direct first, at most two."""
    rule_id = signal.get("rule_id", "")
    rule = RULES.get(rule_id)
    keys = list(rule.regulations) if rule else []
    title = signal.get("title", "")
    if rule_id == "IPXFER-01" and title.lower().startswith("insolvency"):
        keys = list(DISTRESS_REGULATIONS)
    if rule_id.startswith("SANCTION"):
        for word, key in LIST_REGULATIONS:
            if word in title:
                keys = [key]
                break
    return [REGULATIONS[k] for k in keys if k in REGULATIONS][:2]


def basis_lines(signal: dict) -> list[str]:
    """A signal's Basis, as lines: the regulations, then the screen rule and
    what makes it fire."""
    rule_id = signal.get("rule_id", "")
    rule = RULES.get(rule_id)
    lines = [f"Regulation: {r.line()}" for r in regulations_for(signal)]
    if rule and not lines:
        lines.append("Regulation: none on its own; it points to a document to read.")
    if rule:
        lines.append(f"Screen rule: {rule_id} (Contract Screener Rules page), which fires "
                     f"when {rule.fires}.")
    elif rule_id:
        lines.append(f"Screen rule: {rule_id} (Contract Screener Rules page).")
    return lines


def describe(rule_id: str) -> dict:
    """What the Rules page says about a rule."""
    rule = RULES.get(rule_id)
    if not rule:
        return {"fires": "", "regulations": []}
    return {"fires": rule.fires,
            "regulations": [{"cite": REGULATIONS[k].cite, "subject": REGULATIONS[k].subject,
                             "url": REGULATIONS[k].url}
                            for k in rule.regulations if k in REGULATIONS]}
