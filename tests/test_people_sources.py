"""The further records a contractor's people are checked against
(people_sources.py): FARA's register, ICIJ's Offshore Leaks and OpenSanctions.
Each counts only with the same name and a second detail that agrees; each
says when it could not be read; the flags name no one and stay on the site."""
from __future__ import annotations

import csv
import io
import json
import zipfile
from types import SimpleNamespace

import pytest
from test_people import CIK, NEWEST, flags

from foci_screen import people
from foci_screen import people_sources as ps
from foci_screen.models import Entity
from foci_screen.store import Store


def zipped(rows: list[dict]) -> bytes:
    text = io.StringIO()
    writer = csv.DictWriter(text, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("data.csv", text.getvalue().encode("iso-8859-1"))
    return out.getvalue()


# FARA's bulk files as its website writes the headers ...
FARA_FILES = {
    "FARA_All_Registrants": zipped([
        {"Registration Number": "7001", "Registration Date": "01/02/2020",
         "Termination Date": "", "Name": "Roe, Jane", "City": "Austin", "State": "TX"},
        {"Registration Number": "7002", "Registration Date": "01/02/2020",
         "Termination Date": "", "Name": "Capitol Strategies Group, LLC", "City": "DC",
         "State": "DC"}]),
    "FARA_All_ShortForms": zipped([
        {"Registration Number": "7002", "Registrant Name": "Capitol Strategies Group, LLC",
         "Short Form Last Name": "Haddad", "Short Form First Name": "Omar",
         "Short Form Termination Date": "", "Address 1": "1 K St", "City": "Washington",
         "State": "DC"},
        {"Registration Number": "7002", "Registrant Name": "Capitol Strategies Group, LLC",
         "Short Form Last Name": "Zhang", "Short Form First Name": "Wei",
         "Short Form Termination Date": "03/04/2024", "Address 1": "", "City": "",
         "State": "NY"}]),
    "FARA_All_ForeignPrincipals": zipped([
        {"Registration Number": "7001", "Foreign Principal": "Ministry of Commerce",
         "Foreign Principal Termination Date": "", "Country/Location Represented": "CHINA",
         "City": "Beijing", "State": ""},
        {"Registration Number": "7002", "Foreign Principal": "Gulf Holdings",
         "Foreign Principal Termination Date": "", "Country/Location Represented":
         "UNITED ARAB EMIRATES", "City": "Dubai", "State": ""},
        {"Registration Number": "9999", "Foreign Principal": "Not anyone's",
         "Foreign Principal Termination Date": "", "Country/Location Represented": "FRANCE",
         "City": "Paris", "State": ""}]),
}

# ... and as its API spells them.
FARA_API_SPELLING = {
    "FARA_All_Registrants": zipped([
        {"REG_NUMBER": "7001", "TERMINATION_DATE": "", "NAME": "Roe, Jane", "STATE": "TX"}]),
    "FARA_All_ShortForms": zipped([
        {"REG_NUMBER": "7002", "REGISTRANT_NAME": "Capitol Strategies Group, LLC",
         "SF_LAST_NAME": "Haddad", "SF_FIRST_NAME": "Omar", "SF_TERMINATION_DATE": "",
         "STATE": "DC"}]),
    "FARA_All_ForeignPrincipals": zipped([
        {"REG_NUMBER": "7001", "FP_NAME": "Ministry of Commerce", "FP_TERMINATION_DATE": "",
         "COUNTRY_NAME": "CHINA"}]),
}


def test_the_register_is_read_whichever_way_its_headers_are_spelled():
    for files in (FARA_FILES, FARA_API_SPELLING):
        built = ps.build_fara(files)
        names = {p["name"]: p for p in built["people"]}
        assert names["Roe, Jane"]["kind"] == "is a registered foreign agent"
        assert names["Roe, Jane"]["state"] == "TX"
        assert names["Omar Haddad"]["kind"] == "works for a registered foreign agent"
        assert names["Omar Haddad"]["registrant"] == "Capitol Strategies Group, LLC"
        assert built["principals"]["7001"][0]["country"] == "CHINA"
    built = ps.build_fara(FARA_FILES)
    assert "Capitol Strategies Group, LLC" not in {p["name"] for p in built["people"]}, \
        "a firm is not a person"
    assert {p["name"]: p["terminated"] for p in built["people"]}["Wei Zhang"] is True
    assert "9999" not in built["principals"], "only the principals of the people kept"


class Bulk:
    """efile.fara.gov, counted."""

    def __init__(self, files=None, status=200):
        self.files, self.status, self.asked = files or FARA_FILES, status, []

    def get_bytes(self, url, **kw):
        self.asked.append(url)
        name = url.rsplit("/", 1)[-1].removesuffix(".csv.zip")
        return (self.status, self.files[name] if self.status == 200 else b"")


def current(name):
    return next(p for p in people.ties(NEWEST, None) if p["name"] == name)


def test_fara_needs_the_same_name_and_the_same_state(tmp_path):
    fara = ps.Fara(Bulk(), str(tmp_path))
    yes, maybe = fara.matches(current("Jane Roe"))           # Austin, TEXAS; FARA: TX
    assert [h["reg"] for h in yes] == ["7001"] and maybe == []
    assert yes[0]["principals"][0]["tier"] == "statutory", "China"
    assert yes[0]["url"].endswith("7001")
    yes, maybe = fara.matches(current("Omar Haddad"))        # Dubai; FARA: DC
    assert yes == [] and [h["registrant"] for h in maybe] == ["Capitol Strategies Group, LLC"]
    assert fara.coverage() == ""


def test_fara_is_read_once_a_day_and_an_outage_once_an_hour(tmp_path):
    bulk = Bulk()
    ps.Fara(bulk, str(tmp_path)).matches(current("Jane Roe"))
    ps.Fara(bulk, str(tmp_path)).matches(current("Jane Roe"))
    assert len(bulk.asked) == 3, "three files, once"
    assert (tmp_path / "fara" / "index.json").is_file(), "out of the HTTP cache's pruning"

    down = Bulk(status=503)
    fara = ps.Fara(down, str(tmp_path / "other"))
    assert fara.matches(current("Jane Roe")) == ([], [])
    assert fara.coverage().startswith("FARA not checked: RuntimeError: efile.fara.gov "
                                      "answered 503")
    again = ps.Fara(down, str(tmp_path / "other"))
    again.matches(current("Jane Roe"))
    assert len(down.asked) == 1 and "failed within the hour" in again.coverage()


class Api:
    """offshoreleaks.icij.org, as a stub."""

    def __init__(self, icij=None, countries=None, status=200):
        self.icij, self.countries = icij or {}, countries or {}
        self.status, self.calls = status, []

    def request(self, method, url, json_body=None, params=None, headers=None, **kw):
        self.calls.append((method, url, json_body, params, headers))
        if self.status != 200:
            return {"status": self.status, "json": None}
        if url == ps.ICIJ_RECONCILE and method == "POST":
            return {"status": 200, "json": {q: {"result": self.icij.get(v["query"], [])}
                                            for q, v in json_body["queries"].items()}}
        ids = json.loads(params["extend"])["ids"]
        return {"status": 200, "json": {"rows": {
            i: {"country_codes": [{"str": self.countries.get(i, "")}]} for i in ids}}}


def test_offshore_leaks_needs_the_same_country_and_not_the_united_states():
    api = Api(icij={"Wei Ming Zhang": [{"id": "1", "name": "ZHANG, Wei"},
                                       {"id": "2", "name": "Zhang Wei Jun"}],
                    "Omar Haddad": [{"id": "3", "name": "Omar Haddad"}],
                    "Jane Roe": [{"id": "4", "name": "Jane Roe"}]},
              countries={"1": "CHN;HKG", "3": "GBR", "4": "USA"})
    found = ps.OffshoreLeaks(api).matches([current(n) for n in
                                           ("Wei Ming Zhang", "Omar Haddad", "Jane Roe")])
    zhang, haddad, roe = (found[people.person_id(n)] for n in
                          ("Wei Ming Zhang", "Omar Haddad", "Jane Roe"))
    assert [h["id"] for h in zhang[0]] == ["1"] and zhang[0][0]["countries"] == \
        ["China", "Hong Kong"]
    assert zhang[1] == [], "a different middle name is another person, not shown at all"
    assert haddad == ([], [{"id": "3", "name": "Omar Haddad", "countries": ["United Kingdom"],
                            "url": ps.ICIJ_NODE.format(id="3")}])
    assert roe[0] == [] and len(roe[1]) == 1, "an American of the same name: too many people"
    assert api.calls[0][2]["queries"]["q0"] == {"query": "Wei Ming Zhang", "type": "Officer",
                                                "limit": 5}


@pytest.fixture(autouse=True)
def fresh_opensanctions():
    """Each test's database is its own: nothing loaded by another test is reused."""
    ps._LOADED.update(version=None, by_names=None)
    yield
    ps._LOADED.update(version=None, by_names=None)


def ftm(id_, schema="Person", **props) -> bytes:
    """One line of a FollowTheMoney entity file, as OpenSanctions writes it."""
    return json.dumps({"id": id_, "schema": schema, "caption": (props.get("name") or [id_])[0],
                       "datasets": ["test"], "properties": props}).encode()


OS_FILES = {
    "sanctions": [
        ftm("NK-1", name=["ZHANG, Wei"], alias=["Zhang Wei"], topics=["sanction"],
            nationality=["cn"]),
        ftm("NK-2", name=["Omar Haddad"], topics=["sanction"], country=["sy"]),
        ftm("NK-3", schema="Company", name=["Haddad Trading LLC"], topics=["sanction"]),
        ftm("NK-4", name=["Pierre Durand"], topics=["sanction.linked"], country=["fr"]),
        b"not json at all, a stray line",
    ],
    "peps": [
        ftm("Q-2", name=["Omar Haddad"], topics=["role.pep"], country=["ae"]),
        ftm("Q-3", name=["Jean Martin"], topics=["role.pep"], country=["fr"]),
        ftm("Q-4", name=["Ivan Petrov"], topics=["role.rca"], citizenship=["ru"]),
        ftm("NK-1", name=["ZHANG, Wei"], topics=["role.pep"], country=["cn"]),
        ftm("Q-5", schema="Position", name=["Deputy minister"], country=["ru"]),
    ],
}


class OsFiles:
    """data.opensanctions.org, as a stub: each collection's index.json and its
    entities.ftm.json, streamed."""

    def __init__(self, files=None, version="v1", fail=False):
        self.files, self.version, self.fail = files or OS_FILES, version, fail
        self.streamed: list[str] = []

    def get(self, url, **kw):
        return {"status": 200, "json": {"version": self.version}}

    def stream_lines(self, url, **kw):
        collection = url.split("/latest/")[1].split("/")[0]
        self.streamed.append(collection)
        if self.fail:
            raise RuntimeError("data.opensanctions.org answered 503")
        yield from self.files[collection]


def load_opensanctions(store, files=None):
    assert ps.OpenSanctionsData(OsFiles(files)).refresh(store, force=True) == "built"


def test_the_bulk_files_are_read_for_the_people_that_matter():
    assert ps.tier_codes() == {"cn", "hk", "mo", "cu", "ir", "kp", "ru", "ve", "by", "sy",
                               "ae", "vg", "ky", "sc"}
    built = {r[0]: r for r in ps.build_opensanctions(OS_FILES)["people"]}
    assert set(built) == {"NK-1", "NK-2", "NK-4", "Q-2", "Q-4"}, \
        "every sanctioned person; politically exposed ones of a tier's country; no companies"
    assert built["NK-1"][2] == ["ZHANG, Wei", "Zhang Wei"], "names and aliases"
    assert built["NK-1"][4] == ["role.pep", "sanction"], "in both collections: both reasons"
    assert built["Q-4"][3] == ["ru"], "citizenship counts as a country"


def test_the_bulk_files_are_read_once_a_day_and_an_outage_keeps_the_old_copy(tmp_path):
    store = Store(str(tmp_path / "os.db"), tenant_id="default")
    files = OsFiles()
    data = ps.OpenSanctionsData(files)
    assert data.refresh(store) == "built" and files.streamed == ["sanctions", "peps"]
    assert data.refresh(store) == "not due", "a day has not passed"
    info = store.reference_data_info(ps.OS_KIND)
    assert info["note"] == "5 people" and info["version"] == "sanctions:v1;peps:v1"

    with store._tx() as c:              # a day later, and nothing new published
        c.execute("UPDATE reference_data SET built_at='2026-01-01T00:00:00Z',"
                  " tried_at='2026-01-01T00:00:00Z'")
    files.streamed.clear()
    assert data.refresh(store) == "unchanged" and files.streamed == []
    assert store.reference_data_info(ps.OS_KIND)["built_at"] > "2026-01-01", "checked now"
    assert len(store.reference_data(ps.OS_KIND)["payload"]["people"]) == 5

    with store._tx() as c:              # a day later again, a new export, and an outage
        c.execute("UPDATE reference_data SET built_at='2026-01-01T00:00:00Z',"
                  " tried_at='2026-01-01T00:00:00Z'")
    down = ps.OpenSanctionsData(OsFiles(version="v2", fail=True))
    assert down.refresh(store) == "failed"
    assert "503" in store.reference_data_info(ps.OS_KIND)["note"]
    assert len(store.reference_data(ps.OS_KIND)["payload"]["people"]) == 5, "the old copy"
    assert down.refresh(store) == "not due", "tried within the last two hours"
    store.close()


def test_opensanctions_needs_the_same_name_and_country(tmp_path):
    store = Store(str(tmp_path / "os.db"), tenant_id="default")
    load_opensanctions(store)
    data = ps.OpenSanctionsData(OsFiles())
    found = data.matches([current(n) for n in ("Wei Ming Zhang", "Omar Haddad", "Jane Roe")],
                         store)
    zhang = found[people.person_id("Wei Ming Zhang")]
    assert [h["id"] for h in zhang[0]] == ["NK-1"] and zhang[1] == []
    assert zhang[0][0]["said"] == ["a politically exposed person", "sanctioned"]
    haddad = found[people.person_id("Omar Haddad")]
    assert [h["id"] for h in haddad[0]] == ["Q-2"], "the UAE, as on the Form D"
    assert [h["id"] for h in haddad[1]] == ["NK-2"], "Syria: most likely another person"
    assert people.person_id("Jane Roe") not in found
    assert ps.opensanctions_tier(zhang[0][0], current("Wei Ming Zhang")) == "sanction"
    assert ps.opensanctions_tier(haddad[0][0], current("Omar Haddad")) == "concern"
    assert ps.opensanctions_tier(haddad[0][0], current("Jane Roe")) == "", "Texas"
    assert data.coverage() == ""
    store.close()


def test_without_its_data_opensanctions_is_said_not_checked(tmp_path):
    store = Store(str(tmp_path / "os.db"), tenant_id="default")
    sources = ps.Sources(SimpleNamespace(request=Api().request, get_bytes=Bulk().get_bytes),
                         str(tmp_path))
    sources.apply(people.ties(NEWEST, None), store=store)
    assert sources.coverage() == ["OpenSanctions not checked: its data has not been loaded "
                                  "yet; the site loads it once a day"]
    assert sources.unread() == {"opensanctions"}, "what it found last time is kept"
    store.close()


def found_with_sources(tmp_path, api=None, store=None):
    """people.ties with the three sources applied; OpenSanctions' data loaded
    into `store` (a new one in tmp_path if none is given)."""
    api = api or Api(icij={"Omar Haddad": [{"id": "3", "name": "Omar Haddad"}]},
                     countries={"3": "ARE"})
    if store is None:
        store = Store(str(tmp_path / "os.db"), tenant_id="default")
        load_opensanctions(store)
    http = SimpleNamespace(request=api.request, get_bytes=Bulk().get_bytes)
    sources = ps.Sources(http, str(tmp_path))
    found = people.ties(NEWEST, None)
    sources.apply(found, store=store)
    return found, sources


def test_the_documents_and_their_flags_name_no_one(tmp_path):
    found, sources = found_with_sources(tmp_path)
    docs = [d for d in people.documents(NEWEST, CIK, found=found)
            if d.meta["tie"] in ("fara", "offshore", "opensanctions")]
    assert sorted(d.meta["tie"] for d in docs) == ["fara", "offshore", "opensanctions",
                                                   "opensanctions"]
    for d in docs:
        for n in ("Zhang", "Wei", "Roe", "Haddad", "Capitol", "Ministry"):
            assert n not in d.text and n not in d.title and n not in d.key, (n, d.key)
    fara = next(d for d in docs if d.meta["tie"] == "fara")
    assert "for principals in China" in fara.text and fara.meta["tier"] == "statutory"
    signals = {(s.rule_id, s.severity) for s in flags(docs)}
    assert signals == {("PERSON-FARA-01", "medium"), ("PERSON-OFFSHORE-01", "low"),
                       ("PERSON-OPENSANCTIONS-01", "high"),
                       ("PERSON-OPENSANCTIONS-01", "medium")}
    assert all(s.category == "PEOPLE" for s in flags(docs)), "on the site only"
    offshore = next(s for s in flags(docs) if s.rule_id == "PERSON-OFFSHORE-01")
    assert "lawful" in offshore.rationale and "Not confirmed" in offshore.rationale
    assert sources.coverage() == [] and sources.failed() is False


def test_a_registration_that_has_ended_is_rated_low(tmp_path):
    files = dict(FARA_FILES)
    files["FARA_All_Registrants"] = zipped([
        {"Registration Number": "7001", "Termination Date": "05/06/2023", "Name": "Roe, Jane",
         "State": "TX"}])
    http = SimpleNamespace(request=Api().request, get_bytes=Bulk(files).get_bytes)
    found = ps.Sources(http, str(tmp_path)).apply(people.ties(NEWEST, None))
    [doc] = [d for d in people.documents(NEWEST, CIK, found=found) if d.meta["tie"] == "fara"]
    assert "the registration has ended" in doc.text
    assert {(s.rule_id, s.severity) for s in flags([doc])} == {("PERSON-FARA-01", "low")}


def test_what_a_source_that_was_down_found_last_time_is_kept():
    pid = people.person_id("Omar Haddad")
    before = {pid: {"name": "Omar Haddad", "listed": [], "fara": [{"reg": "7002"}],
                    "offshore": [{"id": "old"}], "opensanctions": [],
                    "same_name_only": [{"entry": "x", "list": "SDN"},
                                       {"source": "FARA", "reg": "7003"}]}}
    now = {pid: {"name": "Omar Haddad", "listed": [], "fara": [], "offshore": [{"id": "3"}],
                 "opensanctions": [], "same_name_only": []}}
    kept = ps.carry_over(now, before, {"fara"})[pid]
    assert kept["fara"] == [{"reg": "7002"}] and kept["offshore"] == [{"id": "3"}]
    assert kept["same_name_only"] == [{"source": "FARA", "reg": "7003"}], \
        "the lists were read: their old same-name entry goes"
    assert ps.carry_over(now, before, set()) == now


# ------------------------------------------------------------- the screen

def test_the_screen_checks_them_and_says_what_it_could_not(tmp_path):
    from test_people import SDN_ZHANG, lists_of
    from test_screening_quality import bare_screener

    from foci_screen.pipeline import ScreenOptions
    store = Store(str(tmp_path / "p.db"), tenant_id="default")
    store.set_entity_link("UEI1", status="confirmed", cik=CIK)
    store.save_formd_snapshot(CIK, NEWEST, "2026-09-03")
    entity = Entity(name="ACME DYNAMICS INC", uei="UEI1")
    label = "The company's people (Form D)"

    # OpenSanctions' data not loaded yet: said, and not taken for "nothing".
    _, sources = found_with_sources(tmp_path / "c1")
    screener = bare_screener(lists=lists_of(SDN_ZHANG), people_sources=sources)
    screener.store = store
    coverage: dict = {}
    screener._gather(entity, ScreenOptions(agency="x", skip_web=True), lambda m: None,
                     coverage)
    assert coverage[label].startswith("not fully checked: OpenSanctions not checked: its "
                                      "data has not been loaded yet")

    load_opensanctions(store)
    coverage = {}
    docs = screener._gather(entity, ScreenOptions(agency="x", skip_web=True), lambda m: None,
                            coverage)
    assert coverage[label] == "checked"
    assert {d.meta["tie"] for d in docs if d.source == "people"} == {
        "place", "listed", "fara", "offshore", "opensanctions"}
    kept = {m["name"]: m for m in store.person_matches("UEI1").values()}
    assert kept["Jane Roe"]["fara"][0]["reg"] == "7001"
    assert kept["Omar Haddad"]["offshore"][0]["id"] == "3"

    # ICIJ down: said, and what it found last time is kept.
    down = Api(status=503)
    sources = ps.Sources(SimpleNamespace(request=down.request, get_bytes=Bulk().get_bytes),
                         str(tmp_path / "c1"))
    screener.people_sources = sources
    coverage = {}
    screener._gather(entity, ScreenOptions(agency="x", skip_web=True), lambda m: None,
                     coverage)
    assert coverage[label] == ("not fully checked: Offshore Leaks not checked: "
                               "offshoreleaks.icij.org answered 503")
    kept = {m["name"]: m for m in store.person_matches("UEI1").values()}
    assert kept["Omar Haddad"]["offshore"][0]["id"] == "3"
    store.close()


def test_accounts_see_each_source(tmp_path, monkeypatch):
    import importlib

    from fastapi.testclient import TestClient
    for name in ("DATABASE_URL", "REDIS_URL", "CRON_SECRET"):
        monkeypatch.delenv(name, raising=False)
    for k, v in {"FOCI_API_KEYS": "default:admin-key", "FOCI_DB": str(tmp_path / "w.db"),
                 "FOCI_CACHE": str(tmp_path / "cache"), "FOCI_OUT": str(tmp_path / "out"),
                 "FOCI_PUBLIC": "true"}.items():
        monkeypatch.setenv(k, v)
    from foci_screen.api import app as app_module
    importlib.reload(app_module)
    store = app_module.store_for("default")
    store.set_entity_link("UEI1", status="confirmed", cik=CIK)
    store.save_formd_snapshot(CIK, NEWEST, "2026-09-03")
    found, _ = found_with_sources(tmp_path / "c")
    store.save_person_matches("UEI1", {p["person_id"]: {
        "name": p["name"], "listed": [], "fara": p["fara"], "offshore": p["offshore"],
        "opensanctions": p["opensanctions"], "same_name_only": p["same_name_only"]}
        for p in found})
    c = TestClient(app_module.app)
    assert c.get("/v1/entities/UEI1/people").status_code == 401
    shown = {p["name"]: p for p in c.get("/v1/entities/UEI1/people", headers={
        "Authorization": "Bearer admin-key"}).json()["people"]}
    assert shown["Jane Roe"]["fara"][0]["registrant"] == "Roe, Jane"
    assert shown["Omar Haddad"]["offshore"][0]["id"] == "3"
    assert shown["Wei Ming Zhang"]["opensanctions"][0]["said"] == [
        "a politically exposed person", "sanctioned"]
    assert {h["source"] for h in shown["Omar Haddad"]["same_name_only"]} == {
        "FARA", "OpenSanctions"}


def test_a_bulk_file_is_streamed_and_a_failed_answer_is_an_error(tmp_path):
    from foci_screen.httpclient import HttpClient
    cfg = SimpleNamespace(user_agent="foci-screen tests", rate_limit_qps=1000,
                          cache_dir=str(tmp_path))
    client = HttpClient(cfg)

    def answer(status):
        closed = []
        resp = SimpleNamespace(status_code=status, close=lambda: closed.append(True),
                               iter_lines=lambda chunk_size: iter([b'{"id": "a"}', b'{}']))
        client.session = SimpleNamespace(get=lambda url, timeout, stream: resp)
        return closed
    closed = answer(200)
    assert list(client.stream_lines(ps.OS_FILE.format(collection="sanctions"))) == [
        b'{"id": "a"}', b'{}'] and closed == [True]
    answer(503)
    with pytest.raises(RuntimeError, match="data.opensanctions.org answered 503"):
        list(client.stream_lines(ps.OS_FILE.format(collection="sanctions")))


def test_the_scheduler_loads_them_when_it_has_nothing_to_screen(tmp_path, monkeypatch):
    import importlib

    from fastapi.testclient import TestClient
    for name in ("DATABASE_URL", "REDIS_URL", "CRON_SECRET"):
        monkeypatch.delenv(name, raising=False)
    for k, v in {"FOCI_DB": str(tmp_path / "w.db"), "FOCI_CACHE": str(tmp_path / "cache"),
                 "FOCI_OUT": str(tmp_path / "out"), "FOCI_PUBLIC": "true"}.items():
        monkeypatch.setenv(k, v)
    from foci_screen.api import app as app_module
    importlib.reload(app_module)
    asked = []
    monkeypatch.setattr(ps.OpenSanctionsData, "refresh",
                        lambda self, store, force=False: asked.append(store) or "built")
    c = TestClient(app_module.app)
    assert c.post("/v1/schedule/watchlists").json()["status"] in (
        "nothing due", "not a screening time")
    assert asked == [], "FOCI_OPENSANCTIONS=off, as for every test"
    monkeypatch.setenv("FOCI_OPENSANCTIONS", "daily")
    c.post("/v1/schedule/watchlists")
    assert len(asked) == 1


def test_an_unreadable_version_is_not_taken_for_the_same_one(tmp_path):
    """index.json not answering is "?" each time; two unknowns are not the same
    export, or the copy would never be refreshed while it stays unreadable."""
    store = Store(str(tmp_path / "os.db"), tenant_id="default")
    files = OsFiles(version=None)
    data = ps.OpenSanctionsData(files)
    assert data.refresh(store) == "built"
    assert store.reference_data_info(ps.OS_KIND)["version"] == "sanctions:?;peps:?"
    with store._tx() as c:              # a day later, index.json still not answering
        c.execute("UPDATE reference_data SET built_at='2026-01-01T00:00:00Z',"
                  " tried_at='2026-01-01T00:00:00Z'")
    files.streamed.clear()
    assert data.refresh(store) == "built" and files.streamed == ["sanctions", "peps"]
    store.close()
