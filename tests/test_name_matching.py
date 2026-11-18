"""A company's name, recognised however it is written, and only its own (18 November 2026).

Two failures, both seen on real data. Screening a company by name screened
whoever USAspending's recipient search returned: "Apex" screened CAPEX
CONSTRUCTION LLC, for the letters inside its name; "Leidos" screened Leidos
Biomedical ahead of Leidos itself, and Dynetics, under its parent's name; and
"Boeing" spent one of its three places on the Bell Boeing joint venture. And
search answered "nothing here" to contractors that were here, written another
way: "NanoNuclear" (NANO NUCLEAR ENERGY INC.), "Virtuix Holdings" (VIRTUIX
INC), "SafePro Group", "AirVev", "Boeing Aerospace Ops".
"""
from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient
from test_search import make_contract

from foci_screen import aliases
from foci_screen.models import Contract
from foci_screen.pipeline import named_recipients
from foci_screen.store import Store

AUTH = {"X-API-Key": "secret-key"}


# ---------------------------------------------------------------- the matcher

@pytest.mark.parametrize("typed,name,how", [
    ("Boeing", "THE BOEING COMPANY", aliases.SAME_NAME),
    ("LOCKHEED MARTIN CORPORATION", "LOCKHEED MARTIN CORP", aliases.SAME_NAME),
    ("Shield A.I.", "SHIELD AI INC", aliases.SAME_NAME),
    ("Air Vev", "AIRVEV LLC", aliases.SAME_NAME),
    ("Boeing Aerospace Ops", "BOEING AEROSPACE OPERATIONS, INC.", aliases.SAME_NAME),
    ("Booz Allen", "BOOZ ALLEN HAMILTON INC", aliases.STARTS_WITH),
    ("Leidos", "LEIDOS BIOMEDICAL RESEARCH INC", aliases.STARTS_WITH),
    ("NanoNuclear", "NANO NUCLEAR ENERGY INC.", aliases.STARTS_WITH),
    ("Boeing", "BELL BOEING JOINT PROJECT OFFICE", aliases.HAS_THE_WORDS),
    ("Allen Booz", "BOOZ ALLEN HAMILTON INC", aliases.HAS_THE_WORDS),
    ("Apex", "CAPEX CONSTRUCTION LLC", aliases.NOT_NAMED),
    ("Leidos", "DYNETICS, INC.", aliases.NOT_NAMED),
    ("Ball Aerospace", "BAE SYSTEMS SPACE & MISSION SYSTEMS INC.", aliases.NOT_NAMED),
    # Never part of a word: the case aliases.tokens was written for.
    ("space systems", "SPACEX SYSTEMS LLC", aliases.NOT_NAMED),
    ("Lockheed", "LOCKWOOD BROTHERS LLC", aliases.NOT_NAMED),
])
def test_how_a_name_answers_a_name_typed(typed, name, how):
    assert aliases.how_named(typed, name) == how


def test_a_word_still_being_typed_counts_only_in_a_search():
    assert aliases.how_named("lockh mart", "LOCKHEED MARTIN CORP") == aliases.NOT_NAMED
    assert aliases.how_named("lockh mart", "LOCKHEED MARTIN CORP",
                             word_starts=True) == aliases.HAS_THE_WORDS
    assert aliases.how_named("nanonuc", "NANO NUCLEAR ENERGY INC.",
                             word_starts=True) == aliases.STARTS_WITH


NAMES = [("1", "NANO NUCLEAR ENERGY INC."), ("2", "VIRTUIX INC"),
         ("3", "SAFE PRO GROUP, INC."), ("4", "AIR VEV INC."),
         ("5", "BOEING AEROSPACE OPERATIONS, INC."), ("6", "SHIELD AI INC"),
         ("7", "LOCKHEED MARTIN CORP")]


@pytest.mark.parametrize("typed,key", [
    ("NanoNuclear", "1"), ("Virtuix Holdings", "2"), ("SafePro Group", "3"),
    ("AirVev", "4"), ("boeing aerospace ops", "5"), ("Shield A.I.", "6"),
    ("Lockheed Martin Group", "7"),
])
def test_names_written_another_way_are_found(typed, key):
    assert [k for k, _, _ in aliases.loose_matches(typed, NAMES)][:1] == [key]


@pytest.mark.parametrize("typed", ["Holdings", "Holdings Group", "acme holdings", "zz"])
def test_a_word_any_company_could_carry_is_never_all_that_is_matched(typed):
    """Left out only when something distinctive is left: "Holdings Group"
    is not every company with "Group" in its name."""
    assert aliases.loose_matches(typed, NAMES) == []


