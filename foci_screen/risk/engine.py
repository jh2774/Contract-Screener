"""Rule engine.

Each rule looks at one Document (or one structured record) and emits Signals.
A Signal always carries: what fired, the literal text that made it fire, a URL a
human can open, and a plain-English rationale. Nothing is flagged without a
quotable basis — a KO will not act on "the model said so".
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace

from ..connectors import edgar_codes
from ..connectors.sam_exclusions import EXCLUSION_HEADER
from ..models import SEVERITY_ORDER, Change, Contract, Document, Entity, Finding, Signal
from . import lexicon as lex

# Base weights per rule family, before jurisdiction and novelty multipliers.
BASE_WEIGHTS = {
    "FOCI": 6.0,
    "IP_COLLATERAL": 7.0,
    "IP_TRANSFER": 5.0,
    "SANCTIONS": 12.0,
    "STRUCTURE": 4.0,
}

SEVERITY_BANDS = [(30.0, "critical"), (18.0, "high"), (9.0, "medium"), (3.0, "low")]

NEW_EVIDENCE_MULTIPLIER = 1.6   # it changed since last screen -> that is the point
IP_CONTRACT_MULTIPLIER = 1.4    # the affected award carries data-rights clauses

# How close an ownership term must sit to a jurisdiction mention (characters)
# before the two are treated as describing the same transaction.
PROXIMITY_WINDOW = 800


def band(score: float) -> str:
    for threshold, name in SEVERITY_BANDS:
        if score >= threshold:
            return name
    return "info"


@dataclass
class RuleContext:
    entity: Entity
    contracts: list[Contract]
    is_new: bool = False
    source_url: str = ""

    @property
    def ip_sensitive(self) -> bool:
        return any(c.ip_sensitive for c in self.contracts)

    @property
    def ip_clauses(self) -> list[str]:
        seen: list[str] = []
        for c in self.contracts:
            for clause in c.ip_clause_hits:
                if clause not in seen:
                    seen.append(clause)
        return seen


def _score(category: str, ctx: RuleContext, multiplier: float = 1.0) -> float:
    score = BASE_WEIGHTS.get(category, 4.0) * multiplier
    if ctx.is_new:
        score *= NEW_EVIDENCE_MULTIPLIER
    if category in ("IP_COLLATERAL", "IP_TRANSFER") and ctx.ip_sensitive:
        score *= IP_CONTRACT_MULTIPLIER
    return round(score, 2)


def _sev(score: float) -> str:
    return band(score)


# --- evidence quality --------------------------------------------------------
# A phrase in an 8-K exhibit ("the Grantor hereby grants a security interest")
# and the same phrase in a 10-K risk factor ("if we were to become insolvent")
# are not equivalent evidence. Without this damping a large-cap annual report,
# which mentions nearly every adverse concept somewhere, scores like a distress
# event — the single largest source of false positives in early testing.

# "may", but not the month: "dated as of May 1, 2026" is not a hedge, and every
# agreement signed in May was being marked down as conditional.
HEDGE_RX = re.compile(
    r"\b(?:if|may(?!\s+\d{1,2}\b)|might|could|would|whether|in the event|no assurance|"
    r"risk that|risks? relating|potential(?:ly)?|from time to time|"
    r"we expect|we anticipate|we believe|subject to|there can be no)\b", re.I)

PERIODIC_FORMS = ("10-K", "10-Q", "20-F", "40-F", "S-1", "S-4", "DEF 14A", "424")

# Credit agreements define "Event of Default" to include the borrower's own
# bankruptcy. Every investment-grade revolver contains that sentence, and it
# says nothing about the borrower's condition. Definitional text is describing
# a contingency the parties are drafting around, not an event that occurred.
# "Bankruptcy Event means, with respect to any Person, such Person becomes the
# subject of a voluntary or involuntary bankruptcy or insolvency proceeding, or
# has had a receiver… or similar Person charged with the reorganization or
# liquidation of its business appointed for it, or, in the good faith
# determination of the Administrative Agent…": every syndicated credit
# agreement defines it, about its lenders, and the quoted window often starts
# after "means". Seen on the live site in Amentum's credit agreement, raised
# MEDIUM as "may mean the company is in, or preparing for, insolvency".
DEFINITIONAL_RX = re.compile(
    r"(?:\bas defined in\b|\bshall mean\b|\bmeans,? with respect to\b|"
    r"\bfor purposes of this\b|\bEvents? of Default\b|\bthe following events\b|"
    r"\bhereinafter referred\b|\bshall have the meaning\b|\bas such term is\b|"
    r"\bwith respect to any Person\b|\b(?:such|any) Person (?:becomes|shall become|"
    r"has become) the subject of\b|\bsimilar Person charged with\b|"
    r"\bgood faith determination of the (?:Administrative )?Agent\b)", re.I)


# A loan agreement lists what would count as a default — "(d) Borrower makes
# a general assignment for the benefit of creditors; (e) Borrower files a
# petition…" — and every such list names insolvency. It is a contingency the
# parties drafted for, not an event. Seen on the live site in a venture-debt
# agreement, raised as "IP transfer or distress".
CONTINGENT_RX = re.compile(
    r"(?:\(\s*(?:[a-z]{1,2}|[ivx]{1,5}|\d{1,2})\s*\)\s*(?:the\s+|any\s+|such\s+|each\s+)?"
    r"(?:(?:Borrower|Company|Grantor|Debtor|Issuer|Guarantor|Obligor|Loan Part(?:y|ies)|"
    r"Credit Part(?:y|ies)|Subsidiar(?:y|ies)|Person|Maker|Pledgor)s?\b[^.;]{0,80}?"
    r"\b(?:makes|files|becomes|admits|commences|consents|is adjudicated|applies|"
    r"shall (?:make|file|become|commence|admit))\b"
    r"|the (?:bankruptcy|insolvency|liquidation|dissolution)\b)"
    r"|\bno (?:Insolvency|Bankruptcy) (?:Proceeding|Event)\b"
    r"|\bthere (?:occurs|shall occur|shall have occurred) any\b"
    r"|\bupon the occurrence (?:and during the continuance )?of (?:an?|any) "
    r"(?:Event of )?Default\b"
    r"|\bif any of the following\b)", re.I)

# "…such further conveyances, assignments and instruments as Lender may at any
# time request": in nearly every loan agreement, and about paperwork.
FURTHER_ASSURANCES_RX = re.compile(
    r"\bas (?:the\s+)?(?:Lenders?|Agent|Secured Party|Collateral Agent|Holders?|"
    r"Purchasers?|Investors?) may (?:at any time |from time to time )?(?:reasonably )?"
    r"(?:request|require)\b", re.I)

# Clauses every credit agreement carries that name insolvency, liquidation or
# European countries without saying anything about the borrower: the EU
# "bail-in" clause about failing banks ("EEA Member Country means … Iceland,
# Liechtenstein and Norway"), and the enforceability exception in every legal
# opinion ("may be limited by applicable bankruptcy, insolvency … laws"). Both
# were raised on Spire Global and Momentus as distress, and a country named.
BOILERPLATE_RX = re.compile(
    r"\bfailing (?:banks|institutions)\b|\bbail-?in\b|\bwrite-?down and conversion "
    r"powers?\b|\bEEA (?:Member Country|Financial Institution|Resolution Authority)\b"
    r"|\bresolution authority\b"
    r"|other than through liquidation,? administration or other insolvency proceedings"
    r"|enforceab\w+[^.;]{0,80}?(?:may be|is|are|be) (?:limited|subject) (?:by|to) "
    r"(?:applicable )?bankruptcy", re.I)

# Words that place an agreement in the world rather than in a definition: one
# attached, dated, entered into or granted. "The IP Collateral as defined in the
# Intellectual Property Security Agreement attached hereto as Exhibit E" is a
# definition of an agreement that exists.
OPERATIVE_RX = re.compile(
    r"\b(?:attached hereto|attached as|dated as of|entered into|executed and delivered|"
    r"hereby grants?|has granted|granted to|recorded with the)\b", re.I)


def _evidence_weight(doc: Document, snippet: str,
                     names_agreement: bool = False) -> tuple[float, str]:
    """Return (multiplier, human-readable caveat) for a prose match.

    The caveat text is surfaced in the notice, so a contracting officer can see
    not just that we scored something down but why. `names_agreement`: the
    match names a specific agreement, so operative wording around it outweighs
    a definition.
    """
    weight = 1.0
    caveats: list[str] = []
    form = (doc.doc_type or "").upper()
    snippet = snippet or ""
    if form.startswith(PERIODIC_FORMS):
        weight *= 0.35
        caveats.append(
            f"appears in a periodic report ({form}), where risk-factor and MD&A "
            f"language describes hypotheticals as a matter of course")
    if HEDGE_RX.search(snippet):
        weight *= 0.5
        caveats.append("is phrased conditionally rather than as a completed transaction")
    if CONTINGENT_RX.search(snippet):
        weight *= 0.4
        caveats.append(
            "is one item in a list of what would count as a default, which every loan "
            "agreement has, not something that has happened")
    if BOILERPLATE_RX.search(snippet):
        weight *= 0.25
        caveats.append("is standard credit-agreement wording (an EU bail-in clause or an "
                       "enforceability exception) that says nothing about this company")
    if FURTHER_ASSURANCES_RX.search(snippet):
        weight *= 0.3
        caveats.append("is standard 'further assurances' wording, found in nearly every "
                       "loan agreement")
    if DEFINITIONAL_RX.search(snippet) and not (names_agreement
                                               and OPERATIVE_RX.search(snippet)):
        weight *= 0.4
        caveats.append(
            "sits inside a definitional or event-of-default clause, which "
            "describes a contingency the parties drafted around rather than "
            "something that has happened")
    if not caveats:
        return 1.0, ""
    return weight, " Weight reduced: this match " + "; and it ".join(caveats) + "."


# The one reason a match was weighed down, for the sentence a notice opens a
# flag with: a reader must see at a glance that "insolvency" was a default a
# loan provides for, not one that happened. Strongest reason first.
WEAK_NOTES = (
    ("standard credit-agreement wording",
     "It is standard credit-agreement wording that says nothing about this company."),
    ("is in a loan agreement",
     "It is in a loan agreement, which names insolvency in its definitions and defaults "
     "as a matter of course."),
    ("further assurances", "It is standard loan-paperwork wording."),
    ("list of what would count as a default",
     "It is a default the agreement provides for, not one that has happened."),
    ("definitional or event-of-default",
     "It is in a definition or a list of defaults, not an account of something that "
     "happened."),
    ("phrased conditionally",
     "It is phrased as a possibility, not as something that happened."),
    ("periodic report",
     "It is in an annual or quarterly report, whose risk sections describe "
     "possibilities as a matter of course."),
)


def _weak_note(caveat: str) -> str:
    for marker, note in WEAK_NOTES:
        if marker in caveat:
            return note
    return ""


def _sentence(*parts: str) -> str:
    """Sentences joined, empty ones dropped, the first letter a capital."""
    text = " ".join(p.strip() for p in parts if p and p.strip())
    return text[:1].upper() + text[1:]


_ABBREVIATIONS = {"inc", "ltd", "co", "corp", "no", "l.p", "u.s", "s.a", "n.v", "plc",
                  "llc", "jr", "sr", "st", "mr", "ms", "dr"}


def first_sentence(text: str) -> str:
    """The first sentence of `text`, not cut short at "Inc." or "U.S."."""
    text = text or ""
    for m in re.finditer(r"\.\s+(?=[A-Z])", text):
        word = re.search(r"([\w.]+)$", text[:m.start()])
        if word and word.group(1).lower().rstrip(".") in _ABBREVIATIONS:
            continue
        return text[:m.start() + 1]
    return text


def _article(phrase: str) -> str:
    return "an" if phrase[:1].lower() in "aeiou" else "a"


def describe(doc: Document) -> str:
    """The document a match is in, as a reader would name it: "an exhibit
    (EX-10.1) to a Form 8-K filed 2026-10-02", "the company's website"."""
    meta = doc.meta or {}
    filed = (doc.published or "")[:10]
    when = f" filed {filed}" if filed else ""
    if doc.source == "sec_edgar":
        form = (doc.doc_type or "").strip()
        exhibit = str(meta.get("file_type") or "").strip()
        if exhibit.upper().startswith("EX"):
            return (f"an exhibit ({exhibit}) to a Form {form}{when}" if form
                    else f"an SEC exhibit ({exhibit}){when}")
        return f"a Form {form}{when}" if form else f"an SEC filing{when}"
    if doc.source == "web":
        if (doc.doc_type or "").endswith("_release"):
            return "a company release" + (f" of {filed}" if filed else "")
        return "the company's website"
    return {"iapd": "the SEC's adviser register (IAPD)",
            "fpds": "the federal award record (FPDS)",
            "usaspending": "the award record (USAspending)",
            "uspto": "USPTO assignment records", "samgov": "the SAM.gov registration",
            "sam_exclusions": "SAM.gov's exclusion list"}.get(doc.source, "a source document")


