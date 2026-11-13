"""Findings recorded under earlier rules, checked against the rules now.

A contractor is screened again when the rules change (scopes.RULES_VERSION),
but a whole office's watch reaches a few dozen a run, and until it does, what
an earlier version said stays on the site as if it were said today. In
November 2026 that was 487 of the latest 500 findings flagging foreign funds
on awards whose FPDS field reads "X", "not applicable", and CRITICAL sanctions
matches such as HERMEUS CORP for HERMES and ADA TECHNOLOGIES for 0DAY
TECHNOLOGIES, which the matching since 5 November does not make; and, under
rules version 6, export-list matches on one ordinary word — "4 STAR
TECHNOLOGIES" for a "Joint Stock Company STAR" in Perm.

Some of what changed can be checked from what a finding already holds, with
nothing fetched: the foreign-funding value is in the flag; the two names a
sanctions match compared, and where the listed company is, are in its
evidence; and where the contractor is, in the finding. A flag the rules now would not
raise is taken out, with whatever else came from the same list entry; the
finding is rated again (engine.rate) on what is left, or, with nothing left,
no longer stands (it stays in the contractor's history). Everything else waits
for the contractor's next screen, which replaces it.

Never raises a rating, and never touches a finding made under the current
rules.
"""
from __future__ import annotations

import json
import re

from ..connectors import screening_lists
from ..models import signal_key
from . import engine

# Raise when the checks below change, and every finding not yet checked under
# them is checked again.
#   1  12 Nov 2026: FPDS foreign funding "X"; the SDN fuzzy matches of before
#      5 November
#   2  12 Nov 2026: list matches on one distinctive word with nothing beyond
#      the name (rules version 6)
RESCORE_VERSION = 2

# The evidence of a sanctions match before 5 November 2026, which compared
# names fuzzily against the SDN list:
#   "OFAC SDN entry 31794: HERMES (program RUSSIA-EO14024). Similarity to
#    screened name 'HERMEUS CORP': 0.92. Name match only ..."
_OFAC_MATCH = re.compile(r"entry\s+\S+:\s*(?P<listed>.+?)\s*\(program.*?"
                         r"Similarity to screened name '(?P<screened>[^']+)'", re.S)


# And since: "Matched contractor name 'AXIOM TECHNOLOGIES LLC' to 'LLC AXIOM'
# — the same distinctive name." with "Listed addresses: ..., Moscow, RU".
_LIST_MATCH = re.compile(r"Matched \w+ name '(?P<screened>.+?)' to '(?P<listed>.+?)' \S+ "
                         r"(?:the same|a close|one distinctive)")
_LISTED_AT = re.compile(r"^Listed addresses: (?P<addresses>.*)$", re.M)


def _ofac_names(evidence: str) -> tuple[str, str] | None:
    m = _OFAC_MATCH.search(evidence or "")
    return (m["screened"], m["listed"]) if m else None


def _abroad(payload: dict | None) -> bool:
    """Whether the finding's awards place the contractor outside the United
    States — engine._foreign_contractor, from what the finding kept."""
    countries = ((payload or {}).get("entity") or {}).get("countries") or []
    return any(c and str(c).strip().upper() not in ("USA", "US", "UNITED STATES")
               for c in countries)


def retired(signal: dict, payload: dict | None = None) -> bool:
    """Whether the rules now would not raise this flag, as far as the flag
    and its finding (`payload`) can tell. When they cannot tell, it stands."""
    rule = signal.get("rule_id") or ""
    evidence = signal.get("evidence") or ""
    if rule == "STRUCT-FOREIGN-FUNDING-01":
        # The value FPDS recorded is the evidence: "X" then, "Foreign
        # funding: Foreign Funds FMS on <award>" now.
        return not engine.foreign_funds(evidence)
    if rule.startswith("SANCTION-") and signal.get("source") == "ofac":
        names = _ofac_names(evidence)
        if names is None:
            return False
        screened, listed = names
        return not screening_lists.compare(screening_lists.key_of(screened),
                                           screening_lists.key_of(listed))
    if rule.startswith("SANCTION-") and signal.get("source") == "screening_lists":
        m = _LIST_MATCH.search(evidence)
        if m is None or screening_lists.strength(screening_lists.key_of(m["screened"]),
                                                 screening_lists.key_of(m["listed"])) \
                != "single":
            return False
        at = _LISTED_AT.search(evidence)
        where = screening_lists.countries(at["addresses"]) if at else []
        in_us = bool(set(where) & screening_lists.US)
        # Raised now only with something beyond the name (engine.rule_sanctions_hit).
        return not (_abroad(payload) or in_us)
    return False


