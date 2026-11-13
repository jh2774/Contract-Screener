"""The people who run a contractor, and the ties public records show them to have.

A FOCI review asks whether foreign persons hold key positions in a company
(32 CFR 117.11). The screen cannot see citizenship, and does not try to; it
can see what a company files about its own people, and check that against
other public records. This is the first part of that: the people a company
names on its Form D (Item 3: directors, executive officers and promoters,
each with an address), screened for two things.

  * An address in a country of concern. Two tiers, set by the site's owner
    (November 2026):
      statutory  the foreign adversaries of 15 CFR 791.4 — China (with Hong
                 Kong and Macau), Cuba, Iran, North Korea, Russia, and
                 Venezuela's Maduro regime — which include the covered
                 nations of 10 U.S.C. 4872. MEDIUM.
      lower      Belarus and Syria, sanctioned alongside them; the United Arab
                 Emirates, the busiest route for diverting U.S. exports; and
                 the British Virgin Islands, the Cayman Islands and the
                 Seychelles, where shell companies are formed. LOW.
  * An individual on a U.S. sanctions or export list with the same name *and*
    the same country: the list's address, nationality or citizenship for that
    person is the country of the address on the Form D (and, for an address in
    the United States, the same state). HIGH, and still a question: the
    list's date of birth is not on a Form D. A name alone is never a flag — a
    common name matches many people — and is shown to signed-in accounts as
    unconfirmed, for them to judge.

What it does not do, on purpose: infer anything from a name, a birthplace,
nationality or ethnicity. "Country of concern" attaches to an address or a
list entry, never to a person's heritage.

Who sees what: the flag is about the company and names no one ("a director
named on its Form D of 3 Sep 2026 gives an address in Shenzhen, China").
Who it is, the record and any unconfirmed match are for signed-in accounts
(api/app.py, /v1/entities/{key}/people). For now these flags stay on the site:
they raise no notice and are in no email (policy.SITE_ONLY_CATEGORIES).
"""
from __future__ import annotations

import hashlib
import re

from .connectors import edgar_codes
from .connectors import screening_lists as sl
from .models import Document

SOURCE = "people"

# EDGAR place code -> how the country is written in a sentence.
STATUTORY = {"F4": "China", "K3": "Hong Kong (China)", "N5": "Macau (China)", "G3": "Cuba",
             "K9": "Iran", "M4": "North Korea", "1Z": "Russia", "X5": "Venezuela"}
LOWER = {"1F": "Belarus", "V9": "Syria", "C0": "the United Arab Emirates",
         "D8": "the British Virgin Islands", "E9": "the Cayman Islands", "T2": "Seychelles"}
TIER_SAID = {
    "statutory": "a foreign adversary of the United States under 15 CFR 791.4",
    "lower": "on the screen's watch list of places sanctioned alongside the foreign "
             "adversaries, used to divert U.S. exports, or used to form shell companies",
}


def tier(code: str) -> tuple[str, str]:
    """("statutory" | "lower" | "", the country as said) for an EDGAR code."""
    code = (code or "").upper()
    if code in STATUTORY:
        return "statutory", STATUTORY[code]
    if code in LOWER:
        return "lower", LOWER[code]
    return "", ""


def place_code(person: dict) -> str:
    """The EDGAR code of a person's address: as filed, or — for a filing read
    before the code was kept — from the place written out ("Shenzhen, CHINA",
    "Pyongyang, KOREA, DEMOCRATIC PEOPLE'S REPUBLIC OF")."""
    code = (person.get("place_code") or "").strip().upper()
    if code:
        return code
    place = (person.get("place") or "").upper()
    best = ""
    for c, name in edgar_codes.CODES.items():
        if c == "XX":
            continue
        if (place == name or place.endswith(", " + name)) and len(name) > len(
                edgar_codes.CODES.get(best, "")):
            best = c
    return best


# ------------------------------------------------------------------- the people

