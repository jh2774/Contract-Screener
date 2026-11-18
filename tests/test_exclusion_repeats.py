"""One SAM.gov exclusion, one notice and one email (18 November 2026).

Beacon Industries' exclusion was notified and emailed again on 10, 13, 14 and
16 November with nothing in it changed. The extract's file name changes every
day (…_Extract_V2_26319.ZIP, …26320.ZIP) and was written into the first line
of each exclusion document, so the document changed every day; the flag then
quoted only that line, which gave it a new identity every day, and a new
notice replaced the last and was emailed.

Replayed here as a screen does it — read the record, compare it with the
stored copy, run the rules, raise notices, send alerts — over the days that
matter: the first sighting, the next day's extract, the first reading after
this fix (whose first line differs from every record stored before it), and a
record that really changes, which must still be news.
"""
from __future__ import annotations

import pytest
from test_mailer import NoFirms, Post, brevo
from test_sam_exclusions import StubHttp

from foci_screen import alerts, jobs
from foci_screen import portfolio as pf
from foci_screen.connectors.sam_exclusions import SAMExclusionsConnector
from foci_screen.models import Contract, Document, Entity
from foci_screen.notify import flags
from foci_screen.notify.mailer import Mailer
from foci_screen.risk import engine
from foci_screen.store import Store

ENTITY = Entity(name="HARBOUR OPTICS LLC", uei="HARBOUR00001")
AWARDS = [Contract(award_id="A1", piid="A1", recipient_name="HARBOUR OPTICS LLC",
                   recipient_uei="HARBOUR00001")]


@pytest.fixture()
def store(tmp_path):
    s = Store(str(tmp_path / "x.db"), tenant_id="acme")
    yield s
    s.close()


@pytest.fixture()
def record(tmp_path):
    """Harbour Optics' exclusion as the connector writes it, from a given day's
    extract, optionally with one field changed."""
    conn = SAMExclusionsConnector(StubHttp(), str(tmp_path))

    def make(file_name: str, **changed) -> Document:
        conn.file_name = file_name
        doc = conn.screen("x", uei="HARBOUR00001", cage="1ABC2")[0]
        for field, value in changed.items():
            line = next(ln for ln in doc.text.splitlines() if ln.startswith(field + ":"))
            doc.text = doc.text.replace(line, f"{field}: {value}")
            doc.meta = {**doc.meta, field.lower().replace(" ", "_"): value}
        return doc
    return make


def screen(store, doc: Document, run_id: str) -> tuple[list, list[str]]:
    store.start_run("DoD", {}, run_id=run_id)
    change = store.observe(doc)
    signals = engine.evaluate_documents([(doc, change)], ENTITY, AWARDS)
    finding = engine.build_finding(ENTITY, AWARDS, signals, run_id=run_id)
    store.save_finding(finding)
    raised, _ = jobs.raise_notices(store, [finding], run_id)
    return signals, raised


def before_this_fix(doc: Document, file_name: str) -> Document:
    """The same record as stored before 18 November: its first line named the
    day's extract."""
    lines = doc.text.split("\n")
    lines[0] = f"SAM.gov exclusion record ({file_name}):"
    return Document(**{**doc.__dict__, "text": "\n".join(lines)})


def test_the_next_days_extract_is_not_news(store, record):
    _, first = screen(store, record("SAM_Exclusions_Public_Extract_V2_26319.ZIP"), "r1")
    assert len(first) == 1, "the first sighting is notified"
    signals, again = screen(store, record("SAM_Exclusions_Public_Extract_V2_26320.ZIP"), "r2")
    assert again == [], "the same exclusion in the next day's file is not news"
    assert signals[0].rule_id == "EXCL-SAM-01" and not signals[0].is_new


def test_the_first_reading_after_this_fix_is_not_news_either(store, record):
    """Every exclusion stored before the fix named its extract in its first
    line, so the first reading after it differs there, and only there."""
    old = before_this_fix(record("whatever.ZIP"), "SAM_Exclusions_Public_Extract_V2_26319.ZIP")
    _, first = screen(store, old, "r1")
    assert len(first) == 1
    signals, again = screen(store, record("SAM_Exclusions_Public_Extract_V2_26322.ZIP"), "r2")
    assert again == []
    [flag] = signals
    assert not flag.is_new and flag.change == "", "no 'text added' said of it"
    assert "Excluding Agency: DLA" in flag.evidence, "the whole record is the evidence"
    assert "26319" not in flag.evidence and "26322" not in flag.evidence


def test_a_record_that_really_changes_is_still_news(store, record):
    _, first = screen(store, record("a.ZIP"), "r1")
    assert len(first) == 1
    changed = {"Exclusion Type": "Prohibition/Restriction"}
    signals, again = screen(store, record("b.ZIP", **changed), "r2")
    assert len(again) == 1, "a new kind of exclusion is news"
    [flag] = signals
    assert flag.is_new and "Exclusion Type: Prohibition/Restriction" in flag.evidence
    assert flag.change.startswith("Text added to this document")
    # As an email quotes it: the record's fields, the changed one as it is now.
    quoted = flags.found_text({"source": "sam_exclusions", "evidence": flag.evidence})
    assert quoted.count("Exclusion Type: Prohibition/Restriction") == 1
    assert "Excluding Agency: DLA" in quoted
    # And the day after, the changed record is not news a second time.
    _, after = screen(store, record("c.ZIP", **changed), "r3")
    assert after == []


def test_an_unchanged_exclusion_is_rated_as_itself_not_as_news(store, record):
    """The new-evidence weight (x1.6) made Beacon CRITICAL every day it looked
    changed; read as unchanged it is what an exclusion by identifier is."""
    news, _ = screen(store, record("a.ZIP"), "r1")
    same, _ = screen(store, record("b.ZIP"), "r2")
    assert news[0].severity == "critical" and same[0].severity == "high"


def test_the_alert_list_hears_of_it_once(monkeypatch, store, record):
    post = Post(monkeypatch)
    key = pf.encode(pf.from_entity_keys("Watch", ["HARBOUR00001"]))
    sid = store.save_alert_subscription(name="Watch", emails=["ko@agency.gov"],
                                        companies=["HARBOUR00001"], portfolio_key=key)
    for day, name in enumerate(["26319", "26320", "26321", "26322"]):
        screen(store, record(f"SAM_Exclusions_Public_Extract_V2_{name}.ZIP"), f"r{day}")
        alerts.run_alerts(store, NoFirms(), Mailer(brevo()))
    assert len(store.alert_deliveries(sid)) == 1, "four days, one exclusion, one email"
    assert len(post.calls) == 1
