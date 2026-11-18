"""How people type the names of agencies, and how the records spell them.

Awards record an agency the long way — "Department of the Navy", "Defense
Advanced Research Projects Agency" — and nobody types that. They type NAVSEA,
or DARPA, or DoD. A search that only matches the recorded spelling answers
"nothing found" to the most natural thing a reader can enter, which is
indistinguishable from the agency having no awards.

The mapping runs both ways on purpose: typing an abbreviation finds the long
name, and typing part of the long name still works, because an alias is
matched as a substring like any other term.

Not exhaustive, and not meant to be. It covers the defence organisations this
tool screens most and the civilian departments that turn up alongside them.
Adding one is a line, and an unknown abbreviation degrades to an ordinary
substring search rather than to an error.
"""
from __future__ import annotations

import re

# Alias -> the spellings that should match it. Lower case throughout; matching
# is substring, so "navy" reaches "Department of the Navy".
AGENCY_ALIASES: dict[str, tuple[str, ...]] = {
    # --- departments -------------------------------------------------------
    "dod": ("department of defense",),
    "dept of defense": ("department of defense",),
    "usaf": ("department of the air force", "air force"),
    "af": ("air force",),
    "usn": ("department of the navy", "navy"),
    "navy": ("department of the navy",),
    "usa": ("department of the army", "army"),
    "army": ("department of the army",),
    "usmc": ("marine corps",),
    "uscg": ("coast guard",),
    "ussf": ("space force",),
    # --- defence agencies and commands -------------------------------------
    "darpa": ("defense advanced research projects agency",),
    "dla": ("defense logistics agency",),
    "disa": ("defense information systems agency",),
    "dtra": ("defense threat reduction agency",),
    "mda": ("missile defense agency",),
    "dha": ("defense health agency",),
    "dcsa": ("defense counterintelligence and security agency",),
    "nga": ("national geospatial-intelligence agency",),
    "nsa": ("national security agency",),
    "nro": ("national reconnaissance office",),
    "socom": ("special operations command",),
    "ussocom": ("special operations command",),
    "transcom": ("transportation command",),
    "centcom": ("central command",),
    "navsea": ("naval sea systems command",),
    "navair": ("naval air systems command",),
    "navwar": ("naval information warfare systems command",),
    "spawar": ("naval information warfare systems command",),
    "navfac": ("naval facilities engineering",),
    "onr": ("office of naval research",),
    "afrl": ("air force research laboratory",),
    "aflcmc": ("air force life cycle management center",),
    "arl": ("army research laboratory",),
    "acc": ("army contracting command",),
    "usace": ("corps of engineers",),
    "ami": ("army materiel command",),
    # --- civilian departments ----------------------------------------------
    "dhs": ("department of homeland security",),
    "doe": ("department of energy",),
    "dot": ("department of transportation",),
    "hhs": ("department of health and human services",),
    "doj": ("department of justice",),
    "dos": ("department of state",),
    "state": ("department of state",),
    "usda": ("department of agriculture",),
    "doc": ("department of commerce",),
    "doi": ("department of the interior",),
    "dol": ("department of labor",),
    "hud": ("department of housing and urban development",),
    "va": ("department of veterans affairs", "veterans affairs"),
    "treasury": ("department of the treasury",),
    "ed": ("department of education",),
    # --- civilian agencies --------------------------------------------------
    "nasa": ("national aeronautics and space administration",),
    "nsf": ("national science foundation",),
    "nih": ("national institutes of health",),
    "cdc": ("centers for disease control",),
    "fda": ("food and drug administration",),
    "cms": ("centers for medicare",),
    "epa": ("environmental protection agency",),
    "gsa": ("general services administration",),
    "nrc": ("nuclear regulatory commission",),
    "noaa": ("national oceanic and atmospheric administration",),
    "faa": ("federal aviation administration",),
    "tsa": ("transportation security administration",),
    "fema": ("federal emergency management agency",),
    "cbp": ("customs and border protection",),
    "ice": ("immigration and customs enforcement",),
    "nist": ("national institute of standards and technology",),
    "sba": ("small business administration",),
    "ssa": ("social security administration",),
}


def expand_agency(query: str) -> list[str]:
    """Every spelling worth matching for what was typed.

    The query itself always comes first, so an unknown abbreviation behaves
    exactly as it did before this module existed.
    """
    q = " ".join((query or "").lower().split())
    if not q:
        return []
    out = [q]
    for spelling in AGENCY_ALIASES.get(q, ()):
        if spelling not in out:
            out.append(spelling)
    # A typed long name should also be reachable from its abbreviation's other
    # spellings — "air force" finding "Department of the Air Force".
    for alias, spellings in AGENCY_ALIASES.items():
        if alias == q:
            continue
        for spelling in spellings:
            if q in spelling and spelling not in out:
                out.append(spelling)
    return out