# What a bare country mention is, where the text says: a company incorporated
# there (often a subsidiary), or an address (an office, a factory, a supplier).
# Read from the words just before the country itself, so "incorporated in
# Delaware, with a supplier in China" is not a company incorporated in China.
INCORPORATED_RX = re.compile(
    r"\b(?:incorporated|organi[sz]ed|registered|formed)\s+(?:in|under the laws of)\s+"
    r"(?:the\s+)?(?:(?:People's\s+)?Republic\s+of\s+)?$", re.I)
ADDRESS_RX = re.compile(
    r"\b\d{1,5}\s*(?:[A-Z][\w.]*\s+){0,4}(?:Road|Rd|Street|St|Avenue|Ave|Boulevard|"
    r"Blvd|Building|Bldg|Floor|Suite|District|Lane|Highway|Park)\b\.?", re.I)


def _mention_kind(snippet: str, jurisdiction: str) -> str:
    text = snippet or ""
    spots = [m.start() for rx in lex.JURISDICTION_REGEX.get(jurisdiction, [])
             for m in [rx.search(text)] if m]
    if not spots:
        return ""
    before = text[max(0, min(spots) - 120):min(spots)]
    if INCORPORATED_RX.search(before):
        return "incorporated"
    addresses = list(ADDRESS_RX.finditer(before))
    if addresses:
        # The address runs on to the country: a city and a province, commas
        # between, no sentence ending in between.
        tail = before[addresses[-1].end():]
        if len(tail) <= 70 and "." not in tail and ";" not in tail:
            return "address"
    return ""


# --------------------------------------------------------------------- rules

def rule_foci_jurisdiction(doc: Document, ctx: RuleContext) -> list[Signal]:
    """Foreign jurisdiction named alongside an ownership/investment event.

    When the document has been scoped down to a change delta, the jurisdiction
    may sit in the *unchanged* part of the page — a company that has always
    disclosed a Cayman parent and today announced a change of control. Falling
    back to the surrounding context catches that, at a reduced weight and
    labelled as context so the KO can see which half is new.
    """
    # Registry records are fields, not prose, and have their own rules. An IAPD
    # record's office line reads "... Cayman Islands"; read here as well, the
    # one fact would be flagged twice, once as a bare mention. A screening-list
    # entry names its sanctions programme ("RUSSIA-EO14024") and the listed
    # company's addresses: that is the list's own rule's evidence, and read
    # here it turned every loose name match into "Russia named" as well.
    if doc.source in ("iapd", "sam_exclusions", *LIST_SOURCES) \
            or (doc.meta or {}).get("ownership"):
        return []
    text = doc.text
    if not text.strip():
        return []
    context = (doc.meta or {}).get("_context_text") or ""
    events_pos = lex.find_terms_with_pos(text, lex.FOCI_EVENT_TERMS)

    juris_pos = lex.find_jurisdictions_with_pos(text)
    from_context = False
    if not juris_pos and context and events_pos:
        juris_pos = lex.find_jurisdictions_with_pos(context)
        from_context = bool(juris_pos)
    if not juris_pos:
        return []

    signals: list[Signal] = []
    for name, snippet, j_pos in juris_pos:
        # Proximity gate. A jurisdiction named on page 1 and an unrelated
        # ownership word on page 40 are not the same story: on a long page,
        # co-occurrence anywhere in the document is close to guaranteed and
        # says nothing. Only events near the mention corroborate it.
        events = ([(t, s) for t, s, e_pos in events_pos
                   if abs(e_pos - j_pos) <= PROXIMITY_WINDOW]
                  if not from_context else [(t, s) for t, s, _ in events_pos])
        if from_context:
            event_terms = ", ".join(sorted({t for t, _ in events})[:4])
            mult = lex.jurisdiction_multiplier(name) * 0.7
            score = _score("FOCI", ctx, mult)
            signals.append(Signal(
                rule_id="FOCI-JURIS-02", category="FOCI", severity=_sev(score),
                score=score,
                title=(f"New ownership event at a contractor with a standing {name} "
                       f"connection, in {describe(doc)}"),
                summary=_sentence(
                    f"new text in {describe(doc)} describes an ownership or control event "
                    f"({event_terms}) at a company whose documents already name {name}."),
                rationale=(
                    f"The {name} connection ({lex.jurisdiction_tier(name)} jurisdiction) "
                    f"is not itself new: it is in text read at earlier screens. A change "
                    f"of ownership or control at a company with that standing tie is "
                    f"what a cleared contractor must report to DCSA (32 CFR 117.8); "
                    f"confirm who the new owner or controller is."),
                evidence=events[0][1][:600], source=doc.source,
                source_url=doc.url or ctx.source_url, jurisdiction=name,
                is_new=ctx.is_new))
            continue
        tier = lex.jurisdiction_tier(name)
        mult = lex.jurisdiction_multiplier(name)
        if not events and tier == "conduit":
            continue  # a passing mention of Ireland is not a finding
        quality, caveat = _evidence_weight(doc, snippet)
        weak = _weak_note(caveat)
        if events:
            event_terms = ", ".join(sorted({t for t, _ in events})[:4])
            summary = _sentence(f"{describe(doc)} names {name} close to ownership or "
                                f"investment wording ({event_terms}).",
                                weak or f"It may describe a {name} investor in, or owner "
                                        f"of, the company.")
            rationale = (
                f"{name} is on the screen's list as a {tier} jurisdiction. Under 32 CFR "
                f"Part 117 (NISPOM), a foreign interest's power to direct or decide "
                f"matters affecting a cleared contractor, through owning it or "
                f"otherwise, is FOCI, and a change of ownership or control must be "
                f"reported to DCSA. Read the passage to see whether it describes an "
                f"investor, owner or buyer there, or only a customer, supplier or office.")
            score = _score("FOCI", ctx, mult * quality)
            rule_id = "FOCI-JURIS-01"
            title = f"{name} named beside ownership language in {describe(doc)}"
        else:
            kind = _mention_kind(snippet, name)
            what = {"incorporated": f"names a company incorporated in {name}",
                    "address": f"gives an address in {name}"}.get(kind, f"names {name}")
            summary = _sentence(
                f"{describe(doc)} {what}, with no ownership transaction nearby.",
                weak or {"incorporated": "It is often a subsidiary or affiliate.",
                         "address": "An address says where an office, plant or supplier "
                                    "is, not who owns the company."}.get(
                    kind, "The mention may be geographic or historical."))
            rationale = (
                f"{name} is on the screen's list as a {tier} jurisdiction. A mention "
                f"without a transaction is not evidence of foreign ownership; it is "
                f"raised so that someone confirms who owns the contractor.")
            if kind == "incorporated":
                rationale += (f" The text names a company incorporated in {name}, often a "
                              f"subsidiary or affiliate: check whether it is part of the "
                              f"contractor's group and what it does.")
            elif kind == "address":
                rationale += (f" The text is an address in {name} — an office, factory or "
                              f"supplier. It says where something is, not who owns the "
                              f"contractor.")
            score = _score("FOCI", ctx, mult * 0.45 * quality)
            # Distinct id: a bare mention is not corroborating evidence and must
            # not be eligible to trigger the compound rule.
            rule_id = "FOCI-MENTION-01"
            title = ({"incorporated": f"A company incorporated in {name} is named in "
                                      f"{describe(doc)} (no transaction identified)",
                      "address": f"An address in {name} appears in {describe(doc)} "
                                 f"(no transaction identified)"}.get(kind)
                     or f"{name} named in {describe(doc)} (no transaction identified)")
        rationale += caveat
        signals.append(Signal(
            rule_id=rule_id, category="FOCI", severity=_sev(score), score=score,
            title=title, summary=summary,
            rationale=rationale, evidence=snippet[:600], source=doc.source,
            source_url=doc.url or ctx.source_url, jurisdiction=name, is_new=ctx.is_new))
    return signals