def person_id(name: str) -> str:
    """A person's id in documents and flags, which are public: never the name."""
    parts = name.casefold().split()
    key = f"{parts[0]} {parts[-1]}" if len(parts) > 1 else name.casefold()
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def _role(person: dict) -> str:
    return (person.get("title") or " and ".join(r.lower() for r in person.get("roles") or [])
            or "related person")


def _a(phrase: str) -> str:
    return ("an " if phrase[:1].lower() in "aeiou" else "a ") + phrase


def key_people(snapshot: dict) -> list[dict]:
    """Everyone the company's Form D filings name, newest filing first, each
    once: their roles and address as last filed, and whether the newest
    filing names them (`current`)."""
    filings = [f for f in (snapshot or {}).get("filings") or [] if f.get("read_ok", True)]
    out: dict[str, dict] = {}
    for i, f in enumerate(filings):
        for p in f.get("related_persons") or []:
            name = (p.get("name") or "").strip()
            if not name:
                continue
            pid = person_id(name)
            if pid not in out:
                code = place_code(p)
                level, country = tier(code)
                out[pid] = {"person_id": pid, "name": name, "roles": p.get("roles") or [],
                            "title": p.get("title") or "", "role": _role(p),
                            "place": p.get("place") or "", "place_code": code,
                            "tier": level, "country": country, "current": i == 0,
                            "filed": f.get("filed") or "",
                            "accession": f.get("accession") or "",
                            "first_filed": f.get("filed") or ""}
            else:
                out[pid]["first_filed"] = f.get("filed") or out[pid]["first_filed"]
    return list(out.values())


# ------------------------------------------------------- names on the lists

_NOT_NAMES = {"mr", "mrs", "ms", "dr", "prof", "sir", "jr", "sr", "ii", "iii", "iv", "phd",
              "md", "esq"}


def name_parts(name: str) -> tuple[str, str, tuple[str, ...]] | None:
    """(first, last, middles) of a person's name, as the lists and Form D
    write them: "ZHANG, Wei Jun" and "Wei Jun Zhang" alike. None for a name
    of one word, which is not enough to match on."""
    text = (name or "").casefold()
    if "," in text:
        last, given = text.split(",", 1)
        words = re.findall(r"[^\W\d_]+", given) + re.findall(r"[^\W\d_]+", last)
    else:
        words = re.findall(r"[^\W\d_]+", text)
    words = [w for w in words if w not in _NOT_NAMES]
    if len(words) < 2:
        return None
    return words[0], words[-1], tuple(words[1:-1])