# --------------------------------------------------------- screening a company

def awards(*rows):
    """`ranked` as the pipeline makes it: (key, awards), largest first."""
    return [(uei, [Contract(award_id=uei, piid=uei, recipient_name=name, recipient_uei=uei,
                            award_amount=amount)])
            for name, uei, amount in rows]


def names(picked):
    return [contracts[0].recipient_name for _, contracts in picked]


def test_apex_is_not_capex():
    """The USAspending answer for "Apex", November 2026."""
    notes: list[str] = []
    picked = named_recipients("Apex", awards(
        ("GOLDBELT APEX, LLC", "MQ2ETHPEB7T6", 88_599_126),
        ("CAPEX CONSTRUCTION LLC", "VJWLNDEBBDM5", 49_074_272),
        ("APEX FSE JV LLC", "PZNLVGANJ3U3", 26_716_400),
        ("CAPEX & D SQUARE, A JOINT VENTURE LLC", "RJEDTJMZL3P5", 24_436_749),
        ("APEX TECHNOLOGY, INC.", "K28CM1LVN9H5", 22_000_000)), notes)
    assert names(picked) == ["APEX FSE JV LLC", "APEX TECHNOLOGY, INC.", "GOLDBELT APEX, LLC"]
    said = " ".join(notes)
    assert "CAPEX CONSTRUCTION LLC (UEI VJWLNDEBBDM5)" in said and "Not screened" in said
    assert "3 different companies" in said, "an ambiguous name says it is one"


def test_leidos_is_leidos_first_and_dynetics_is_named_not_screened():
    notes: list[str] = []
    picked = named_recipients("Leidos", awards(
        ("LEIDOS BIOMEDICAL RESEARCH INC", "HV8BH9BPG8Y9", 7_845_505_270),
        ("LEIDOS, INC.", "X38JVP4R72E1", 4_486_606_347),
        ("LEIDOS, INC.", "UE9QJD4KK1L6", 3_573_419_580),
        ("DYNETICS, INC.", "FH7ML8E9EWJ7", 1_030_028_471)), notes)
    assert names(picked)[:2] == ["LEIDOS, INC.", "LEIDOS, INC."]
    assert names(picked)[2] == "LEIDOS BIOMEDICAL RESEARCH INC"
    assert "DYNETICS" not in " ".join(names(picked)) and "DYNETICS, INC." in " ".join(notes)
    assert not any("different companies" in n for n in notes), "Leidos, Inc. is the name"


def test_boeing_is_the_boeing_company_before_a_joint_venture():
    notes: list[str] = []
    picked = named_recipients("Boeing", awards(
        ("THE BOEING COMPANY", "WZWRLY4G3PL8", 75_806_106_819),
        ("THE BOEING COMPANY", "JJM4FRDZJDX1", 30_120_943_084),
        ("BELL BOEING JOINT PROJECT OFFICE", "JHFZTG8ZC9V2", 25_418_359_840),
        ("THE BOEING COMPANY", "HLWWEH2CCXW5", 22_668_226_734)), notes)
    assert names(picked)[:3] == ["THE BOEING COMPANY"] * 3
    assert notes == [], "nothing was left out, and the name is Boeing's own"


def test_a_uei_typed_is_that_recipient():
    picked = named_recipients("jcbmlgpe6z71", awards(
        ("BOOZ ALLEN HAMILTON INC", "JCBMLGPE6Z71", 10_703_598_504)), [])
    assert names(picked) == ["BOOZ ALLEN HAMILTON INC"]


def test_when_none_has_the_name_nothing_is_screened_and_the_note_says_what_was_found():
    """Ball Aerospace is now BAE Systems Space & Mission Systems: screening it
    is the reader's call, made with its UEI, not a guess made for them."""
    notes: list[str] = []
    picked = named_recipients("Ball Aerosp", awards(
        ("BAE SYSTEMS SPACE & MISSION SYSTEMS INC.", "C8ZLJ61YJ528", 495_942_975)), notes)
    assert picked == []
    assert notes[0].startswith("Nothing screened")
    assert "C8ZLJ61YJ528" in notes[0]