# Characters that separate one word from the next. Deliberately short: these
# are the ways a person writes a list of names, and nothing else.
_SEPARATORS = ",;|/\t\r\n "
# Trimmed from each end of a word. `%` and `_` are absent on purpose: they are
# SQL wildcards, and a search for one must stay a search for that character.
_EDGE_PUNCTUATION = ".:!?()[]{}\"'`"


def tokens(query: str) -> list[str]:
    """Words to match independently, so word order does not matter.

    "doe jane" and "jane doe" are the same person, and a contracting officer is
    recorded one way while being spoken of the other.

    Only whitespace and list punctuation separate words. Everything else stays
    inside the token, which matters more than it looks: splitting on all
    punctuation would make "SPACE_SYSTEMS" into two words that also match
    "SPACEXSYSTEMS", and in a tool whose job is attribution, matching the
    wrong company is the expensive failure. A `%` or `_` typed in a search
    stays a literal character and is escaped downstream.
    """
    text = (query or "").lower()
    for sep in _SEPARATORS[:-1]:
        text = text.replace(sep, " ")
    # Punctuation at the edge of a word is noise — a middle initial typed
    # "R." has to find a record that stores it as "R". Inside a word it is
    # part of the name and stays, which is what keeps "space_systems" one
    # token rather than two that also match "spacexsystems".
    return [t for t in (w.strip(_EDGE_PUNCTUATION) for w in text.split(" ")) if t]


# ------------------------------------------------------------- company names
# The legal-form word on the end of a company's name is written every way there
# is — Corp, Corp., Corporation, L.L.C., LLC — and an award records one of them.
# A search that demands the one typed misses "Acme Corporation" when the record
# says ACME CORP. When other words were typed, these are left out of the match.
CORPORATE_SUFFIXES = frozenset("""
    co company companies corp corporation inc incorporated llc l.l.c lp l.p llp
    l.l.p ltd limited plc pllc the
""".split())


def company_tokens(query: str) -> list[str]:
    """`tokens`, less legal-form words — unless nothing else was typed."""
    words = tokens(query)
    kept = [w for w in words if w not in CORPORATE_SUFFIXES]
    return kept or words


def company_query(query: str) -> str:
    return " ".join(company_tokens(query))


def _name_words(name: str) -> list[str]:
    return [w for w in tokens(name.replace("-", " ").replace("&", " "))
            if w not in CORPORATE_SUFFIXES]


def close_matches(query: str, names: list[tuple[str, str]], limit: int = 5,
                  cutoff: float = 0.78) -> list[tuple[str, str, float]]:
    """Names that are what was typed, give or take a typo: "lockhed martn"
    finds LOCKHEED MARTIN CORP. `names` is (key, name); returns
    (key, name, score), best first.

    Word by word, so order does not matter, and any word may be the start of
    one — still being typed, or shortened, as "gen dyn". Words under three
    letters must match the start of a word exactly: a one-letter difference in
    a two-letter word is a different word.
    """
    from difflib import SequenceMatcher

    wanted = company_tokens(query)
    if not wanted or sum(len(w) for w in wanted) < 3:
        return []
    found: list[tuple[str, str, float]] = []
    for key, name in names:
        words = _name_words(name or "")
        if not words:
            continue
        total = 0.0
        for typed in wanted:
            best = 0.0
            for word in words:
                if word.startswith(typed):
                    best = 1.0
                    break
                if len(typed) < 3:
                    continue
                # Against the whole word, and against its start one letter
                # longer than what was typed, which allows a dropped letter.
                best = max(best, SequenceMatcher(None, typed, word).ratio(),
                           SequenceMatcher(None, typed, word[:len(typed) + 1]).ratio())
            if best < cutoff:
                break
            total += best
        else:
            found.append((key, name, total / len(wanted)))
    found.sort(key=lambda f: -f[2])
    return found[:limit]


# ------------------------------------------------- what a typed name means
# A name is written many ways that are the same name: "NanoNuclear" and NANO
# NUCLEAR ENERGY INC., "Shield A.I." and SHIELD AI INC, "Boeing Aerospace Ops"
# and BOEING AEROSPACE OPERATIONS, INC. And a name can hold a typed word
# without being that company: USAspending's recipient search finds "apex"
# inside CAPEX CONSTRUCTION LLC. These say which is which, word by word.

# Shortenings that are not the start of the word they stand for ("ops" is not
# how "operations" begins). Those that are — "tech", "sys", "lab" — match as
# the start of a word anyway, where a start is allowed.
ABBREVIATIONS = {
    "ops": "operations", "opns": "operations", "intl": "international",
    "svc": "services", "svcs": "services", "srvcs": "services", "mfg": "manufacturing",
    "natl": "national", "assoc": "associates", "assocs": "associates",
    "mgmt": "management", "govt": "government", "engr": "engineering",
    "engrg": "engineering", "labs": "laboratories", "bros": "brothers",
    "ctr": "center",
}

