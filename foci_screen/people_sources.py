"""Further public records the people a contractor names are checked against.

The second part of people.py, asked for by the site's owner (November 2026).
Each source is matched the same way as the U.S. lists there: the same name
*and* a second thing that agrees — never a name alone, which is shown to
signed-in accounts as unconfirmed.

  FARA            The Justice Department's register under the Foreign Agents
                  Registration Act: people who act in the United States for a
                  foreign government, party or company, and say so. Its bulk
                  files, read once a day, no key: registrants, the individuals
                  working for them ("short forms"), and each registrant's
                  foreign principals with their countries. A match needs the
                  same name and the same state (FARA's addresses are American).
                  Registering is lawful, and the point of the law: it is a
                  disclosed tie to a foreign principal, not a secret one.

  Offshore Leaks  ICIJ's database of the officers of offshore companies and
                  trusts, from the Panama, Paradise and Pandora Papers and
                  others, through its reconciliation API, no key. A match needs
                  the same name and the same country, and outside the United
                  States only — "an American officer of the same name" is too
                  many people. Owning an offshore company is lawful, and
                  ICIJ's database says so.

  OpenSanctions   Sanctions lists worldwide, politically exposed persons and
                  their relatives and close associates, through its match API,
                  with a key (OPENSANCTIONS_API_KEY): free for non-commercial
                  use, which is the site's. A match needs OpenSanctions' own
                  "match" and the same country.

Each says when it could not be read, and the screen's coverage note carries
it, so an outage never reads as "nothing found".
"""
from __future__ import annotations

import csv
import io
import json
import logging
import time
import zipfile
from pathlib import Path

from . import people
from .connectors import screening_lists as sl

log = logging.getLogger("foci.people_sources")

DAY = 24 * 3600


# --------------------------------------------------------------------- FARA

FARA_BULK = "https://efile.fara.gov/bulk/zip/{name}.csv.zip"
FARA_FILES = ("FARA_All_Registrants", "FARA_All_ShortForms", "FARA_All_ForeignPrincipals")
FARA_PAGE = "https://efile.fara.gov/ords/fara/f?p=1235:10"
FARA_DOCS = "https://efile.fara.gov/ords/fara/f?p=1235:10:::NO::P10_REG_NUMBER:{reg}"
_COMPANY_WORDS = sl.LEGAL_FORMS | {"group", "partners", "associates", "consulting", "llp",
                                  "pllc", "advisors", "advisers", "strategies", "law", "firm",
                                  "public", "affairs", "communications", "inc.", "l.l.c."}


def _norm(header: str) -> str:
    return "".join(ch for ch in (header or "").lower() if ch.isalnum())


def _column(headers: list[str], *needles: str, avoid: tuple[str, ...] = ()) -> str:
    """The header holding every needle and none of `avoid`, however FARA
    spells it ("Short Form Last Name", "SF_LAST_NAME")."""
    for h in headers:
        n = _norm(h)
        if all(x in n for x in needles) and not any(a in n for a in avoid):
            return h
    raise ValueError(f"FARA's file has no column for {' '.join(needles)}: {headers[:12]}")


def _rows(zip_bytes: bytes) -> list[dict]:
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as z:
        name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
        text = z.read(name).decode("iso-8859-1")
    return list(csv.DictReader(io.StringIO(text)))