def _compatible(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    if not a or not b:
        return True                  # a middle name given on one side only
    if len(a) != len(b):
        return False
    return all(x == y or (len(x) == 1 and y.startswith(x)) or (len(y) == 1 and x.startswith(y))
               for x, y in zip(a, b, strict=True))


def same_name(a: str, b: str) -> bool:
    """The same given and family name, in either order — lists write some
    names family name first — and no middle name that differs. Not alike:
    the same."""
    pa, pb = name_parts(a), name_parts(b)
    if not pa or not pb:
        return False
    return {pa[0], pa[1]} == {pb[0], pb[1]} and pa[0] != pa[1] and _compatible(pa[2], pb[2])


_COUNTRY_ALIASES = {
    "russian federation": "russia", "united arab emirates": "uae", "u.a.e.": "uae",
    "people's republic of china": "china", "prc": "china",
    "iran, islamic republic of": "iran",
    "korea, democratic people's republic of": "north korea", "dprk": "north korea",
    "korea, republic of": "south korea", "syrian arab republic": "syria",
    "virgin islands, british": "british virgin islands", "united states of america":
    "united states", "usa": "united states", "us": "united states",
    "venezuela, bolivarian republic of": "venezuela", "hong kong (china)": "hong kong",
    "macau (china)": "macau", "macao": "macau",
}
_ISO = {**{k: v for k, v in sl.COUNTRY_NAMES.items()}, "US": "United States", "MO": "Macau",
        "VG": "British Virgin Islands", "KY": "Cayman Islands", "SC": "Seychelles"}


def country_name(value: str) -> str:
    """A country however a list or EDGAR writes it, as one plain name."""
    text = (value or "").strip()
    if len(text) == 2 and text.isalpha() and text.upper() in _ISO:
        text = _ISO[text.upper()]
    text = text.casefold()
    text = text[4:] if text.startswith("the ") else text
    return _COUNTRY_ALIASES.get(text, text)


def said(country: str) -> str:
    """A country_name as a sentence writes it: "Belarus", "the UAE"."""
    if country == "uae":
        return "the UAE"
    return " ".join(w if w in ("and", "of") else w.capitalize() for w in country.split())


def _entry_countries(e: sl.PersonEntry) -> set[str]:
    found = {country_name(c) for c in sl.countries(e.addresses)}
    for field_ in (e.nationalities, e.citizenships):
        found |= {country_name(c) for c in re.split(r"[;,]", field_ or "") if c.strip()}
    return {c for c in found if c}


def person_country(code: str) -> str:
    """A person's country, from the EDGAR code of their address."""
    if edgar_codes.is_domestic(code):
        return "united states"
    return country_name(edgar_codes.place_name(code)) if code else ""


def _same_place(person: dict, e: sl.PersonEntry) -> bool:
    """The second identifier: the list gives the person's country — and, in
    the United States, a listed address in the same state."""
    code = person.get("place_code") or ""
    country = person_country(code)
    if not country or country not in _entry_countries(e):
        return False
    if country != "united states":
        return True
    state = edgar_codes.CODES.get(code, "")
    return bool(state and re.search(rf"\b{re.escape(state)}\b", e.addresses, re.I)) \
        or bool(re.search(rf",\s*{re.escape(code)}\b", e.addresses))


class PeopleIndex:
    """The lists' individuals by their given and family names."""

    def __init__(self, entries: list[sl.PersonEntry]) -> None:
        self.by_names: dict[frozenset, list[tuple[sl.PersonEntry, str]]] = {}
        for e in entries:
            for name in dict.fromkeys([e.name, *e.other_names]):
                parts = name_parts(name)
                if parts:
                    self.by_names.setdefault(frozenset(parts[:2]), []).append((e, name))

    def matches(self, person: dict) -> tuple[list[dict], list[dict]]:
        """(confirmed by place, the same name only) for one person."""
        parts = name_parts(person.get("name") or "")
        if not parts:
            return [], []
        confirmed, unconfirmed, seen = [], [], set()
        for e, listed in self.by_names.get(frozenset(parts[:2]), []):
            if e.entry_id in seen or not same_name(person["name"], listed):
                continue
            seen.add(e.entry_id)
            hit = {"entry_id": e.entry_id, "entry": e.name, "matched_name": listed,
                   "list": e.list_name, "programs": e.programs,
                   "countries": sorted(said(c) for c in _entry_countries(e)),
                   "dates_of_birth": e.dates_of_birth, "url": e.info_url or e.list_url}
            (confirmed if _same_place(person, e) else unconfirmed).append(hit)
        return confirmed, unconfirmed


def index_for(lists) -> PeopleIndex | None:
    """The lists' individuals, indexed once per lists object; None when the
    consolidated list could not be read."""
    if lists is None:
        return None
    cached = getattr(lists, "_people_index", None)
    if cached is None:
        entries = lists.people() if hasattr(lists, "people") else []
        if not entries:
            return None
        cached = PeopleIndex(entries)
        lists._people_index = cached
    return cached


# --------------------------------------------------------------- what is found

def ties(snapshot: dict, lists=None) -> list[dict]:
    """Every person, with what was found: `tier`/`country` for the address,
    `listed` (same name and country) and `same_name_only`."""
    index = index_for(lists)
    out = []
    for person in key_people(snapshot):
        listed, unconfirmed = index.matches(person) if index else ([], [])
        out.append({**person, "listed": listed, "same_name_only": unconfirmed})
    return out


def city_of(person: dict) -> str:
    """The town of a person's address, without the country EDGAR writes after it."""
    place = (person.get("place") or "").strip()
    country = edgar_codes.CODES.get(person.get("place_code") or "", "")
    if country and place.upper().endswith(country):
        place = place[:len(place) - len(country)]
    return place.strip(" ,").title()


def without_names(snapshot: dict, changes: list[dict]) -> tuple[dict, list[dict]]:
    """A company's Form D record as a visitor who is not signed in sees it:
    how many people each filing names, not who. Shown beside a flag about
    one of them, a name would say who the flag is about."""
    filings = []
    for f in (snapshot or {}).get("filings") or []:
        named = f.get("related_persons") or []
        filings.append({**f, "related_persons": [], "people_named": len(named)})
    told = []
    for c in changes or []:
        c = dict(c)
        if c.get("kind") == "new_person":
            filed = f" filed {c['filed']}" if c.get("filed") else ""
            c["headline"] = (f"{c.get('company') or 'The company'} names someone new on its "
                             f"Form D{filed}.")
            c["detail"] = "Who, and in what role, is shown to signed-in accounts."
        elif " Named on the filing: " in (c.get("detail") or ""):
            c["detail"] = c["detail"].split(" Named on the filing: ")[0]
        told.append(c)
    return {**(snapshot or {}), "filings": filings, "names_hidden": True}, told


_NAMED_ON_FILING = " Named on the filing: "
_FIRST_TIME = " on its Form D for the first time"


def names_dropped(change: dict) -> dict:
    """A Form D change as an alert email tells it: without the names of the
    people it is about (the site's owner asked for this, November 2026). Their
    role and where they can be reached stay, as the site's own flags say them;
    who they are is on the filing, and on the site for signed-in accounts."""
    c = dict(change)
    company = c.get("company") or "The company"
    head, detail = c.get("headline") or "", c.get("detail") or ""
    if c.get("kind") == "new_person":
        prefix = f"{c.get('company') or ''} names "
        if head.startswith(prefix) and _FIRST_TIME in head:
            who = head[len(prefix):head.index(_FIRST_TIME)]
            if re.fullmatch(r"\d[\d,]* people", who):
                detail = roles_only(detail)       # several: the detail lists them
            else:
                head = prefix + "someone new" + head[head.index(_FIRST_TIME):]
        else:
            # Not in a shape known here: say nothing of who rather than risk it.
            head, detail = (f"{company} names someone new on its Form D.",
                            "Who, and in what role, is on the filing.")
    if _NAMED_ON_FILING in detail:
        before, listed = detail.split(_NAMED_ON_FILING, 1)
        detail = before + " Named on the filing, by role: " + roles_only(listed)
    c["headline"], c["detail"] = head, detail
    return c


def roles_only(listed: str) -> str:
    """"Jane Roe (chief executive officer); Wei Zhang (director, address in
    Shenzhen, CHINA)." as "chief executive officer; director, address in
    Shenzhen, CHINA." — formd._person's "Name (role, place)", without the name."""
    parts = []
    for entry in listed.strip().rstrip(".").split("; "):
        m = re.fullmatch(r".*? \((.+)\)", entry.strip())
        parts.append(m.group(1) if m else "someone")
    return "; ".join(parts) + "."


def _form_d_url(cik: str, accession: str) -> str:
    from .connectors.formd import READABLE_URL
    if not accession:
        return ""
    return READABLE_URL.format(cik=int(cik), acc=accession.replace("-", ""))


def documents(snapshot: dict, cik: str, lists=None,
              found: list[dict] | None = None) -> list[Document]:
    """What the screen reads about the company's people: one document for
    each tie of each person on the newest Form D. They name no one. `found`:
    `ties` already worked out."""
    out: list[Document] = []
    for p in (found if found is not None else ties(snapshot, lists)):
        if not p["current"]:
            continue
        role = _a(p["role"])
        filed = p["filed"]
        url = _form_d_url(cik, p["accession"])
        where = city_of(p)
        if p["tier"]:
            place = f"{where}, {p['country']}" if where else p["country"]
            out.append(Document(
                source=SOURCE, key=f"people:{cik}:{p['person_id']}:place:{p['place_code']}",
                title=f"Form D filed {filed}: {role} with an address in {p['country']}",
                url=url, published=filed, doc_type="person_place",
                text=(f"The company's Form D filed {filed} (Item 3, related persons) names "
                      f"{role} whose address is in {place}."),
                meta={"tie": "place", "tier": p["tier"], "country": p["country"],
                      "role": p["role"], "filed": filed, "person": p["person_id"]}))
        for hit in p["listed"]:
            out.append(Document(
                source=SOURCE, key=f"people:{cik}:{p['person_id']}:list:{hit['entry_id']}",
                title=f"Form D filed {filed}: {role} with the same name as an individual "
                      f"on the {hit['list']}",
                url=url, published=filed, doc_type="person_listed",
                text=(f"The company's Form D filed {filed} (Item 3, related persons) names "
                      f"{role} with the same name as an individual on the {hit['list']}"
                      + (f" ({hit['programs']})" if hit["programs"] else "")
                      + ", and the list gives that individual the same country as the "
                        "address on the Form D."),
                meta={"tie": "listed", "list": hit["list"], "role": p["role"],
                      "filed": filed, "person": p["person_id"],
                      "has_birth_date": bool(hit["dates_of_birth"])}))
        lead = f"The company's Form D filed {filed} (Item 3, related persons) names {role}"
        for hit in p.get("fara") or []:
            active = [x for x in hit["principals"] if not x["terminated"]] or hit["principals"]
            countries = sorted({x["country"].title() for x in active if x["country"]})
            level = ("statutory" if any(x["tier"] == "statutory" for x in active) else
                     "lower" if any(x["tier"] == "lower" for x in active) else "")
            out.append(Document(
                source=SOURCE, key=f"people:{cik}:{p['person_id']}:fara:{hit['reg']}",
                title=f"Form D filed {filed}: {role} with the same name and state as a person "
                      f"registered under FARA",
                url=url, published=filed, doc_type="person_fara",
                text=(f"{lead} with the same name, and the same state, as a person who "
                      f"{hit['kind']} under the Foreign Agents Registration Act"
                      + (f", for principals in {', '.join(countries)}" if countries else "")
                      + (" (the registration has ended)" if hit["terminated"] else "") + "."),
                meta={"tie": "fara", "tier": "" if hit["terminated"] else level,
                      "role": p["role"], "filed": filed, "person": p["person_id"],
                      "countries": countries}))
        for hit in p.get("offshore") or []:
            out.append(Document(
                source=SOURCE, key=f"people:{cik}:{p['person_id']}:offshore:{hit['id']}",
                title=f"Form D filed {filed}: {role} with the same name and country as an "
                      f"officer in ICIJ's Offshore Leaks Database",
                url=url, published=filed, doc_type="person_offshore",
                text=(f"{lead} with the same name, and the same country "
                      f"({', '.join(hit['countries']) or p['country']}), as an officer of "
                      f"offshore companies or trusts in ICIJ's Offshore Leaks Database."),
                meta={"tie": "offshore", "role": p["role"], "filed": filed,
                      "person": p["person_id"]}))
        for hit in p.get("opensanctions") or []:
            from .people_sources import opensanctions_tier
            said = "; ".join(hit["said"]) or "in its database"
            out.append(Document(
                source=SOURCE, key=f"people:{cik}:{p['person_id']}:os:{hit['id']}",
                title=f"Form D filed {filed}: {role} with the same name and country as a "
                      f"person OpenSanctions lists",
                url=url, published=filed, doc_type="person_opensanctions",
                text=(f"{lead} with the same name, and the same country, as a person "
                      f"OpenSanctions lists as {said}."),
                meta={"tie": "opensanctions", "tier": opensanctions_tier(hit, p),
                      "role": p["role"], "filed": filed, "person": p["person_id"]}))
    return out