def test_the_screen_of_a_company_screens_only_named_recipients(tmp_path, monkeypatch):
    """Through the pipeline itself: what is screened, and the note on the run."""
    from foci_screen import pipeline

    class Usa:
        def search_awards(self, *a, **k):
            return [Contract(award_id="1", piid="1", recipient_name="CAPEX CONSTRUCTION LLC",
                             recipient_uei="CAPEX0000001", award_amount=9e7),
                    Contract(award_id="2", piid="2", recipient_name="APEX TECHNOLOGY, INC.",
                             recipient_uei="APEX00000001", award_amount=2e7)]

        def enrich(self, c):
            return c

    screened: list[str] = []
    store = Store(str(tmp_path / "x.db"), tenant_id="acme")
    screener = pipeline.Screener.__new__(pipeline.Screener)
    screener.store, screener.usaspending = store, Usa()
    screener.fpds = type("F", (), {"enrich": lambda self, c: c})()
    screener.http = type("H", (), {"stats": {}})()
    screener._watchlist_id, screener._cached_policy = "", None
    monkeypatch.setattr(screener, "_subaward_entities", lambda *a: [], raising=False)
    monkeypatch.setattr(screener, "_build_entity",
                        lambda name, cs, opts: pipeline.Entity(name=name,
                                                               uei=cs[0].recipient_uei),
                        raising=False)
    monkeypatch.setattr(screener, "_screen_entity",
                        lambda e, *a, **k: screened.append(e.name), raising=False)
    monkeypatch.setattr(screener, "coverage_notes", lambda: [], raising=False)
    result = screener.run(pipeline.ScreenOptions(recipient="Apex", max_entities=3))
    store.close()
    assert screened == ["APEX TECHNOLOGY, INC."]
    assert any("CAPEX CONSTRUCTION LLC" in n for n in result.notes)


# --------------------------------------------------------------------- search

@pytest.fixture()
def store(tmp_path):
    s = Store(str(tmp_path / "n.db"), tenant_id="acme")
    s.start_run("DoD", {}, run_id="r1")
    for i, (name, uei) in enumerate([("NANO NUCLEAR ENERGY INC.", "NANO00000001"),
                                      ("VIRTUIX INC", "VIRT00000001"),
                                      ("LOCKHEED MARTIN CORP", "LOCK00000001")]):
        s.save_contract(make_contract(award_id=f"A{i}", piid=f"P{i}", recipient_name=name,
                                      recipient_uei=uei), "r1", uei)
    yield s
    s.close()


def test_the_strict_search_still_finds_nothing_for_these(store):
    """So the close matches are the only way they are found."""
    assert store.search_entities("NanoNuclear") == []
    assert store.search_entities("Virtuix Holdings") == []


def test_close_matches_are_found_marked_and_rated(store):
    rows = store.search_entities_loosely("NanoNuclear")
    assert [r["entity_name"] for r in rows] == ["NANO NUCLEAR ENERGY INC."]
    assert rows[0]["close"] is True and rows[0]["contract_count"] == 1
    assert [r["entity_key"] for r in store.search_entities_loosely("virtuix holdings")] \
        == ["VIRT00000001"]
    # A misspelling, as before.
    assert [r["entity_key"] for r in store.search_entities_loosely("lockhed martn")] \
        == ["LOCK00000001"]
    assert store.search_entities_loosely("Holdings") == []


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FOCI_API_KEYS", "acme:secret-key")
    monkeypatch.setenv("FOCI_DB", str(tmp_path / "s.db"))
    monkeypatch.setenv("FOCI_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("FOCI_OUT", str(tmp_path / "out"))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    from foci_screen.api import app as app_module
    importlib.reload(app_module)
    app_module._suggest_cache.clear()
    monkeypatch.setattr(app_module, "_remote_suggestions", lambda q: [])
    s = app_module.store_for("acme")
    s.start_run("DoD", {}, run_id="r1")
    s.save_contract(make_contract(recipient_name="NANO NUCLEAR ENERGY INC.",
                                  recipient_uei="NANO00000001"), "r1", "NANO00000001")
    return TestClient(app_module.app)


def test_the_results_page_offers_close_matches_apart(client):
    body = client.get("/v1/search?q=NanoNuclear", headers=AUTH).json()
    assert body["entities"] == []
    assert [e["entity_key"] for e in body["close_entities"]] == ["NANO00000001"]
    # Only when nothing matched as typed, and only on the first page.
    assert "close_entities" not in client.get("/v1/search?q=nano", headers=AUTH).json()
    assert "close_entities" not in client.get(
        "/v1/search?q=NanoNuclear&offset=10", headers=AUTH).json()


def test_the_box_suggests_them_as_close_matches(client):
    local = client.get("/v1/suggest?q=NanoNuclear", headers=AUTH).json()["local"]
    hits = [s for s in local if s["kind"] == "entity"]
    assert hits and hits[0]["key"] == "NANO00000001" and hits[0]["close"] is True
    assert hits[0]["detail"].startswith("close match")