def rule_ip_collateral(doc: Document, ctx: RuleContext) -> list[Signal]:
    """IP pledged as loan collateral — the Government's data rights survive a
    foreclosure only if properly asserted, so this is worth a KO's attention."""
    hits = lex.find_term_occurrences(doc.text, lex.IP_COLLATERAL_TERMS)
    # Borrowing is not pledging: something must be secured, liened or pledged.
    if not hits or all(t.lower() in lex.DEBT_ONLY_TERMS for t, _, _ in hits):
        return []
    strong = {"intellectual property security agreement", "patent security agreement",
              "trademark security agreement", "collateral assignment of patents",
              "security interest in the patents", "security interest in intellectual property",
              "pledge of intellectual property", "pledged intellectual property"}
    secured = [h for h in hits if h[0].lower() not in lex.DEBT_ONLY_TERMS]
    matched_terms = {t.lower() for t, _, _ in secured}
    is_strong = bool(matched_terms & strong)
    mult = 1.0 if is_strong else 0.45
    # The passage that says most: one naming an IP security agreement if there
    # is one, then the one least hedged, then the earliest — among passages
    # that say something is secured, so "as administrative agent" is never it.
    term, quality, caveat, snippet = _best_passage(doc, secured, strong,
                                                   quality_first=False,
                                                   agreement_terms=strong)
    score = _score("IP_COLLATERAL", ctx, mult * quality)
    term_list = ", ".join(sorted(matched_terms)[:5])
    clause_note = ""
    if ctx.ip_clauses:
        clause_note = (" The contractor's awards include " +
                       "; ".join(ctx.ip_clauses[:3]) +
                       ", so Government data/software rights are directly implicated.")
    weak = _weak_note(caveat)
    if is_strong:
        named = term.lower() if term.lower() in strong else sorted(matched_terms & strong)[0]
        said = (f"refers to {_article(named)} {named.title()}"
                if named.endswith("agreement") else f"says “{named}”")
        summary = _sentence(f"the company appears to have pledged its intellectual property "
                            f"to lenders: {describe(doc)} {said}.", weak)
    else:
        summary = _sentence(f"{describe(doc)} uses secured-lending wording ({term_list}) "
                            f"but names no IP security agreement.",
                            weak or "Whether the loan is secured by intellectual property "
                                    "is not established.")
    rationale = (
        f"If the lenders foreclose, patents and technical data used to perform "
        f"Government contracts can pass to a party the Government has not vetted, "
        f"which may be foreign. Pledging IP is common and not prohibited; what matters "
        f"is that the Government's rights in data, software and inventions delivered "
        f"under its awards are on record, so that a new owner cannot contest them."
        f"{clause_note} Words matched: {term_list}.")
    if not is_strong:
        rationale += (" Weak match: financing vocabulary present without an explicit "
                      "IP security agreement — verify before escalating.")
    rationale += caveat
    return [Signal(
        rule_id="IPCOL-01", category="IP_COLLATERAL", severity=_sev(score), score=score,
        title=(f"IP security agreement found in {describe(doc)}" if is_strong else
               f"Loan-security wording found in {describe(doc)} (no IP security "
               f"agreement named)"),
        summary=summary, rationale=rationale, evidence=snippet[:600], source=doc.source,
        source_url=doc.url or ctx.source_url, is_new=ctx.is_new)]


def rule_ip_transfer(doc: Document, ctx: RuleContext) -> list[Signal]:
    """Outright IP movement: assignment, exclusive licence, insolvency."""
    hits = lex.find_term_occurrences(doc.text, lex.IP_TRANSFER_TERMS)
    if not hits:
        return []
    terms = sorted({t for t, _, _ in hits})
    distress = {"chapter 11", "chapter 7", "receivership", "insolvency",
                "assignment for the benefit of creditors", "363 sale", "liquidation",
                "into administration", "administration order",
                "administrator was appointed", "administrators were appointed"}
    # The least hedged passage — the one that reads as something happening —
    # and, between equals, one about distress. Its own term sets the weight:
    # insolvency named only in a list of defaults must not lift an unrelated
    # sentence about a licence.
    term, quality, caveat, snippet = _best_passage(doc, hits, distress, quality_first=True)
    in_distress = term.lower() in distress
    if in_distress and _loan_agreement(doc):
        quality *= LOAN_AGREEMENT_WEIGHT
        caveat = ((caveat[:-1] + "; and it") if caveat else " Weight reduced: this match") \
            + (" is in a loan agreement, which names insolvency in its definitions, "
               "defaults and benchmark clauses as a matter of course.")
    mult = 1.3 if in_distress else 0.8
    score = _score("IP_TRANSFER", ctx, mult * quality)
    weak = _weak_note(caveat)
    if in_distress:
        summary = _sentence(f"{describe(doc)} uses insolvency or distress wording "
                            f"(“{term.lower()}”).",
                            weak or "It may mean the company is in, or preparing for, "
                                    "insolvency.")
        rationale = (
            "In insolvency, intellectual property is often sold free and clear, and the "
            "Government's rights must be asserted in the proceeding to be kept. A "
            "contractor that files for bankruptcy must tell the contracting officer within "
            "five days (FAR 52.242-13), and whether it has the money to perform is part "
            "of its responsibility (FAR 9.104-1).")
    else:
        summary = _sentence(f"{describe(doc)} describes a sale, assignment or exclusive "
                            f"licence of intellectual property (“{term.lower()}”).",
                            weak)
        rationale = (
            "If IP used to perform Government contracts was sold or exclusively licensed, "
            "confirm that the Government's licence survives the transaction and that the "
            "contractor can still perform.")
    rationale += f" Words matched: {', '.join(terms[:5])}." + caveat
    return [Signal(
        rule_id="IPXFER-01", category="IP_TRANSFER", severity=_sev(score), score=score,
        title=(f"Insolvency or distress wording found in {describe(doc)}"
               if in_distress else
               f"IP sale, assignment or exclusive licence found in {describe(doc)}"),
        summary=summary, rationale=rationale, evidence=snippet[:600], source=doc.source,
        source_url=doc.url or ctx.source_url, is_new=ctx.is_new)]


# A loan agreement names insolvency dozens of times — the borrower's defaults,
# the lenders' own ("Bankruptcy Event", "Defaulting Lender"), the interest-rate
# benchmark's administrator — none of it news about the borrower. Weighing each
# phrase as it was met did not end: Amentum's credit agreement gave a bail-in
# clause, then a Bankruptcy Event definition, then a SOFR benchmark clause. So
# the document itself is weighed: an exhibit that is a loan agreement, unless
# it is one made in distress (debtor-in-possession financing, a forbearance).
LOAN_AGREEMENT_RX = re.compile(
    r"\b(?:credit agreement|loan agreement|loan and security agreement|"
    r"note purchase agreement|indenture|guarantee and collateral agreement)\b", re.I)
DISTRESS_AGREEMENT_RX = re.compile(
    r"\b(?:debtor[- ]in[- ]possession|forbearance agreement|restructuring support "
    r"agreement|chapter 11 case|plan of reorganization)\b", re.I)
LOAN_AGREEMENT_WEIGHT = 0.3


def _loan_agreement(doc: Document) -> bool:
    """Whether `doc` is an exhibit that is itself a loan agreement, and not one
    made in distress."""
    if not str((doc.meta or {}).get("file_type") or "").upper().startswith("EX-"):
        return False
    whole = (doc.meta or {}).get("_context_text") or doc.text or ""
    return bool(LOAN_AGREEMENT_RX.search(whole[:5000])) \
        and not DISTRESS_AGREEMENT_RX.search(whole)


def _best_passage(doc: Document, hits: list[tuple[str, str, int]], preferred: set[str],
                  *, quality_first: bool,
                  agreement_terms: set[str] | frozenset = frozenset()
                  ) -> tuple[str, float, str, str]:
    """(term, weight, caveat, snippet) of the most telling occurrence: by
    weight then preferred term (`quality_first`), or preferred term then
    weight; the earliest between equals.

    Weighed preferred terms first, each group in document order, and stopped
    at the first passage at the document's full weight: nothing after it can
    beat it. A long agreement mentions its security agreement hundreds of
    times; this weighs as few of them as it must."""
    ceiling, _ = _evidence_weight(doc, "")
    best = None
    for term, snippet, pos in sorted(hits, key=lambda h: (h[0].lower() not in preferred,
                                                          h[2])):
        pref = term.lower() in preferred
        quality, caveat = _evidence_weight(
            doc, snippet, names_agreement=term.lower() in agreement_terms)
        key = (quality, pref, -pos) if quality_first else (pref, quality, -pos)
        if best is None or key > best[0]:
            best = (key, term, quality, caveat, snippet)
        if quality >= ceiling:
            break
    _, term, quality, caveat, snippet = best
    return term, quality, caveat, snippet


