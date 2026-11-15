"""An undecided notice does not outlive its finding (15 November 2026).

On the live site five notices sat pending — ELEMENT 119, 4 STAR TECHNOLOGIES
and others, drafted from sanctions-list matches and foreign-funding flags the
rules have since stopped raising — after their contractors had screened clean:
the clean screen superseded the findings and left the drafts in the queue, to
be approved and sent. A clean screen now withdraws them, and the scheduler's
housekeeping clears those left before it did.

What must not change: a decision already made, a notice whose finding still
stands, and a notice with no finding on record at all.
"""
from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient
from test_speed import finding

from foci_screen.models import Contract, Entity
from foci_screen.pipeline import CLEAN_SCREEN_NOTE, Screener, ScreenOptions
from foci_screen.store import Store


def notice(store: Store, key: str, run: str = "r1", **kw) -> str:
    return store.create_notice(run_id=run, entity_key=key, entity_name=f"{key} LLC",
                               severity="medium", recipient="ko@agency.example",
                               officer_confidence="high", subject="Notice",
                               body_text="...", **kw)


@pytest.fixture()
def store(tmp_path):
    s = Store(str(tmp_path / "n.db"), tenant_id="acme")
    yield s
    s.close()


def test_a_clean_screen_withdraws_the_contractors_undecided_notices(store):
    entity = Entity(name="ACME", uei="U1")
    flagged = [Contract(award_id="N1", piid="N1", recipient_name="ACME",
                        country_of_incorporation="CHN")]
    clean = [Contract(award_id="N1", piid="N1", recipient_name="ACME")]
    screener = Screener.__new__(Screener)
    screener.store = store
    screener._gather = lambda *a, **k: []          # no documents, no network
    opts = ScreenOptions(agency="DoD", min_severity="low")

    found = screener._screen_entity(entity, flagged, "r1", opts, lambda *_: None)
    store.save_finding(found)
    pending = notice(store, "U1")
    approved = notice(store, "U1", run="r0")
    store.decide_notice(approved, "approved", decided_by="reviewer")
    other = notice(store, "U2")

    said: list[str] = []
    assert screener._screen_entity(entity, clean, "r2", opts, said.append) is None
    assert store.search_findings(entity_key="U1") == [], "the finding no longer stands"
    got = store.get_notice(pending)
    assert (got["status"], got["decided_by"]) == ("withdrawn", "system")
    assert got["decision_note"] == CLEAN_SCREEN_NOTE
    assert any("undecided notice(s) withdrawn" in line for line in said)
    assert store.get_notice(approved)["status"] == "approved", "a decision made is final"
    assert store.get_notice(other)["status"] == "pending", "another contractor's"


def test_a_clean_screen_that_could_not_read_a_source_withdraws_nothing(store):
    entity = Entity(name="ACME", uei="U1")
    screener = Screener.__new__(Screener)
    screener.store = store

    def gather(entity, opts, progress, coverage=None):
        coverage["SEC filings"] = "not fully checked: SEC EDGAR did not answer"
        return []
    screener._gather = gather
    store.save_finding(finding("U1", "medium"))
    pending = notice(store, "U1")
    screener._screen_entity(entity, [Contract(award_id="N1", piid="N1", recipient_name="ACME")],
                            "r2", ScreenOptions(agency="DoD", min_severity="low"),
                            lambda *_: None)
    assert store.search_findings(entity_key="U1"), "not clean: a source went unread"
    assert store.get_notice(pending)["status"] == "pending"


def test_only_notices_whose_own_finding_is_gone_are_left_behind(store):
    for key in ("GONE", "STANDS", "LATER"):
        store.save_finding(finding(key, "medium", run="r1"))
    gone, stands, later = (notice(store, k) for k in ("GONE", "STANDS", "LATER"))
    no_finding = notice(store, "NEVER")              # nothing on record says it has gone
    decided = notice(store, "GONE", run="r1")
    store.decide_notice(decided, "rejected", decided_by="reviewer")
    store.supersede_findings("GONE")
    # Superseded, then flagged again by a later run: the old draft's own
    # finding is still gone.
    store.supersede_findings("LATER")
    store.save_finding(finding("LATER", "low", run="r2"))

    left = {n["notice_id"] for n in store.notices_left_behind()}
    assert left == {gone, later}
    assert {n["tenant_id"] for n in store.notices_left_behind()} == {"acme"}
    assert stands not in left and no_finding not in left and decided not in left


def test_the_scheduler_clears_them_when_it_has_nothing_to_screen(tmp_path, monkeypatch):
    for k, v in {"FOCI_API_KEYS": "default:admin-key", "FOCI_DB": str(tmp_path / "h.db"),
                 "FOCI_CACHE": str(tmp_path / "cache"), "FOCI_OUT": str(tmp_path / "out"),
                 "FOCI_PUBLIC": "true", "FOCI_SCREEN_TIMES": "any"}.items():
        monkeypatch.setenv(k, v)
    for k in ("DATABASE_URL", "REDIS_URL", "CRON_SECRET"):
        monkeypatch.delenv(k, raising=False)
    from foci_screen.api import app as app_module
    importlib.reload(app_module)
    monkeypatch.setattr(app_module.queue, "enqueue", lambda *a, **kw: None)
    c = TestClient(app_module.app)
    # In a workspace of someone's own, as on the live site: every workspace is swept.
    mine = app_module.store_for("u-someone")
    mine.save_finding(finding("ELEMENT", "medium", run="r1"))
    mine.save_finding(finding("BEACON", "high", run="r1"))
    left, kept = notice(mine, "ELEMENT"), notice(mine, "BEACON")
    mine.supersede_findings("ELEMENT")

    assert c.post("/v1/schedule/watchlists").json()["status"] == "nothing due"
    got = mine.get_notice(left)
    assert got["status"] == "withdrawn" and got["decision_note"] == CLEAN_SCREEN_NOTE
    assert mine.get_notice(kept)["status"] == "pending", "its finding stands"
    assert mine.notices_left_behind() == []