# How a contractor's name answers a name somebody typed, best first.
SAME_NAME = 0       # the same name, legal form, case, punctuation and spacing aside
STARTS_WITH = 1     # it begins with what was typed, at the end of a word
HAS_THE_WORDS = 2   # every word typed is one of its words
NOT_NAMED = 3       # none of these: "Apex" of CAPEX CONSTRUCTION LLC

_DOTTED = re.compile(r"\b((?:[a-z0-9]\.){2,})")


def name_words(name: str) -> list[str]:
    """A company name's words for comparing names: lower case, "&" read as
    "and", dotted initials joined ("A.I." is "ai", "L.L.C." is "llc"), split at
    any other punctuation, and legal forms left out unless nothing else is."""
    text = (name or "").lower().replace("&", " and ").replace("'", "").replace("’", "")
    text = _DOTTED.sub(lambda m: m.group(1).replace(".", "") + " ", text)
    found = re.findall(r"[a-z0-9]+", text)
    kept = [w for w in found if w not in CORPORATE_SUFFIXES]
    return kept or found


def _canon(word: str) -> str:
    return ABBREVIATIONS.get(word, word)


def _ends(words: list[str]) -> set[int]:
    """Where each word ends in the words run together."""
    ends, at = set(), 0
    for w in words:
        at += len(w)
        ends.add(at)
    return ends


def _run_of_words(typed: str, words: list[str]) -> bool:
    """Whether `typed` (run together) is a run of whole consecutive words of
    the name, also run together: "nanonuclear" of NANO NUCLEAR ENERGY, "nano
    nuclear" of NANONUCLEAR. Never part of a word: "spacesystems" is not a run
    of SPACEX SYSTEMS."""
    starts = {0} | _ends(words)
    joined = "".join(words)
    at = joined.find(typed)
    while at != -1:
        if at in starts and at + len(typed) in starts:
            return True
        at = joined.find(typed, at + 1)
    return False


def how_named(typed: str, name: str, *, word_starts: bool = False) -> int:
    """How `name` answers the company name `typed`: SAME_NAME, STARTS_WITH,
    HAS_THE_WORDS or NOT_NAMED.

    `word_starts` lets a typed word be the start of one of the name's words
    ("tech" of TECHNOLOGIES, "lock" of LOCKHEED), as it is in a search box
    while somebody is still typing. A screen is asked of a whole name, so
    there a word must be a whole word."""
    want = [_canon(w) for w in name_words(typed)]
    have = [_canon(w) for w in name_words(name)]
    if not want or not have:
        return NOT_NAMED
    joined_want, joined_have = "".join(want), "".join(have)
    if joined_want == joined_have:
        return SAME_NAME
    if joined_have.startswith(joined_want) and len(joined_want) in _ends(have):
        return STARTS_WITH
    if _run_of_words(joined_want, have):
        return HAS_THE_WORDS

    def found(word: str) -> bool:
        if word in have:
            return True
        return word_starts and len(word) >= 3 and any(h.startswith(word) for h in have)

    if all(found(w) for w in want):
        return HAS_THE_WORDS
    if word_starts and joined_have.startswith(joined_want) and len(joined_want) >= 3:
        return STARTS_WITH         # still typing the last word: "nanonuc"
    return NOT_NAMED


def loose_matches(query: str, names: list[tuple[str, str]],
                  limit: int = 5) -> list[tuple[str, str, int]]:
    """Contractors a name typed means when none has every word as typed:
    words run together or apart ("NanoNuclear", "Air Vev"), initials dotted
    or not ("Shield A.I."), an abbreviation ("Boeing Aerospace Ops"); failing
    those, the same name without a word such as "Holdings" or "Group" that
    most company names could carry ("Virtuix Holdings" for VIRTUIX INC).
    `names` is (key, name) in the order to offer them; returns (key, name,
    how), best first. Misspellings are `close_matches`'s."""
    from .connectors.screening_lists import GENERIC

    typed = name_words(query)
    if not typed or sum(len(w) for w in typed) < 3:
        return []
    tries = [query]
    plain = [w for w in typed if w not in GENERIC and _canon(w) not in GENERIC]
    if plain and plain != typed and sum(len(w) for w in plain) >= 3:
        tries.append(" ".join(plain))
    for attempt in tries:
        found = [(key, name, how_named(attempt, name or "", word_starts=True))
                 for key, name in names]
        found = [f for f in found if f[2] != NOT_NAMED]
        if found:
            found.sort(key=lambda f: f[2])          # stable: the given order within each
            return found[:limit]
    return []