def rule_uspto_security_interest(doc: Document, ctx: RuleContext) -> list[Signal]:
    """A recorded USPTO conveyance of type SECURITY INTEREST is hard evidence,
    not vocabulary matching — weight it accordingly."""
    if doc.source != "uspto":
        return []
    conveyance = (doc.meta or {}).get("conveyance", "").upper()
    # The research dataset classifies each record itself; its "security" type
    # covers wording the phrase list does not, such as "GRANT OF RIGHTS".
    classified = (doc.meta or {}).get("conveyance_type") == "security"
    if not classified and not any(k in conveyance for k in lex.USPTO_SECURITY_CONVEYANCES):
        return []
    assignee = (doc.meta or {}).get("assignee", "")
    address = (doc.meta or {}).get("assignee_address", "")
    juris = lex.find_jurisdictions(f"{assignee} {address}")
    mult = 1.5
    jname = ""
    if juris:
        jname = juris[0][0]
        mult *= lex.jurisdiction_multiplier(jname)
    score = _score("IP_COLLATERAL", ctx, mult)
    summary = _sentence(
        f"USPTO records a conveyance, “{conveyance.title() or 'Security Interest'}"
        f"”, to {assignee or 'an undisclosed party'}, covering "
        f"{(doc.meta or {}).get('patent_count', 'one or more')} of the contractor's patent "
        f"propert(ies).",
        f"The secured party has a {jname} address." if jname else
        "It is a recorded lien on the patents, not an inference from wording.")
    rationale = (
        "A recorded security interest lets the secured party take the patents if the "
        "borrower defaults. Confirm that the Government's licence in inventions made "
        "under its contracts is on record (DFARS 252.227-7038; FAR 52.227-11).")
    if jname:
        rationale += (f" The secured party has a {jname} nexus, which raises a FOCI "
                      f"question in addition to the IP question.")
    return [Signal(
        rule_id="IPCOL-USPTO-01", category="IP_COLLATERAL", severity=_sev(score),
        score=score, title="Recorded USPTO security interest against patent estate",
        summary=summary, rationale=rationale, evidence=doc.text[:600], source="uspto",
        source_url=doc.url, jurisdiction=jname, is_new=ctx.is_new)]


def rule_contract_structural(contract: Contract, ctx: RuleContext) -> list[Signal]:
    """FOCI signals available from the contract record itself."""
    signals: list[Signal] = []
    for field_name, value, label in (
        ("recipient_country", contract.recipient_country, "registered address"),
        ("country_of_incorporation", contract.country_of_incorporation,
         "country of incorporation"),
    ):
        if not value:
            continue
        name = lex.COUNTRY_CODE_TO_JURISDICTION.get(value.upper())
        if not name:
            hits = lex.find_jurisdictions(value)
            name = hits[0][0] if hits else None
        if not name:
            continue
        mult = lex.jurisdiction_multiplier(name)
        score = _score("STRUCTURE", ctx, mult)
        signals.append(Signal(
            rule_id="STRUCT-COUNTRY-01", category="STRUCTURE", severity=_sev(score),
            score=score, title=f"Contractor {label}: {name}",
            summary=(f"The award record (FPDS) gives the contractor's {label} as {value} "
                     f"({name}) on award {contract.piid or contract.award_id}."),
            rationale=(f"{name} is on the screen's list as a "
                       f"{lex.jurisdiction_tier(name)} jurisdiction. A contractor "
                       f"registered or incorporated there may be owned or controlled from "
                       f"there: confirm its ownership chain in SAM.gov and any FOCI "
                       f"mitigation on file with DCSA."),
            evidence=f"{field_name}={value} on {contract.piid or contract.award_id}",
            source="fpds", source_url=contract.usaspending_url or contract.source_url,
            jurisdiction=name, is_new=ctx.is_new))

    if contract.foreign_owned_and_located:
        score = _score("STRUCTURE", ctx, 2.0)
        signals.append(Signal(
            rule_id="STRUCT-FOREIGN-OWNED-01", category="STRUCTURE", severity=_sev(score),
            score=score, title="FPDS flags contractor as foreign owned and located",
            summary=(f"The contractor certified itself as foreign owned and located, as "
                     f"the award record (FPDS) shows on {contract.piid or contract.award_id}."),
            rationale=("A cleared contractor under foreign ownership, control or influence "
                       "needs measures approved by DCSA to mitigate it (32 CFR 117.11). "
                       "Verify the instrument on file (a special security agreement, proxy "
                       "agreement or board resolution) and that it covers this award."),
            evidence=f"isForeignOwnedAndLocated=true on {contract.piid or contract.award_id}",
            source="fpds", source_url=contract.usaspending_url, is_new=ctx.is_new))

    if contract.is_foreign_government:
        # A foreign government holding a US award directly is FOCI at its
        # plainest: no ownership chain to trace, the government is the party.
        # Some of these are legitimate (an allied ministry under an FMS case),
        # which is why it asks rather than concludes.
        score = _score("STRUCTURE", ctx, 2.5)
        signals.append(Signal(
            rule_id="STRUCT-FOREIGN-GOV-01", category="STRUCTURE", severity=_sev(score),
            score=score, title="Awardee is registered as a foreign government",
            summary=(f"The award record (FPDS) shows the awardee of "
                     f"{contract.piid or contract.award_id} is a foreign government."),
            rationale=("Some such awards are proper, for example under a Foreign Military "
                       "Sales case. Offerors on certain DoD contracts must disclose "
                       "ownership or control by a foreign government (DFARS "
                       "252.209-7002); confirm the basis for the award and that it was "
                       "made knowingly to a foreign government."),
            evidence=f"isForeignGovernment=true on {contract.piid or contract.award_id}",
            source="fpds", source_url=contract.usaspending_url, is_new=ctx.is_new))

    funds = foreign_funds(contract.foreign_funding)
    if funds:
        score = _score("STRUCTURE", ctx, 1.2)
        signals.append(Signal(
            rule_id="STRUCT-FOREIGN-FUNDING-01", category="STRUCTURE", severity=_sev(score),
            score=score, title="Award is paid for with foreign funds",
            summary=(f"The award record (FPDS) shows award "
                     f"{contract.piid or contract.award_id} is paid for with foreign "
                     f"funds ({funds})."),
            rationale=("Foreign Military Sales money is normal on some awards (DFARS "
                       "subpart 225.73). Confirm whose funds they are, that they are as "
                       "recorded, and whether that was disclosed."),
            evidence=f"Foreign funding: {funds} on {contract.piid or contract.award_id}",
            source="fpds", source_url=contract.usaspending_url, is_new=ctx.is_new))
    return signals


# FPDS codes the foreign-funding field: A and B are foreign money, X is "not
# applicable" — what nearly every award carries. Read as a flag, "X" flagged
# 494 of 495 AFWERX contractors. USAspending spells the values out.
FOREIGN_FUNDING_CODES = {"A": "Foreign Funds FMS", "B": "Foreign Funds non-FMS"}


def foreign_funds(value: str) -> str:
    """The foreign funding an award records, readably, or "" for none."""
    v = (value or "").strip()
    if v.upper() in FOREIGN_FUNDING_CODES:
        return FOREIGN_FUNDING_CODES[v.upper()]
    return v if "foreign funds" in v.lower() else ""


# Where screening-list matches come from: the lists (connectors.screening_lists),
# and "ofac" for documents stored by earlier versions, which read the SDN list.
LIST_SOURCES = ("screening_lists", "ofac")

# How good the name match is -> (rule, severity, weight, how it is said).
SANCTION_MATCHES = {
    "exact": ("SANCTION-01", "critical", 2.6, "has the same name as"),
    "core": ("SANCTION-02", "high", 1.6, "has the same distinctive name as"),
    "variant": ("SANCTION-03", "medium", 0.9, "has a name close to that of"),
    # One distinctive word in common (screening_lists.strength), raised only
    # with something beyond the name: the contractor abroad, or the listed
    # company at an address in the United States.
    "single": ("SANCTION-03", "medium", 0.9, "shares a distinctive word of its name with"),
    # Not exact, and the listed company is abroad while nothing marks this
    # contractor as its U.S. arm: kept on the record, not raised.
    "abroad": ("SANCTION-04", "low", 0.3, "has a name like that of"),
}

# What being on each list means, in a sentence, for a reader who has not met
# the list before.
LIST_MEANING = {
    "Treasury SDN list": "U.S. persons are generally barred from dealing with anyone "
                         "on this list, and its property in the U.S. is blocked.",
    "Commerce Entity List": "Exporting, re-exporting or transferring items subject to "
                            "U.S. export rules to a listed party needs a licence, "
                            "usually refused.",
    "Commerce Military End User list": "Certain U.S. items may not go to a listed party "
                                       "without a licence, because of its military use.",
    "Commerce Unverified List": "The Commerce Department could not verify this party's "
                                "bona fides; exports to it need extra checks.",
    "Commerce Denied Persons List": "This party has lost U.S. export privileges.",
    "State Department ITAR debarred list": "This party is barred from taking part in "
                                           "exporting U.S. defence articles and services.",
    "Treasury Chinese military companies list (CMIC)": "Treasury lists it as part of "
                                                       "China's military-industrial "
                                                       "complex; U.S. persons may not "
                                                       "buy its public securities.",
    "Treasury sectoral sanctions list (SSI)": "Some kinds of financing and dealings with "
                                              "this party are prohibited.",
}


def rule_sanctions_hit(doc: Document, ctx: RuleContext) -> list[Signal]:
    """The contractor, its parent or one of its 5% holders has a name on a U.S.
    sanctions or export screening list. Always a name match: graded by how
    good it is, and by whether the listed company is abroad while nothing
    marks this contractor as its U.S. arm."""
    if doc.source not in LIST_SOURCES:
        return []
    meta = doc.meta or {}
    kind = meta.get("match") or "variant"          # an earlier version's fuzzy match
    corroborated = ""
    if kind == "single":
        # One ordinary word in common is how "4 STAR TECHNOLOGIES" met "JSC
        # STAR" in Perm. Without something beyond the name it is not raised.
        if _foreign_contractor(ctx):
            corroborated = "the contractor's awards place it outside the United States"
        elif meta.get("listed_countries") and not meta.get("listed_abroad"):
            corroborated = "the listed company has an address in the United States"
        else:
            return []
    elif kind != "exact" and meta.get("listed_abroad") and not meta.get("us_arm") \
            and not _foreign_contractor(ctx):
        kind = "abroad"
    rule_id, severity, weight, how = SANCTION_MATCHES.get(kind, SANCTION_MATCHES["variant"])
    whose = meta.get("whose") or "contractor"
    listed = meta.get("list") or "a U.S. screening list"
    entry = meta.get("entry") or doc.title
    who = ("The contractor" if whose == "contractor" else
           "The contractor's parent" if whose == "parent" else
           f"A 5% holder of the contractor ({meta.get('screened_name', '')})")
    summary = _sentence(f"{who} {how} {entry}, on the {listed}.",
                        "This is a name match only, not yet confirmed against the entry's "
                        "identifiers.")
    rationale = ((LIST_MEANING.get(listed, "") + " " if LIST_MEANING.get(listed) else "")
                 + "This is a name match only: confirm it against the entry's addresses "
                   "and identifiers before acting on it.")
    if kind == "abroad":
        rationale += (f" The listed company's addresses are in "
                      f"{meta.get('listed_countries') or 'other countries'}, and nothing in "
                      f"this contractor's name marks it as that company's U.S. arm, so it "
                      f"is recorded rather than flagged.")
    if corroborated:
        rationale += (f" Only one distinctive word of the two names is the same; it is "
                      f"raised because {corroborated}.")
    score = _score("SANCTIONS", ctx, weight * (0.8 if whose != "contractor" else 1.0))
    return [Signal(
        rule_id=rule_id, category="SANCTIONS", severity=severity, score=score,
        title=f"Name on the {listed}: {entry}",
        summary=summary, rationale=rationale, evidence=doc.text[:900], source=doc.source,
        source_url=doc.url, is_new=ctx.is_new)]


