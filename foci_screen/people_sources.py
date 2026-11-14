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
                  their relatives and close associates: its bulk files, in its
                  FollowTheMoney format, free for non-commercial use (the
                  site's), no key. Built into the database once a day by the
                  scheduler (`OpenSanctionsData.refresh`), not during a screen.
                  A match needs the same name and the same country.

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
from datetime import datetime, timedelta, timezone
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
        self.unavailable = ""           # one screener asks for each contractor in turn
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
# Its bulk files, in its FollowTheMoney entity format — one JSON entity a
# line, {"id", "schema", "caption", "properties": {"name": [...], "topics":
# [...], "country": [...]}} — free to download for non-commercial use, no key
# (opensanctions.org/docs/bulk). Too large to read during a screen (the
# sanctions collection is ~360 MB, the politically exposed persons ~900 MB),
# so a scheduler call with nothing else to do streams them once a day, keeps
# the people that matter here, and stores that in the database for every
# instance to read (`refresh`). The format is plain JSON lines; the
# followthemoney package itself is not needed to read it, and would bring a
# dozen dependencies into the site.

OS_FILE = "https://data.opensanctions.org/datasets/latest/{collection}/entities.ftm.json"
OS_INDEX = "https://data.opensanctions.org/datasets/latest/{collection}/index.json"
OS_COLLECTIONS = ("sanctions", "peps")
OS_ENTITY = "https://www.opensanctions.org/entities/{id}/"
OS_KIND = "opensanctions_people"
OS_REBUILD_HOURS = 20          # once a day; OpenSanctions asks for no more than every 6 hours
OS_RETRY_HOURS = 2             # after a failed try
OS_BUILD_SECONDS = 230         # inside a scheduler call of at most 300
OS_STALE_DAYS = 3
OS_NAMES = 8                   # a person's names and aliases kept, at most
_OS_PEP = {"role.pep", "role.rca"}
# The topics that say why someone is in the database, in words.
TOPICS = {"sanction": "sanctioned", "sanction.linked": "linked to a sanctioned party",
          "role.pep": "a politically exposed person",
          "role.rca": "a relative or close associate of a politically exposed person",
          "debarment": "debarred", "crime": "named in crime records", "poi": "a person of "
          "interest", "export.control": "under export controls", "mil": "military-linked"}


def tier_codes() -> set[str]:
    """The FollowTheMoney country codes (ISO, lower case) of both tiers."""
    names = {people.country_name(v) for v in {**people.STATUTORY, **people.LOWER}.values()}
    return {code.lower() for code, name in ISO.items() if len(code) == 2 and name in names}


def build_opensanctions(collections: dict, deadline: float = 0.0) -> dict:
    """{"people": [[id, caption, names, countries, topics], ...]} from
    FollowTheMoney entity lines by collection: every person in the sanctions
    collection, and those politically exposed persons, or their relatives and
    close associates, with a country in either tier — a politician elsewhere
    of the same name as an American director is nobody's concern here.
    Raises TimeoutError past `deadline` (time.monotonic())."""
    codes = tier_codes()
    needles = [f'"{c}"'.encode() for c in codes]
    kept: dict[str, list] = {}
    n = 0
    for collection, lines in collections.items():
        for line in lines:
            n += 1
            if deadline and n % 20000 == 0 and time.monotonic() > deadline:
                raise TimeoutError(f"OpenSanctions' {collection} file was not read in time")
            # Cheap tests on the raw line first: most of a file is not people,
            # and most politically exposed persons are of other countries.
            if b'"Person"' not in line:
                continue
            if collection != "sanctions" and not any(x in line for x in needles):
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("schema") != "Person" or not e.get("id"):
                continue
            props = e.get("properties") or {}
            topics = set(props.get("topics") or [])
            countries = {str(c).lower() for key in ("country", "nationality", "citizenship")
                         for c in props.get(key) or []}
            if collection != "sanctions" and not (topics & _OS_PEP and countries & codes):
                continue
            names = list(dict.fromkeys(str(x) for x in (props.get("name") or [])
                                       + (props.get("alias") or [])))[:OS_NAMES]
            if not names:
                continue
            old = kept.get(e["id"])
            if old:                     # in both collections: one person, both reasons
                old[3] = sorted(set(old[3]) | countries)
                old[4] = sorted(set(old[4]) | topics)
                continue
            kept[e["id"]] = [e["id"], e.get("caption") or names[0], names,
                             sorted(countries), sorted(topics)]
    return {"people": list(kept.values())}


# Loaded once a process, and again only when a newer copy has been built.
_LOADED: dict = {"version": None, "by_names": None}


class OpenSanctionsData:
    name = "opensanctions"

    def __init__(self, http) -> None:
        self.http = http
        self.unavailable = ""
        self.tried = False
        self.built_at = ""

    # ------------------------------------------------------------- building
    def refresh(self, store, force: bool = False) -> str:
        """Rebuild the stored copy if a day has passed: "built", "unchanged",
        "not due" or "failed" (the reason noted with it, the old copy kept)."""
        info = store.reference_data_info(OS_KIND) or {}
        if not force and (info.get("built_at") or "") > _hours_ago(OS_REBUILD_HOURS):
            return "not due"
        if not force and not store.claim_reference_refresh(OS_KIND,
                                                           _hours_ago(OS_RETRY_HOURS)):
            return "not due"            # another instance is at it, or tried lately
        try:
            version = self._version()
            # The same export as last time: only the date it was checked moves.
            # Never when a version could not be read ("?"): two unknowns are
            # not the same export, and the copy would never be refreshed.
            if (not force and "?" not in version and version == info.get("version")
                    and info.get("built_at")):
                store.touch_reference_data(OS_KIND)
                return "unchanged"
            deadline = time.monotonic() + OS_BUILD_SECONDS
            built = build_opensanctions(
                {c: self.http.stream_lines(OS_FILE.format(collection=c), timeout=120)
                 for c in OS_COLLECTIONS}, deadline)
            store.save_reference_data(OS_KIND, version,
                                      json.dumps(built, separators=(",", ":")),
                                      note=f"{len(built['people']):,} people")
            log.info("OpenSanctions: %d people kept (%s)", len(built["people"]), version)
            return "built"
        except Exception as exc:        # an outage must not sink the scheduler's call
            log.warning("OpenSanctions refresh failed: %s", exc)
            store.note_reference_data(OS_KIND, f"{type(exc).__name__}: {exc}"[:240])
            return "failed"

    def _version(self) -> str:
        """Both collections' export versions, from their small index.json, so an
        export already read is not read again."""
        out = []
        for c in OS_COLLECTIONS:
            resp = self.http.get(OS_INDEX.format(collection=c), use_cache=False, timeout=30,
                                 max_retries=2)
            data = resp.get("json") if isinstance(resp.get("json"), dict) else {}
            out.append(f"{c}:{data.get('version') or data.get('last_export') or '?'}")
        return ";".join(out)

    # ------------------------------------------------------------- matching
    def index(self, store) -> dict | None:
        self.tried, self.unavailable = True, ""     # a screener asks for each contractor
        info =store.reference_data_info(OS_KIND) if store is not None else None
        if not info or not info.get("built_at"):
            self.unavailable = ("its data has not been loaded yet; the site loads it "
                                "once a day" + (f" (last try: {info['note']})"
                                                if info and info.get("note") else ""))
            return None
        if _LOADED["version"] != (info["version"], info["built_at"]):
            row = store.reference_data(OS_KIND)
            if not row:
                self.unavailable = "its stored data could not be read"
                return None
            by_names: dict = {}
            for rec in row["payload"].get("people") or []:
                for key in {frozenset(parts[:2]) for parts in map(people.name_parts, rec[2])
                            if parts}:
                    by_names.setdefault(key, []).append(rec)
            _LOADED.update(version=(info["version"], info["built_at"]), by_names=by_names)
        self.built_at = info["built_at"]
        return _LOADED["by_names"]

    def matches(self, persons: list[dict], store) -> dict[str, tuple[list[dict], list[dict]]]:
        """{person_id: (same name and country, same name only)}."""
        out: dict[str, tuple[list[dict], list[dict]]] = {}
        by_names = self.index(store) if persons else None
        if by_names is None:
            return out
        for p in persons:
            parts = people.name_parts(p.get("name") or "")
            if not parts:
                continue
            mine = people.person_country(p.get("place_code") or "")
            confirmed, unconfirmed, seen = [], [], set()
            for oid, caption, names, countries, topics in by_names.get(
                    frozenset(parts[:2]), []):
                if oid in seen or not any(people.same_name(p["name"], n) for n in names):
                    continue
                seen.add(oid)
                theirs = {people.country_name(c) for c in countries}
                said_topics = [t for t in topics if t in TOPICS]
                hit = {"id": oid, "caption": caption, "topics": said_topics,
                       "said": [TOPICS[t] for t in said_topics],
                       "countries": sorted(people.said(c) for c in theirs if c),
                       "url": OS_ENTITY.format(id=oid)}
                (confirmed if mine and mine in theirs else unconfirmed).append(hit)
            if confirmed or unconfirmed:
                out[p["person_id"]] = (confirmed, unconfirmed)
        return out

    def coverage(self) -> str:
        if not self.tried:
            return ""
        if self.unavailable:
            return f"OpenSanctions not checked: {self.unavailable}"
        if self.built_at and self.built_at < _hours_ago(OS_STALE_DAYS * 24):
            return f"OpenSanctions checked against its data of {self.built_at[:10]}"
        return ""


def _hours_ago(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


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

    def __init__(self, http, cache_dir: str = ".cache") -> None:
        self.fara = Fara(http, cache_dir)
        self.offshore = OffshoreLeaks(http)
        self.opensanctions = OpenSanctionsData(http)

    def apply(self, found: list[dict], store=None) -> list[dict]:
        """`found` (people.ties) with each source's matches added, for the
        people on the newest Form D. `store`: where OpenSanctions' data is."""
        current = [p for p in found if p["current"]]
        offshore = self.offshore.matches(current) if current else {}
        sanctions = self.opensanctions.matches(current, store) if current else {}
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
        """The sources asked that could not be read, by their key in a
        person's matches."""
        out = set()
        if self.fara.tried and self.fara._index is None:
            out.add("fara")
        if self.offshore.unavailable:
            out.add("offshore")
        if self.opensanctions.tried and self.opensanctions.unavailable:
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