def build_fara(files: dict[str, bytes]) -> dict:
    """{"people": [...], "principals": {reg: [...]}} from the three bulk files."""
    principals: dict[str, list[dict]] = {}
    rows = _rows(files["FARA_All_ForeignPrincipals"])
    if rows:
        h = list(rows[0])
        reg = _column(h, "reg", "number")
        name = next((c for c in h if "fpname" in _norm(c)), None) or _column(
            h, "foreignprincipal", avoid=("date", "country", "address", "city", "state", "zip"))
        country = _column(h, "country")
        ended = next((c for c in h if "termination" in _norm(c)), None)
        for r in rows:
            principals.setdefault(str(r.get(reg) or "").strip(), []).append(
                {"name": (r.get(name) or "").strip(), "country": (r.get(country) or "").strip(),
                 "terminated": bool(ended and (r.get(ended) or "").strip())})
    found: list[dict] = []
    rows = _rows(files["FARA_All_ShortForms"])
    if rows:
        h = list(rows[0])
        reg, last, first = (_column(h, "reg", "number"), _column(h, "lastname"),
                            _column(h, "firstname"))
        registrant = next((c for c in h if "registrantname" in _norm(c)), None)
        state = next((c for c in h if _norm(c) == "state"), None)
        ended = next((c for c in h if "termination" in _norm(c)), None)
        for r in rows:
            whole = f"{(r.get(first) or '').strip()} {(r.get(last) or '').strip()}"
            found.append({"name": whole.strip(),
                          "reg": str(r.get(reg) or "").strip(),
                          "registrant": (r.get(registrant) or "").strip() if registrant else "",
                          "state": (r.get(state) or "").strip().upper() if state else "",
                          "kind": "works for a registered foreign agent",
                          "terminated": bool(ended and (r.get(ended) or "").strip())})
    rows = _rows(files["FARA_All_Registrants"])
    if rows:
        h = list(rows[0])
        reg = _column(h, "reg", "number")
        name = next(c for c in h if _norm(c) in ("name", "registrantname"))
        state = next((c for c in h if _norm(c) == "state"), None)
        ended = next((c for c in h if "termination" in _norm(c)), None)
        for r in rows:
            text = (r.get(name) or "").strip()
            words = set(sl.tokens(text)) | set(text.lower().replace(",", " ").split())
            # Individuals register as "Last, First"; a firm's name has a firm's words.
            if "," not in text or words & _COMPANY_WORDS:
                continue
            found.append({"name": text, "reg": str(r.get(reg) or "").strip(),
                          "registrant": text,
                          "state": (r.get(state) or "").strip().upper() if state else "",
                          "kind": "is a registered foreign agent",
                          "terminated": bool(ended and (r.get(ended) or "").strip())})
    # Only the principals of the people kept: the rest is most of the file.
    regs = {row["reg"] for row in found}
    return {"people": found, "principals": {r: v for r, v in principals.items() if r in regs}}


class Fara:
    name = "fara"

    def __init__(self, http, cache_dir: str = ".cache") -> None:
        self.http = http
        # Its own folder: the HTTP cache prunes the *.json at the top.
        self.path = Path(cache_dir) / "fara" / "index.json"
        self.failed = self.path.with_suffix(".failed")
        self._index: dict | None = None
        self._by_names: dict | None = None
        self.unavailable = ""
        self.tried = False

    def index(self) -> dict | None:
        if self._index is not None:
            return self._index
        self.tried = True
        fresh = self.path.is_file() and time.time() - self.path.stat().st_mtime < DAY
        tried = self.failed.is_file() and time.time() - self.failed.stat().st_mtime < 3600
        if not fresh and not tried:
            try:
                files = {}
                for name in FARA_FILES:
                    status, body = self.http.get_bytes(FARA_BULK.format(name=name),
                                                       timeout=120, max_bytes=40_000_000)
                    if status != 200 or body[:2] != b"PK":
                        raise RuntimeError(f"efile.fara.gov answered {status} for {name}")
                    files[name] = body
                built = build_fara(files)
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.write_text(json.dumps(built), encoding="utf-8")
                self.failed.unlink(missing_ok=True)
            except Exception as exc:          # an outage must not sink the screen
                log.warning("FARA refresh failed: %s", exc)
                self.unavailable = f"{type(exc).__name__}: {exc}"[:240]
                try:
                    self.failed.parent.mkdir(parents=True, exist_ok=True)
                    self.failed.write_text(self.unavailable, encoding="utf-8")
                except OSError:
                    pass
        elif not fresh:
            self.unavailable = "the last download from efile.fara.gov failed within the hour"
        if not self.path.is_file():
            return None
        self._index = json.loads(self.path.read_text(encoding="utf-8"))
        self._by_names = {}
        for row in self._index.get("people", []):
            parts = people.name_parts(row["name"])
            if parts:
                self._by_names.setdefault(frozenset(parts[:2]), []).append(row)
        return self._index

    def matches(self, person: dict) -> tuple[list[dict], list[dict]]:
        """(same name and state, same name only) for one person."""
        index = self.index()
        parts = people.name_parts(person.get("name") or "")
        if index is None or not parts:
            return [], []
        code = person.get("place_code") or ""
        confirmed, unconfirmed, seen = [], [], set()
        for row in (self._by_names or {}).get(frozenset(parts[:2]), []):
            if not people.same_name(person["name"], row["name"]):
                continue
            key = (row["reg"], row["kind"])
            if key in seen:
                continue
            seen.add(key)
            principals = index.get("principals", {}).get(row["reg"], [])
            hit = {"registrant": row["registrant"], "reg": row["reg"], "kind": row["kind"],
                   "terminated": row["terminated"], "state": row["state"],
                   "url": FARA_DOCS.format(reg=row["reg"]),
                   "principals": [{**p, "tier": _tier_of_country(p["country"])}
                                  for p in principals]}
            same_state = bool(row["state"]) and code.upper() == row["state"]
            (confirmed if same_state else unconfirmed).append(hit)
        return confirmed, unconfirmed

    def coverage(self) -> str:
        if not self.tried:
            return ""
        if self._index is None:
            return f"FARA not checked: {self.unavailable or 'not read'}"
        return (f"FARA checked against an older copy ({self.unavailable})"
                if self.unavailable else "")