def _foreign_contractor(ctx: RuleContext) -> bool:
    """Whether the awards place the contractor outside the United States."""
    return any(c and c.strip().upper() not in ("USA", "US", "UNITED STATES")
               for c in ctx.entity.countries)


def rule_sam_exclusion(doc: Document, ctx: RuleContext) -> list[Signal]:
    """The contractor, or its parent, is on SAM.gov's list of excluded parties.

    By UEI or CAGE the record is this contractor. By name it may not be, and
    says so — the same footing as an OFAC name match.
    """
    if doc.source != "sam_exclusions":
        return []
    meta = doc.meta or {}
    basis, whose = meta.get("match_basis", ""), meta.get("whose", "contractor")
    what = (f"{meta.get('exclusion_type') or 'an exclusion'} entered by "
            f"{meta.get('excluding_agency') or 'a federal agency'}, active since "
            f"{meta.get('active_date') or 'an unrecorded date'}"
            + (f" until {meta['termination_date']}" if meta.get("termination_date") else ""))
    rules = ("FAR subpart 9.4 bars new awards to an excluded party; contracts already "
             "in place may continue unless the agency decides otherwise (FAR 9.405-1). "
             "SAM.gov asks that the whole record be read to see how the exclusion "
             "applies; it is quoted in full on the contractor's page.")
    if whose == "parent":
        rule_id, mult = "EXCL-SAM-PARENT-01", 1.2
        title = "Contractor's parent is excluded from federal awards (SAM.gov)"
        summary = (f"The contractor's parent, matched by UEI, is excluded from federal "
                   f"awards in SAM.gov: {what}.")
        rationale = (f"An exclusion does not automatically extend to affiliates, but the "
                     f"excluding agency may have named them. {rules}")
    elif basis in ("uei", "cage"):
        rule_id, mult = "EXCL-SAM-01", 2.0
        title = "Contractor is excluded from federal awards (SAM.gov)"
        summary = (f"SAM.gov lists the contractor as excluded from federal awards, matched "
                   f"by {basis.upper()}: {what}.")
        rationale = rules
    else:
        rule_id, mult = "EXCL-SAM-NAME-01", 0.6
        title = "Possible SAM.gov exclusion — name match only"
        summary = _sentence(f"an excluded {meta.get('classification', 'party').lower()} in "
                            f"SAM.gov has the contractor's name: {what}.",
                            "No UEI or CAGE ties the record to this contractor.")
        rationale = f"Confirm the identifiers before relying on it. {rules}"
    # The evidence is the whole record, as SAM.gov asks, even when only part of
    # it changed: a quote of the changed lines alone gave the flag a new
    # identity every time the extract's name in its first line changed. A
    # changed record is news only if one of its own fields changed — a type, an
    # agency, a date — and then those fields come first, so that the flag's
    # identity (its rule and the start of its evidence) changes with them
    # (November 2026).
    record = meta.get("_context_text") or doc.text
    if doc.text == record:                  # first seen, or read whole
        is_new, evidence = ctx.is_new, record
    else:                                   # changed since it was last read
        changed = [line for line in doc.text.splitlines()
                   if line.strip() and not line.startswith(EXCLUSION_HEADER)]
        is_new = ctx.is_new and bool(changed)
        evidence = "\n".join([*changed, record]) if changed else record
    ctx = replace(ctx, is_new=is_new)
    score = _score("SANCTIONS", ctx, mult)
    return [Signal(
        rule_id=rule_id, category="SANCTIONS", severity=_sev(score), score=score,
        title=title, summary=summary, rationale=rationale, evidence=evidence[:1500],
        source="sam_exclusions", source_url=doc.url, is_new=is_new)]


def rule_adviser_foreign_domicile(doc: Document, ctx: RuleContext) -> list[Signal]:
    """A holder of the contractor is an SEC-registered adviser domiciled abroad."""
    if doc.source != "iapd":
        return []
    meta = doc.meta or {}
    country = meta.get("country", "")
    if not country or country.strip().lower() in ("united states", "usa", "us"):
        return []
    hits = lex.find_jurisdictions(country)
    if not hits:
        return []
    name, _ = hits[0]
    mult = lex.jurisdiction_multiplier(name)
    score = _score("FOCI", ctx, mult * 0.8)
    investor = meta.get("investor", "")
    stake = ("" if meta.get("percent") is None
             else f", which holds {meta['percent']:g}% of the class,")
    summary = _sentence(f"{investor or 'a holder of the contractor'}{stake} is registered "
                        f"with the SEC as an investment adviser "
                        f"({meta.get('firm_name') or 'name not given'}) whose office is in "
                        f"{country}.")
    return [Signal(
        rule_id="FOCI-IAPD-01", category="FOCI", severity=_sev(score), score=score,
        title=f"Investment adviser holding the contractor is domiciled in {name}",
        summary=summary,
        rationale=(f"Where an adviser in a {lex.jurisdiction_tier(name)} jurisdiction "
                   f"holds or manages an interest in the contractor, the beneficial "
                   f"ownership behind that interest should be identified: foreign "
                   f"ownership is one of the factors DCSA weighs in deciding whether a "
                   f"cleared contractor is under FOCI (32 CFR 117.11). The holding was "
                   f"reported in {meta.get('filing') or 'its ownership filing'}; IAPD lists "
                   f"the adviser as SEC# {meta.get('sec_number') or 'n/a'}."
                   + (" IAPD also records regulatory disclosures against this adviser."
                      if meta.get("has_disclosures") else "")),
        evidence=doc.text[:600], source="iapd", source_url=doc.url,
        jurisdiction=name, is_new=ctx.is_new)]


def rule_ownership_foreign_holder(doc: Document, ctx: RuleContext) -> list[Signal]:
    """A 5%+ holder of the contractor is organised in a listed jurisdiction.

    Read from the holder's own Schedule 13D/13G, so it does not depend on the
    holder being in IAPD — foreign state investors usually are not. Only
    jurisdictions in the lexicon fire, as for every other FOCI rule here: a
    British pension fund holding 6% is ownership by an ally, not a finding.
    """
    meta = doc.meta or {}
    if not meta.get("ownership"):
        return []
    code = meta.get("place_code", "")
    if not code or edgar_codes.is_domestic(code):
        return []
    hits = lex.find_jurisdictions(edgar_codes.place_name(code))
    if not hits:
        return []
    name, _ = hits[0]
    form = meta.get("form", "")
    # A 13D is filed by a holder that may seek to influence control; a 13G
    # certifies it will not. The first is the FOCI question itself.
    active = "13D" in form
    mult = lex.jurisdiction_multiplier(name) * (1.0 if active else 0.6)
    score = _score("FOCI", ctx, mult)
    stake = ("an undisclosed share" if meta.get("percent") is None
             else f"{meta['percent']:g}%")
    tier = lex.jurisdiction_tier(name)
    summary = _sentence(
        f"{meta.get('holder') or 'A holder'}, organised in {name}, reports owning {stake} "
        f"of a class of shares in {meta.get('company') or 'the company'} "
        f"({form.replace('SCHEDULE', 'Schedule')} filed "
        f"{doc.published or 'on an undisclosed date'}).",
        "A Schedule 13D means it has not ruled out seeking to influence control."
        if active else "Its Schedule 13G certifies a passive investment.")
    return [Signal(
        rule_id="FOCI-OWNER-01", category="FOCI", severity=_sev(score), score=score,
        title=f"Beneficial owner of the contractor organised in {name}",
        summary=summary,
        rationale=(f"{name} is on the screen's list as a {tier} jurisdiction"
                   + (", where who stands behind a company is often not public"
                      if tier == "haven" else "") + ". "
                   + ("Under 32 CFR Part 117 (NISPOM), a foreign ability to direct or "
                      "decide matters affecting a cleared contractor, including through "
                      "its shares, is FOCI; a cleared contractor reports to DCSA any "
                      "discussions that may lead to foreign control, with a copy of any "
                      "Schedule 13D it received (32 CFR 117.8)."
                      if active else
                      "A passive holding is the weakest kind of foreign ownership, but "
                      "foreign ownership is one of the factors DCSA weighs (32 CFR "
                      "117.11), and a cleared contractor updates its SF 328 when what it "
                      "reported about foreign interests changes materially (32 CFR "
                      "117.8). The question is who stands behind the holder.")),
        evidence=doc.text[:600], source="sec_edgar", source_url=doc.url,
        jurisdiction=name, is_new=ctx.is_new)]