def rescore(payload: dict) -> dict | None:
    """The finding as the rules now leave it: the same dict if nothing in it
    is retired, a new one without what is if something stands, and None if
    nothing does."""
    signals = payload.get("signals") or []
    gone = [s for s in signals if retired(s, payload)]
    if not gone:
        return payload
    # What a retired list match's entry said goes with it: "Russia named in
    # ofac document" was the listed company's program, not the contractor's.
    entries = {s.get("document_key") for s in gone
               if s.get("document_key") and s.get("source") in engine.LIST_SOURCES}
    keep = [s for s in signals if s not in gone
            and not (s.get("document_key") in entries
                     and s.get("source") in engine.LIST_SOURCES)]
    if any(s.get("rule_id") == "COMPOUND-01" for s in keep):
        # Built from two flags, one of which may be gone: a matter for the
        # contractor's next screen, not for a guess from here.
        return payload
    if not keep:
        return None
    total, severity = engine.rate([(float(s.get("score") or 0), s.get("severity") or "info")
                                   for s in keep])
    old = engine.SEVERITY_ORDER.index(payload.get("severity") or "info")
    if engine.SEVERITY_ORDER.index(severity) > old:      # never raised by taking away
        severity = payload.get("severity") or "info"
    return {**payload, "signals": sorted(keep, key=lambda s: -float(s.get("score") or 0)),
            "total_score": total, "severity": severity,
            "rescored": {"version": RESCORE_VERSION,
                         "retired": sorted({s.get("rule_id") or "" for s in signals
                                            if s not in keep})}}


WITHDRAWN_NOTE = ("Withdrawn: the finding this was drafted from was made under earlier rules, "
                  "and the rules now do not raise {what}. Nothing was sent.")


def run(site, limit: int = 200) -> dict:
    """Check up to `limit` standing findings made under earlier rules, in
    every workspace, and record what the rules now make of each (Store
    .findings_to_rescore / .record_rescore). An undecided notice drawn from
    a flag taken out is withdrawn (Store.withdraw_notice), with the reason;
    what still stands of it can be raised again."""
    counts = {"checked": 0, "rated_again": 0, "no_longer_stand": 0, "notices_withdrawn": 0}
    for row in site.findings_to_rescore(RESCORE_VERSION, limit):
        counts["checked"] += 1
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            payload = None
        after = rescore(payload) if isinstance(payload, dict) else payload
        if after is payload:                 # nothing retired, or nothing to read
            site.mark_rescored(row["id"], RESCORE_VERSION)
            continue
        site.record_rescore(row["id"], RESCORE_VERSION, after)
        counts["no_longer_stand" if after is None else "rated_again"] += 1
        kept = {id(s) for s in (after or {}).get("signals", [])}
        gone = [s for s in payload.get("signals", []) if id(s) not in kept]
        ids = {s.get("signal_id") or signal_key(s.get("rule_id", ""), s.get("evidence", ""))
               for s in gone}
        what = ", ".join(sorted({_LABELS.get(s.get("rule_id") or "", "a flag in it")
                                 for s in gone}))
        for notice in site.pending_notices_from(row["tenant_id"], row["id"],
                                                row["entity_key"], payload.get("run_id", "")):
            try:
                covered = set(json.loads(notice.get("signal_ids") or "[]"))
            except ValueError:
                covered = set()
            if (not covered and after is None) or covered & ids:
                if site.withdraw_notice(row["tenant_id"], notice["notice_id"],
                                        WITHDRAWN_NOTE.format(what=what)):
                    counts["notices_withdrawn"] += 1
    return counts


_LABELS = {"STRUCT-FOREIGN-FUNDING-01": "its foreign-funding flag (FPDS's \"X\" is \"not "
                                        "applicable\")",
           "SANCTION-01": "its sanctions-list name match", "SANCTION-02": "its sanctions-list "
           "name match", "SANCTION-03": "its sanctions-list name match",
           "SANCTION-04": "its sanctions-list name match",
           "FOCI-MENTION-01": "the country named in the listed company's entry"}