def _tier_of_country(name: str) -> str:
    """A country as FARA or a list writes it ("CHINA", "Russia"), by tier."""
    said = people.country_name(name)
    for code, country in {**people.STATUTORY, **people.LOWER}.items():
        if people.country_name(country) == said:
            return people.tier(code)[0]
    return ""


# ----------------------------------------------------------- Offshore Leaks

ICIJ_RECONCILE = "https://offshoreleaks.icij.org/api/v1/reconcile"
ICIJ_NODE = "https://offshoreleaks.icij.org/nodes/{id}"
ICIJ_BATCH = 25

# ISO codes ICIJ gives country_codes in, for the places the screen names.
ISO = {"CHN": "china", "CN": "china", "HKG": "hong kong", "HK": "hong kong",
       "MAC": "macau", "MO": "macau", "RUS": "russia", "RU": "russia", "IRN": "iran",
       "IR": "iran", "PRK": "north korea", "KP": "north korea", "CUB": "cuba", "CU": "cuba",
       "VEN": "venezuela", "VE": "venezuela", "BLR": "belarus", "BY": "belarus",
       "SYR": "syria", "SY": "syria", "ARE": "uae", "AE": "uae",
       "VGB": "british virgin islands", "VG": "british virgin islands",
       "CYM": "cayman islands", "KY": "cayman islands", "SYC": "seychelles", "SC": "seychelles",
       "USA": "united states", "US": "united states", "GBR": "united kingdom",
       "GB": "united kingdom", "CAN": "canada", "CA": "canada", "SGP": "singapore",
       "SG": "singapore", "TWN": "taiwan", "TW": "taiwan", "ISR": "israel", "IL": "israel",
       "IND": "india", "IN": "india", "DEU": "germany", "DE": "germany", "FRA": "france",
       "FR": "france", "CYP": "cyprus", "CY": "cyprus", "PAN": "panama", "PA": "panama",
       "TUR": "turkey", "TR": "turkey", "KAZ": "kazakhstan", "KZ": "kazakhstan",
       "JPN": "japan", "JP": "japan", "KOR": "south korea", "KR": "south korea",
       "CHE": "switzerland", "CH": "switzerland", "NLD": "netherlands", "NL": "netherlands",
       "AUS": "australia", "AU": "australia", "MYS": "malaysia", "MY": "malaysia",
       "BMU": "bermuda", "BM": "bermuda", "BHS": "bahamas", "BS": "bahamas"}