# 8-K item code -> (category, weight multiplier, what it means for this screen).
# These are structured facts asserted by the registrant to the SEC, so they are
# stronger evidence than any phrase match and are scored as such.
EIGHT_K_ITEMS = {
    "5.01": ("FOCI", 2.0, "Changes in Control of Registrant",
             "The registrant reported a change in control. Where the incoming "
             "controlling party is foreign, this is precisely the event that "
             "triggers a FOCI review and, potentially, a novation under FAR 42.12."),
    "1.03": ("IP_TRANSFER", 2.0, "Bankruptcy or Receivership",
             "The registrant reported bankruptcy or receivership. Intellectual "
             "property is routinely sold free and clear in these proceedings; "
             "Government licence rights must be asserted in the case to survive."),
    "2.01": ("IP_TRANSFER", 1.5, "Completion of Acquisition or Disposition of Assets",
             "Assets changed hands. Confirm whether any technical data, software "
             "or patents relied on for contract performance moved with them."),
    # Weighed as 1.01 is (November 2026): the item code says only that a debt
    # was taken on — a bond issue, a bank line, a lease — not that anything was
    # pledged for it, and at 1.4 Boeing's routine notes were a MEDIUM flag on
    # every Boeing subsidiary holding an award.
    "2.03": ("IP_COLLATERAL", 0.7, "Creation of a Direct Financial Obligation",
             "The registrant took on a direct financial obligation. Low weight on its "
             "own — most are unsecured notes or ordinary bank credit — so it warrants a "
             "look at whether the debt is secured, and on what, rather than a "
             "conclusion. A secured facility can carry an all-assets lien that "
             "captures the patent estate."),
    "2.04": ("IP_COLLATERAL", 1.3, "Triggering Event Accelerating a Financial Obligation",
             "An acceleration or default event was reported, which brings any "
             "security interest over intellectual property closer to enforcement."),
    "3.02": ("FOCI", 1.2, "Unregistered Sales of Equity Securities",
             "Equity was issued outside a registered offering. Private placements "
             "are a common route for foreign capital to take a position without "
             "an obvious public disclosure."),
    "1.01": ("IP_COLLATERAL", 0.7, "Entry into a Material Definitive Agreement",
             "A material agreement was entered into. Low weight on its own — it "
             "is the wrapper for both routine commercial deals and security "
             "agreements, so it warrants a look rather than a conclusion."),
}


# What each item says happened, in a sentence, for the top of a notice.
EIGHT_K_MEANING = {
    "5.01": "Control of the company has changed.",
    "1.03": "The company has entered bankruptcy or receivership.",
    "2.01": "The company has completed buying or selling significant assets.",
    "2.03": "The company has taken on a significant new debt.",
    "2.04": "An event has accelerated or increased a debt the company owes.",
    "3.02": "The company sold shares outside a registered offering.",
    "1.01": "The company signed a significant agreement; the 8-K says what it is.",
}


def rule_edgar_8k_items(doc: Document, ctx: RuleContext) -> list[Signal]:
    """Score 8-K item codes as structured facts rather than prose.

    EDGAR's item codes are the highest-quality signal the filing index offers:
    the registrant itself is asserting "this filing is about a change in
    control". Reading them from metadata avoids inferring the same thing from
    English text, which is both weaker and easy to get wrong.
    """
    codes = (doc.meta or {}).get("item_codes") or []
    if not codes:
        return []
    company = (doc.meta or {}).get("company", "the registrant")
    signals: list[Signal] = []
    for code in codes:
        entry = EIGHT_K_ITEMS.get(str(code).strip())
        if not entry:
            continue
        category, mult, label, explanation = entry
        score = _score(category, ctx, mult)
        signals.append(Signal(
            rule_id=f"EDGAR-8K-{code}", category=category, severity=_sev(score),
            score=score, title=f"8-K Item {code}: {label}",
            summary=_sentence(f"{company} reported Item {code} ({label}) in an 8-K filed "
                              f"{doc.published or 'on an undisclosed date'}.",
                              EIGHT_K_MEANING.get(str(code).strip(), "")),
            rationale=explanation,
            evidence=f"SEC Form 8-K, Item {code} — {label}",
            source="sec_edgar", source_url=doc.url, is_new=ctx.is_new))
    return signals


def rule_release_disclosure(doc: Document, ctx: RuleContext) -> list[Signal]:
    """A company published a legal or financial release that was not there before.

    Scored at zero, deliberately. That something was announced is not evidence
    of risk — the other rules read the release's text for that, and score what
    they find. A quarterly results release every quarter adding weight to a
    contractor would inflate severity on a calendar, which is the kind of false
    positive that teaches reviewers to stop reading.

    It exists so a person can ask to be told: "notify me of any new legal
    disclosure" needs a signal to hang on, and this is it. Only a release that
    is new since the last screen produces one, so an unchanged feed is silent.
    """
    kind = (doc.meta or {}).get("release_kind")
    if kind not in ("legal", "financial") or not ctx.is_new:
        return []
    headline = doc.title.split(" — ", 1)[-1] if " — " in doc.title else doc.title
    rule_id = "RELEASE-LEGAL-01" if kind == "legal" else "RELEASE-FINANCIAL-01"
    label = "legal" if kind == "legal" else "financial"
    return [Signal(
        rule_id=rule_id, category="DISCLOSURE", severity="info", score=0.0,
        title=f"New {label} disclosure: {headline[:120]}",
        summary=(f"{ctx.entity.name} published a new {label} release"
                 f"{' on ' + doc.published if doc.published else ''}: {headline[:200]}."),
        rationale=(f"{ctx.entity.name} published a {label} release"
                   f"{' on ' + doc.published if doc.published else ''} that was not "
                   f"present at the previous screen. Recorded so it can raise a "
                   f"notice where that has been asked for; it carries no risk "
                   f"weight of its own, since other rules score what it says."),
        evidence=headline[:300], source="company release",
        source_url=doc.url, is_new=True)]


# ------------------------------------------------------------ the company's people
# people.py reads them from the company's Form D and finds their ties; these
# rules say so. Flags about the company, naming no one: who it is is shown to
# signed-in accounts. They raise no notice yet (policy.SITE_ONLY_CATEGORIES).

PEOPLE_SOURCE = "people"
# (tie, tier) -> (rule, severity, base score). Scored like the others — up by
# NEW_EVIDENCE_MULTIPLIER when new, which a first screen takes back — so the
# rating stays the rule's.
PERSON_TIES = {
    ("place", "statutory"): ("PERSON-PLACE-01", "medium", 10.0),
    ("place", "lower"): ("PERSON-PLACE-02", "low", 4.0),
    ("listed", ""): ("PERSON-LIST-01", "high", 20.0),
    # people_sources.py: FARA by its principals' countries; Offshore Leaks;
    # OpenSanctions by why it lists them.
    ("fara", "statutory"): ("PERSON-FARA-01", "medium", 10.0),
    ("fara", "lower"): ("PERSON-FARA-01", "low", 4.0),
    ("fara", ""): ("PERSON-FARA-01", "low", 4.0),
    ("offshore", ""): ("PERSON-OFFSHORE-01", "low", 4.0),
    ("opensanctions", "sanction"): ("PERSON-OPENSANCTIONS-01", "high", 20.0),
    ("opensanctions", "concern"): ("PERSON-OPENSANCTIONS-01", "medium", 10.0),
    ("opensanctions", ""): ("PERSON-OPENSANCTIONS-01", "low", 4.0),
}
_PERSON_WHY = {
    "fara": ("Registering under FARA is lawful, and the point of the law: it is a disclosed "
             "tie to a foreign principal. A director or officer who acts for one is a "
             "foreign interest in the company's management (32 CFR 117.11)."),
    "offshore": ("Owning or running an offshore company or trust is lawful, and ICIJ's "
                 "database says so. It is listed because offshore structures "
                 "are how ownership is kept out of view."),
    "opensanctions": ("OpenSanctions gathers sanctions lists and records of politically "
                      "exposed people worldwide; a politically exposed person of a country of "
                      "concern, or their relative or associate, in a company's management is "
                      "a channel of foreign influence."),
}
_ADDRESS_IS = ("An address is where the filing says the person can be reached — not their "
               "citizenship, and not where their loyalties lie.")
_FOCI_ASKS = ("A FOCI review asks whether foreign persons hold key positions in a company "
              "(32 CFR 117.11); the company can say. Who it is is shown to signed-in accounts.")


def rule_person_tie(doc: Document, ctx: RuleContext) -> list[Signal]:
    """A director, officer or promoter named on the company's Form D with an
    address in a country of concern, or with the same name and country as an
    individual on a U.S. sanctions or export list."""
    if doc.source != PEOPLE_SOURCE:
        return []
    meta = doc.meta or {}
    tie = meta.get("tie")
    role = meta.get("role") or "related person"
    level = (meta.get("tier") or "") if tie in ("place", "fara", "opensanctions") else ""
    found = PERSON_TIES.get((tie, level))
    if found is None:
        return []
    rule_id, severity, base = found
    score = round(base * (NEW_EVIDENCE_MULTIPLIER if ctx.is_new else 1.0), 2)
    if tie == "place":
        # Here, not at the top: people.py reaches the connectors, which reach
        # this module.
        from ..people import TIER_SAID
        country = meta.get("country") or "another country"
        title = (f"{_article(role).capitalize()} {role} named on the company's Form D gives "
                 f"an address in {country}")
        summary = _sentence(doc.text, f"{country[:1].upper() + country[1:]} is "
                                      f"{TIER_SAID.get(level, '')}.")
        rationale = _sentence(_ADDRESS_IS, _FOCI_ASKS)
    elif tie in _PERSON_WHY:
        title = (doc.title.split(": ", 1)[-1] if ": " in doc.title else doc.title)
        title = title[:1].upper() + title[1:]
        summary = doc.text
        rationale = _sentence(
            "Not confirmed: a name and a place are not a person; the record says who.",
            _PERSON_WHY[tie], "Who it is, and the record, are shown to signed-in accounts.")
    else:
        listed = meta.get("list") or "a U.S. sanctions or export list"
        title = (f"{_article(role).capitalize()} {role} named on the company's Form D has the "
                 f"same name and country as an individual on the {listed}")
        summary = doc.text
        rationale = _sentence(
            "Not confirmed: a name and a country are not a person"
            + (", and the list gives a date of birth, which a Form D does not."
               if meta.get("has_birth_date") else "."),
            "Most such matches are another person of the same name.",
            LIST_MEANING.get(listed, ""),
            "Who it is, and the list's entry, are shown to signed-in accounts.")
    return [Signal(rule_id=rule_id, category="PEOPLE", severity=severity, score=score,
                   title=title, summary=summary, rationale=rationale,
                   evidence=doc.text[:900], source=PEOPLE_SOURCE, source_url=doc.url,
                   is_new=ctx.is_new)]


PEOPLE_RULES = [rule_person_tie]


# ------------------------------------------------------------ the company's finances
# financials.py reads its statements (or, for a private company, its Form D
# record) for how likely it is to need money soon. An outlook, not evidence:
# never above MEDIUM, and on the site only (policy.SITE_ONLY_CATEGORIES).