class OffshoreLeaks:
    name = "offshore_leaks"

    def __init__(self, http) -> None:
        self.http = http
        self.unavailable = ""
        self.read = False

    def matches(self, persons: list[dict]) -> dict[str, tuple[list[dict], list[dict]]]:
        """{person_id: (same name and country, same name only)} for the people
        given, two requests a batch."""
        out: dict[str, tuple[list[dict], list[dict]]] = {}
        for start in range(0, len(persons), ICIJ_BATCH):
            batch = persons[start:start + ICIJ_BATCH]
            queries = {f"q{i}": {"query": p["name"], "type": "Officer", "limit": 5}
                       for i, p in enumerate(batch)}
            resp = self.http.request("POST", ICIJ_RECONCILE, json_body={"queries": queries},
                                     timeout=30, max_retries=2, cache_ttl=DAY)
            data = resp.get("json")
            if resp.get("status") != 200 or not isinstance(data, dict):
                self.unavailable = f"offshoreleaks.icij.org answered {resp.get('status')}"
                return out
            self.read = True
            named: dict[str, list[dict]] = {}
            for i, p in enumerate(batch):
                for r in (data.get(f"q{i}") or {}).get("result") or []:
                    if people.same_name(p["name"], r.get("name") or ""):
                        named.setdefault(p["person_id"], []).append(r)
            ids = [r["id"] for rs in named.values() for r in rs if r.get("id")]
            countries = self._countries(ids) if ids else {}
            for p in batch:
                mine = people.person_country(p.get("place_code") or "")
                confirmed, unconfirmed = [], []
                for r in named.get(p["person_id"], []):
                    theirs = sorted(countries.get(str(r["id"]), set()))
                    hit = {"id": r["id"], "name": r.get("name") or "",
                           "countries": [people.said(c) for c in theirs],
                           "url": ICIJ_NODE.format(id=r["id"])}
                    # An American of the same name is too many people to say who.
                    agrees = mine and mine != "united states" and mine in theirs
                    (confirmed if agrees else unconfirmed).append(hit)
                if confirmed or unconfirmed:
                    out[p["person_id"]] = (confirmed, unconfirmed)
        return out

    def _countries(self, ids: list) -> dict[str, set[str]]:
        extend = json.dumps({"ids": ids, "properties": [{"id": "country_codes"}]})
        resp = self.http.request("GET", ICIJ_RECONCILE, params={"extend": extend},
                                 timeout=30, max_retries=2, cache_ttl=DAY)
        rows = ((resp.get("json") or {}).get("rows") or {})
        out: dict[str, set[str]] = {}
        for node, row in rows.items():
            # One value or several, and a value may itself be "CHN;HKG".
            codes = [part.strip().upper() for c in (row.get("country_codes") or [])
                     for part in str(c.get("str") if isinstance(c, dict) else c).split(";")]
            out[str(node)] = {ISO.get(code, people.country_name(code))
                              for code in codes if code}
        return out

    def coverage(self) -> str:
        return f"Offshore Leaks not checked: {self.unavailable}" if self.unavailable else ""


# ------------------------------------------------------------- OpenSanctions

OPENSANCTIONS_MATCH = "https://api.opensanctions.org/match/default"
OPENSANCTIONS_ENTITY = "https://www.opensanctions.org/entities/{id}/"
OPENSANCTIONS_BATCH = 20
# The topics that say why someone is in the database, in words.
TOPICS = {"sanction": "sanctioned", "sanction.linked": "linked to a sanctioned party",
          "role.pep": "a politically exposed person",
          "role.rca": "a relative or close associate of a politically exposed person",
          "debarment": "debarred", "crime": "named in crime records", "poi": "a person of "
          "interest", "export.control": "under export controls", "mil": "military-linked"}


class OpenSanctions:
    name = "opensanctions"

    def __init__(self, http, api_key: str = "") -> None:
        self.http = http
        self.api_key = api_key
        self.unavailable = "" if api_key else "no OPENSANCTIONS_API_KEY set"
        self.read = False

    def matches(self, persons: list[dict]) -> dict[str, tuple[list[dict], list[dict]]]:
        out: dict[str, tuple[list[dict], list[dict]]] = {}
        if not self.api_key:
            return out
        for start in range(0, len(persons), OPENSANCTIONS_BATCH):
            batch = persons[start:start + OPENSANCTIONS_BATCH]
            queries = {}
            for p in batch:
                props = {"name": [p["name"]]}
                mine = people.person_country(p.get("place_code") or "")
                if mine:
                    props["country"] = [mine]
                queries[p["person_id"]] = {"schema": "Person", "properties": props}
            resp = self.http.request("POST", OPENSANCTIONS_MATCH,
                                     json_body={"queries": queries},
                                     headers={"Authorization": f"ApiKey {self.api_key}"},
                                     timeout=30, max_retries=2, cache_ttl=DAY)
            data = resp.get("json")
            if resp.get("status") != 200 or not isinstance(data, dict):
                self.unavailable = f"api.opensanctions.org answered {resp.get('status')}"
                return out
            self.read = True
            for p in batch:
                mine = people.person_country(p.get("place_code") or "")
                confirmed, unconfirmed = [], []
                results = ((data.get("responses") or {}).get(p["person_id"]) or {}).get(
                    "results") or []
                for r in results:
                    if not r.get("match"):
                        continue
                    props = r.get("properties") or {}
                    theirs = {people.country_name(c) for key in ("country", "nationality",
                                                                 "citizenship")
                              for c in props.get(key) or []}
                    topics = [t for t in props.get("topics") or [] if t in TOPICS]
                    hit = {"id": r.get("id"), "caption": r.get("caption") or "",
                           "score": r.get("score"), "topics": topics,
                           "said": [TOPICS[t] for t in topics],
                           "countries": sorted(people.said(c) for c in theirs if c),
                           "url": OPENSANCTIONS_ENTITY.format(id=r.get("id"))}
                    (confirmed if mine and mine in theirs else unconfirmed).append(hit)
                if confirmed or unconfirmed:
                    out[p["person_id"]] = (confirmed, unconfirmed)
        return out

    def coverage(self) -> str:
        return f"OpenSanctions not checked: {self.unavailable}" if self.unavailable else ""