FINANCE_SOURCE = "financials"
FINANCE_SCORES = {"low": 4.0, "medium": 10.0}
_WHY_MONEY = ("A company that needs money soon has fewer choices about where it comes from. "
              "New loans are usually secured on what it owns, its patents among them (an IP "
              "lien); new investors, when money is scarce, can include foreign ones (FOCI). "
              "This is a forecast, not a finding: a reason to watch its next filings.")


def rule_financial_outlook(doc: Document, ctx: RuleContext) -> list[Signal]:
    """What a company's finances suggest about its need for new money."""
    meta = doc.meta or {}
    if doc.source != FINANCE_SOURCE or not meta.get("indicator"):
        return []
    level = meta.get("level") if meta.get("level") in FINANCE_SCORES else "low"
    score = round(FINANCE_SCORES[level] * (NEW_EVIDENCE_MULTIPLIER if ctx.is_new else 1.0), 2)
    whose = meta.get("company") or ""
    # financials.documents says where each was read from: the statements, the
    # Form D notices, or (a going-concern doubt) the filing it quotes.
    origin = meta["origin"] if "origin" in meta else (
        f"From the financial statements of {whose}." if whose else "")
    return [Signal(rule_id=meta["indicator"], category="FINANCE",
                   severity=level, score=score, title=doc.title,
                   summary=_sentence(doc.text, origin),
                   rationale=_WHY_MONEY, evidence=doc.text[:900], source=FINANCE_SOURCE,
                   source_url=doc.url, is_new=ctx.is_new)]


FINANCE_RULES = [rule_financial_outlook]
# Documents of these sources are read by their own rules alone.
OWN_RULES = {PEOPLE_SOURCE: PEOPLE_RULES, FINANCE_SOURCE: FINANCE_RULES}

DOCUMENT_RULES = [
    rule_edgar_8k_items,
    rule_foci_jurisdiction,
    rule_ip_collateral,
    rule_ip_transfer,
    rule_uspto_security_interest,
    rule_sanctions_hit,
    rule_adviser_foreign_domicile,
    rule_sam_exclusion,
    rule_ownership_foreign_holder,
    rule_release_disclosure,
]


# ----------------------------------------------------------------- evaluation

def evaluate_documents(docs: list[tuple[Document, Change | None]],
                       ctx_entity: Entity, contracts: list[Contract]) -> list[Signal]:
    """Run every document rule. When a Change is supplied, rules see only the
    newly-added text so we report movement rather than steady state."""
    signals: list[Signal] = []
    for doc, change in docs:
        is_new = bool(change and change.kind == "new")
        scoped = doc
        if change and change.kind == "modified" and change.added_text.strip():
            scoped = Document(source=doc.source, key=doc.key, title=doc.title,
                              url=doc.url, text=change.added_text,
                              published=doc.published, doc_type=doc.doc_type,
                              meta={**(doc.meta or {}), "_context_text": doc.text})
            is_new = True
        elif change and change.kind == "unchanged":
            is_new = False
        ctx = RuleContext(entity=ctx_entity, contracts=contracts, is_new=is_new,
                          source_url=doc.url)
        change_note = _change_note(doc, change)
        # What a company files about its people, and the reading of its
        # finances, are read by their own rules alone: "an address in Shenzhen,
        # China" is not a document naming China, and "debt" in a ratio's
        # summary is not a filing about debt.
        for rule in OWN_RULES.get(doc.source, DOCUMENT_RULES):
            try:
                fired = rule(scoped, ctx)
            except Exception:  # a bad rule must not sink the run
                continue
            # Stamped here rather than in each rule: the document is already in
            # scope, and ten constructors that each have to remember a field is
            # ten chances to forget it.
            for signal in fired:
                signal.document_key = doc.key
                # What changed, said only of a flag that is news: an exclusion
                # whose record is the same but for its first line is not one
                # (rule_sam_exclusion), and "text added" would say it was.
                signal.change = change_note if signal.is_new or change is None \
                    or change.kind != "modified" else ""
            signals.extend(fired)
    return signals


def _change_note(doc: Document, change: Change | None) -> str:
    """What changed to put this document in front of the rules, in words."""
    if change is None:
        return ""
    if change.kind == "modified" and change.added_text.strip():
        when = (change.previous_seen_at or "")[:10]
        return ("Text added to this document since it was last read"
                + (f" on {when}" if when else "") + "; the evidence is in the new text.")
    if change.kind == "new":
        filed = (doc.published or "")[:10]
        return ("A document first seen in this screen"
                + (f", filed {filed}" if filed else "") + ".")
    return ""


def evaluate_contracts(contracts: list[Contract], entity: Entity) -> list[Signal]:
    ctx = RuleContext(entity=entity, contracts=contracts)
    out: list[Signal] = []
    for c in contracts:
        out.extend(rule_contract_structural(c, ctx))
    return out


def _jurisdiction_of(value: str) -> str:
    """Best name for a country code or country string, or "" if unflagged."""
    name = lex.COUNTRY_CODE_TO_JURISDICTION.get((value or "").upper())
    if name:
        return name
    hits = lex.find_jurisdictions(value or "")
    return hits[0][0] if hits else ""


def _record_change(ch: dict, piid: str) -> str:
    """An award record's change in words: which field, from what, to what."""
    label = ch.get("label") or (ch.get("field") or "").replace("_", " ")
    old, new = ch.get("old") or "blank", ch.get("new") or "blank"
    return f"On award {piid}, the {label} was \u201c{old}\u201d and is now \u201c{new}\u201d."


def evaluate_contract_changes(changes: list[dict], entity: Entity,
                              contracts: list[Contract]) -> list[Signal]:
    """Signals from an award's record moving between screens.

    The document side of this tool has always treated a change as worth more
    than a standing fact — a clause that appeared last week is evidence in a
    way the same clause sitting in a filing for nine years is not. The contract
    record had no equivalent: an award that changed hands, or a contractor that
    re-registered abroad, was written over in place and read afterwards as
    though it had always been that way.

    Every signal here is `is_new` by construction. There is no baseline case:
    `save_contract` reports nothing for a first sighting.
    """
    ctx = RuleContext(entity=entity, contracts=contracts, is_new=True)
    out: list[Signal] = []
    seen_novation = False

    for ch in changes:
        field, old, new = ch.get("field"), ch.get("old", ""), ch.get("new", "")
        piid = ch.get("piid") or ch.get("contract_key") or ""
        url = contracts[0].usaspending_url if contracts else ""
        before = len(out)

        # A novation shows up as the UEI and the entity key moving together.
        # They are the same event, so it is reported once.
        if field in ("entity_key", "recipient_uei"):
            if seen_novation:
                continue
            seen_novation = True
            score = _score("STRUCTURE", ctx, 1.5)
            out.append(Signal(
                rule_id="CHANGE-NOVATION-01", category="STRUCTURE", severity=_sev(score),
                score=score, title="Award now recorded against a different contractor",
                summary=_sentence(f"award {piid} was recorded against {old} and now reads "
                                  f"{new}.",
                                  "The award appears to have passed to a different company."),
                rationale=(
                    "A contract passes to another company only through a novation "
                    "agreement (FAR 42.1204), and that agreement is where a change of "
                    "ownership would be documented. Confirm the novation package "
                    "(SF 30, successor-in-interest agreement) and whether a FOCI "
                    "review accompanied it."),
                evidence=f"{field}: {old} -> {new} on {piid}",
                source="usaspending/fpds", source_url=url, is_new=True))

        elif field in ("country_of_incorporation", "recipient_country"):
            name = _jurisdiction_of(new)
            # An unflagged destination is still a structural change worth a
            # line; it just does not carry a jurisdiction's weight.
            mult = lex.jurisdiction_multiplier(name) if name else 0.8
            score = _score("STRUCTURE", ctx, mult)
            where = "country of incorporation" if field == "country_of_incorporation" \
                else "registered address country"
            tier = f", {lex.jurisdiction_tier(name)} tier" if name else ""
            out.append(Signal(
                rule_id="CHANGE-COUNTRY-01", category="STRUCTURE", severity=_sev(score),
                score=score,
                title=f"Contractor {where} changed: {old} → {new}",
                summary=(f"The contractor's {where} on award {piid} changed from {old} to "
                         f"{new}{f' ({name}{tier})' if name else ''}."),
                rationale=(
                    "A registered seat moving is the most direct structural indicator "
                    "available in the contract record. Confirm the ownership chain and "
                    "whether the change was reported to the cognisant security office "
                    "(32 CFR 117.8)."),
                evidence=f"{field}: {old} -> {new} on {piid}",
                source="usaspending/fpds", source_url=url,
                jurisdiction=name, is_new=True))

        elif field == "foreign_owned" and str(new) == "1":
            score = _score("STRUCTURE", ctx, 2.0)
            out.append(Signal(
                rule_id="CHANGE-FOREIGN-OWNED-01", category="STRUCTURE",
                severity=_sev(score), score=score,
                title="Contractor newly self-certifies as foreign owned and located",
                summary=(f"On award {piid}, the contractor now certifies that it is foreign "
                         f"owned and located; at the last screen it did not."),
                rationale=(
                    "The certification is the contractor's own, so its changing says "
                    "something about the ownership did. Verify the FOCI mitigation on "
                    "file (32 CFR 117.11) covers the award in its current form."),
                evidence=f"foreign_owned: {old or '0'} -> 1 on {piid}",
                source="fpds", source_url=url, is_new=True))

        for signal in out[before:]:
            signal.change = signal.change or _record_change(ch, piid)
    return out


def correlate(signals: list[Signal], contracts: list[Contract]) -> list[Signal]:
    """Compound rule: foreign nexus AND an IP encumbrance is worse than either.

    This is the case the tool exists to catch — an offshore investor arriving at
    a contractor whose patents are already pledged.
    """
    # Both halves must stand on their own before they are allowed to compound.
    # Two weak observations do not make a strong one: a bare geographic mention
    # of a jurisdiction plus generic credit-agreement vocabulary describes an
    # ordinary company, and escalating that pair to CRITICAL is how the tool
    # would earn a reputation for crying wolf.
    MIN_RANK = SEVERITY_ORDER.index("medium")
    foci = [s for s in signals
            if s.category in ("FOCI", "STRUCTURE") and s.jurisdiction
            and s.rule_id != "FOCI-MENTION-01" and not _passive_holding(s)
            and s.severity_rank() >= MIN_RANK]
    ip = [s for s in signals
          if s.category in ("IP_COLLATERAL", "IP_TRANSFER")
          and s.severity_rank() >= MIN_RANK]
    if not (foci and ip):
        return []
    worst = max(foci, key=lambda s: s.score)
    worst_ip = max(ip, key=lambda s: s.score)
    ip_clauses: list[str] = []
    for c in contracts:
        ip_clauses.extend(x for x in c.ip_clause_hits if x not in ip_clauses)
    score = round((worst.score + worst_ip.score) * 0.9, 2)
    rationale = (
        "Each finding is a question on its own. Together they describe a way "
        "technology developed under Government contracts could come under foreign "
        "control (through a foreclosure, a sale or a change of control) without a "
        "novation or FOCI review ever reaching the contracting officer.")
    if ip_clauses:
        rationale += (f" Affected awards cite {'; '.join(ip_clauses[:3])}.")
    # What the two findings are, a sentence each: the first sentence of each
    # one's own summary says what was found.
    summary = " ".join(first_sentence(s.summary) if s.summary else s.title.rstrip(".") + "."
                       for s in (worst, worst_ip))
    ip_kind = ("IP pledged to lenders" if worst_ip.category == "IP_COLLATERAL"
               else "an IP transfer or distress")
    return [Signal(
        rule_id="COMPOUND-01", category="FOCI", severity=_sev(score),
        score=score, title=f"Compound risk: a {worst.jurisdiction} connection and {ip_kind}",
        summary=summary, rationale=rationale,
        evidence=f"{worst.title} + {worst_ip.title}",
        source="correlation", source_url=worst.source_url,
        jurisdiction=worst.jurisdiction,
        is_new=worst.is_new or worst_ip.is_new)]


def _passive_holding(signal: Signal) -> bool:
    """A holder's Schedule 13G: it certifies the holding is passive, with no
    aim of control. Raised on its own, but not one half of "a path to foreign
    control" — seen on the live site as Invesco Ltd. (organised in Bermuda,
    run from Atlanta) holding 10% of Amentum, which with Amentum's ordinary
    secured credit facility made a HIGH notice."""
    return signal.rule_id == "FOCI-OWNER-01" and "13G" in signal.evidence


def as_baseline(signals: list[Signal]) -> list[Signal]:
    """A contractor's first screen: nothing in it is news, so nothing is
    marked or scored as new — except evidence strong enough to be CRITICAL
    regardless.

    The rules have already scored "new" evidence up (NEW_EVIDENCE_MULTIPLIER);
    this takes that back as well. Clearing the flag alone left a first screen
    rated as if every document in it were news: Amentum's first screen came
    out HIGH, where a second, reading the same documents, would have said
    MEDIUM."""
    for s in signals:
        if s.severity == "critical":
            continue
        if s.is_new:
            score = round(s.score / NEW_EVIDENCE_MULTIPLIER, 2)
            # A severity the rule set by kind (a sanctions match) stays; one
            # read off the score follows it.
            if s.severity == band(s.score):
                s.severity = band(score)
            s.score = score
        s.is_new = False
        s.change = ""
    return signals


# ------------------------------------------------- an established company
# A company this size, or this deep in federal programmes, borrows, signs
# credit agreements, buys and sells businesses, works abroad and has index
# funds among its shareholders as a matter of course. Flagged for those, Boeing
# and Booz Allen were rated MEDIUM with nothing in the news (November 2026):
# the rules were reading ordinary business as risk. For them those flags are
# shown but not rated. What would be news at any size still is: sanctions and
# exclusions, a change of control, bankruptcy or a default, a holder that may
# seek control (Schedule 13D), a holder from China, Russia, Iran or North
# Korea, foreign ownership recorded on its awards, and its own filings
# doubting it can carry on.
ESTABLISHED_REVENUE = 1_000_000_000     # a year's revenue, in its own statements
ESTABLISHED_AWARDS = 1_000_000_000      # or federal awards, in those read for it
ROUTINE_WHEN_ESTABLISHED = {
    "EDGAR-8K-1.01", "EDGAR-8K-2.01", "EDGAR-8K-2.03", "EDGAR-8K-3.02",
    "IPCOL-01", "IPXFER-01",
    "FOCI-MENTION-01", "FOCI-JURIS-01", "FOCI-JURIS-02",
    "STRUCT-FOREIGN-FUNDING-01",
}
ESTABLISHED_NOTE = (
    "Not counted in the rating: {why}. For a company that size, borrowing, buying and "
    "selling businesses, working abroad and having investment funds among its "
    "shareholders are ordinary business. Sanctions, exclusions, a change of control, "
    "bankruptcy or default, a holder that may seek control, and doubt in its own filings "
    "that it can carry on would still count.")


def routine_when_established(signal: Signal) -> bool:
    """Whether this flag describes ordinary business at an established company."""
    if signal.category == "FINANCE":
        return signal.rule_id != "FIN-GOING-CONCERN-01"
    if signal.rule_id in ("FOCI-OWNER-01", "FOCI-IAPD-01"):
        # A passive holding, or a holder's adviser, abroad — unless it is in a
        # country of concern itself.
        covered = lex.jurisdiction_tier(signal.jurisdiction) == "covered"
        passive = signal.rule_id == "FOCI-IAPD-01" or _passive_holding(signal)
        return passive and not covered
    return signal.rule_id in ROUTINE_WHEN_ESTABLISHED


def as_established(signals: list[Signal], why: str) -> list[Signal]:
    """An established company's routine flags kept for the record, rated INFO
    at no weight, saying why (`why`: "The Boeing Company reported $66.5
    billion in revenue for the year to 2025-12-31"). The rest are untouched."""
    if not why:
        return signals
    note = ESTABLISHED_NOTE.format(why=why)
    for s in signals:
        if routine_when_established(s):
            s.severity, s.score = "info", 0.0
            s.rationale = f"{s.rationale} {note}".strip()
    return signals


def billions(amount: float) -> str:
    """$66.5 billion, $1.2 billion, $850 million."""
    if amount >= 1e9:
        return f"${amount / 1e9:,.1f} billion"
    return f"${amount / 1e6:,.0f} million"


def dedupe(signals: list[Signal]) -> list[Signal]:
    seen: set[tuple] = set()
    out: list[Signal] = []
    for s in sorted(signals, key=lambda x: -x.score):
        key = (s.rule_id, s.jurisdiction, s.evidence[:160])
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
    return out


MIN_RULE_WEIGHT = 0.0
MAX_RULE_WEIGHT = 5.0


def apply_rule_settings(signals: list[Signal],
                        settings: dict[str, dict]) -> list[Signal]:
    """Drop signals from disabled rules and rescale the rest.

    Applied before `build_finding`, so a disabled rule cannot reach the
    compound rule either: a rule an analyst has retired should not be able to
    escalate something through the back door by pairing with another.

    Rescaling recomputes the severity band from the new score rather than
    keeping the old label. A signal scored down to 2.0 that still reads
    "critical" would be worse than not rescaling at all.
    """
    if not settings:
        return signals

    kept: list[Signal] = []
    for signal in signals:
        cfg = settings.get(signal.rule_id)
        if cfg and not cfg.get("enabled", True):
            continue
        weight = float((cfg or {}).get("weight", 1.0))
        if cfg and weight != 1.0:
            weight = max(MIN_RULE_WEIGHT, min(MAX_RULE_WEIGHT, weight))
            score = round(signal.score * weight, 2)
            signal = replace(signal, score=score, severity=band(score))
        kept.append(signal)
    return kept


def build_finding(entity: Entity, contracts: list[Contract], signals: list[Signal],
                  run_id: str = "") -> Finding:
    signals = dedupe(signals + correlate(signals, contracts))
    ordered = sorted(signals, key=lambda s: -s.score)
    total, severity = rate([(s.score, s.severity) for s in ordered])
    # The outlook for its finances is a forecast: on its own it takes a
    # company to MEDIUM at most, however many of its flags agree. Evidence
    # rates as ever.
    if any(s.category == "FINANCE" for s in ordered):
        _, found = rate([(s.score, s.severity) for s in ordered if s.category != "FINANCE"])
        cap = SEVERITY_ORDER.index("medium")
        severity = SEVERITY_ORDER[max(SEVERITY_ORDER.index(found),
                                      min(SEVERITY_ORDER.index(severity), cap))]
    return Finding(entity=entity, signals=ordered, contracts=contracts,
                   total_score=total, severity=severity, run_id=run_id)


def rate(flags: list[tuple[float, str]]) -> tuple[float, str]:
    """A finding's total score and rating from its flags' (score, rating).
    Also how a finding recorded under earlier rules is rated again once the
    flags the rules no longer raise are taken out (risk/rescore.py)."""
    ordered = sorted(flags, key=lambda f: -f[0])
    if not ordered:
        return 0.0, "info"

    # Diminishing returns: a pile of weak hits should not out-score one strong
    # one. Steep decay means the composite is dominated by the top signal.
    total = round(sum(score * (0.6 ** i) for i, (score, _) in enumerate(ordered)), 2)
    severity = band(total)

    # Corroboration cap. Accumulating many low-confidence signals must not
    # manufacture a high-severity notice: a prime whose worst individual finding
    # is "medium" should not arrive in a KO's inbox marked CRITICAL. Promotion
    # by one band is allowed only when at least two signals independently reach
    # the top band observed.
    #
    # The top band is the worst flag's, not the highest-scoring one's: a
    # sanctions match is rated by how good the name match is, not by its score
    # (SANCTION_MATCHES), so the two can differ. And a finding is never rated
    # below its worst flag. Read off the score alone, the exact SDN name of a
    # contractor's parent (CRITICAL, scored 24.96 for being the parent's) made
    # a HIGH finding, and a notice headed [HIGH] over a [CRITICAL] flag.
    top_rank = max(SEVERITY_ORDER.index(sev) for _, sev in ordered)
    corroborated = sum(
        1 for _, sev in ordered if SEVERITY_ORDER.index(sev) >= top_rank) >= 2
    cap_rank = min(len(SEVERITY_ORDER) - 1, top_rank + (1 if corroborated else 0))
    rank = max(top_rank, min(SEVERITY_ORDER.index(severity), cap_rank))
    return total, SEVERITY_ORDER[rank]