def opensanctions_tier(hit: dict, person: dict) -> str:
    """"sanction" for a sanctioned match; "concern" for a politically exposed
    person, or their relative or associate, in a country of concern; else ""."""
    topics = set(hit.get("topics") or [])
    if topics & {"sanction", "sanction.linked"}:
        return "sanction"
    if topics & {"role.pep", "role.rca"} and person.get("tier"):
        return "concern"
    return ""


class Sources:
    """The three, for one screen."""

    def __init__(self, http, cache_dir: str = ".cache", opensanctions_key: str = "") -> None:
        self.fara = Fara(http, cache_dir)
        self.offshore = OffshoreLeaks(http)
        self.opensanctions = OpenSanctions(http, opensanctions_key)

    def apply(self, found: list[dict]) -> list[dict]:
        """`found` (people.ties) with each source's matches added, for the
        people on the newest Form D."""
        current = [p for p in found if p["current"]]
        offshore = self.offshore.matches(current) if current else {}
        sanctions = self.opensanctions.matches(current) if current else {}
        for p in found:
            fara_yes, fara_maybe = self.fara.matches(p) if p["current"] else ([], [])
            off_yes, off_maybe = offshore.get(p["person_id"], ([], []))
            os_yes, os_maybe = sanctions.get(p["person_id"], ([], []))
            p["fara"], p["offshore"], p["opensanctions"] = fara_yes, off_yes, os_yes
            p["same_name_only"] = (p.get("same_name_only") or []) + [
                {**h, "source": "FARA"} for h in fara_maybe] + [
                {**h, "source": "Offshore Leaks"} for h in off_maybe] + [
                {**h, "source": "OpenSanctions"} for h in os_maybe]
        return found

    def coverage(self) -> list[str]:
        return [c for c in (self.fara.coverage(), self.offshore.coverage(),
                            self.opensanctions.coverage()) if c]

    def unread(self) -> set[str]:
        """The sources asked that did not answer — not one left out on purpose
        (no OpenSanctions key) — by their key in a person's matches."""
        out = set()
        if self.fara.tried and self.fara._index is None:
            out.add("fara")
        if self.offshore.unavailable:
            out.add("offshore")
        if self.opensanctions.api_key and self.opensanctions.unavailable:
            out.add("opensanctions")
        return out

    def failed(self) -> bool:
        """Whether one did not answer: a clean screen then does not retire the
        last one's flags (pipeline._read_in_full)."""
        return bool(self.unread())


# Which source a same-name-only entry came from, by the key of its own matches;
# the U.S. lists' entries carry no "source".
SOURCE_LABEL = {"listed": "", "fara": "FARA", "offshore": "Offshore Leaks",
                "opensanctions": "OpenSanctions"}


def carry_over(new: dict[str, dict], previous: dict[str, dict],
               unread: set[str]) -> dict[str, dict]:
    """A screen's matches to save ({person_id: {name, listed, fara, ...,
    same_name_only}}), with what the last screen found kept for each source
    in `unread`: an outage is not a finding that the match went away."""
    if not unread:
        return new
    out = {}
    for pid in dict.fromkeys([*new, *previous]):
        now, then = new.get(pid) or {}, previous.get(pid) or {}
        row = {"name": now.get("name") or then.get("name") or ""}
        for key in SOURCE_LABEL:
            row[key] = (then if key in unread else now).get(key) or []
        row["same_name_only"] = [
            h for h in now.get("same_name_only") or []
            if _key_of(h) not in unread] + [
            h for h in then.get("same_name_only") or [] if _key_of(h) in unread]
        if any(row[key] for key in (*SOURCE_LABEL, "same_name_only")):
            out[pid] = row
    return out


def _key_of(hit: dict) -> str:
    said = hit.get("source") or ""
    return next((key for key, label in SOURCE_LABEL.items() if label == said), "listed")
