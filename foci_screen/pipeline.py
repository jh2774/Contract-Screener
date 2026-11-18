"""Orchestration: contracts -> entities -> evidence -> changes -> findings.

The pipeline is a plain synchronous function on purpose. Everything it needs is
injected (config, store, http), so the same code path serves the CLI today and
a FastAPI request handler or a queue worker later without modification.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlparse

from . import aliases
from . import financials as financials_mod
from . import people as people_mod
from . import people_sources as people_sources_mod
from . import policy as screening
from . import scopes as scopes_mod
from .connectors.alerts import AlertConnector
from .connectors.feeds import FeedConnector
from .connectors.fpds import FPDSConnector
from .connectors.registries import IAPDConnector, SAMConnector, USPTOConnector
from .connectors.sam_exclusions import SAMExclusionsConnector
from .connectors.screening_lists import ScreeningLists
from .connectors.sec_edgar import EdgarConnector, names_more_than
from .connectors.usaspending import USASpendingConnector, looks_like_an_individual
from .connectors.uspto_dataset import PatentAssignmentDataset
from .connectors.webwatch import WebWatchConnector
from .models import Change, Contract, ContractingOfficer, Document, Entity, Finding
from .risk import engine
from .store import Store

log = logging.getLogger("foci.pipeline")

# What a person's saved matches carry, for signed-in accounts (people.py,
# people_sources.py).
PERSON_MATCH_KEYS = ("listed", "fara", "offshore", "opensanctions", "same_name_only")

# Hosts as a reader knows them, for the notes on sources that did not answer.
SOURCE_NAMES = {
    "www.sec.gov": "SEC EDGAR", "data.sec.gov": "SEC EDGAR", "efts.sec.gov": "SEC EDGAR",
    "api.adviserinfo.sec.gov": "IAPD (SEC adviser search)",
    "reports.adviserinfo.sec.gov": "IAPD (Form ADV)",
    "api.usaspending.gov": "USAspending", "www.fpds.gov": "FPDS",
    "api.sam.gov": "SAM.gov", "sam.gov": "SAM.gov", "falextracts.s3.amazonaws.com": "SAM.gov",
    "data.trade.gov": "trade.gov (screening lists)",
    "www.treasury.gov": "Treasury (sanctions lists)",
    "sanctionslistservice.ofac.treas.gov": "Treasury (sanctions lists)",
    "api.uspto.gov": "USPTO", "assignment-api.uspto.gov": "USPTO",
    "efile.fara.gov": "FARA (Justice Department)",
    "offshoreleaks.icij.org": "ICIJ Offshore Leaks",
    "api.opensanctions.org": "OpenSanctions",
}


@dataclass
class ScreenOptions:
    # One of `agency` or `recipient` is required. Naming a recipient screens
    # that contractor wherever its awards come from, which is how a company
    # somebody already has in mind gets into the database at all.
    agency: str = ""
    recipient: str = ""
    sub_agency: str = ""
    months_back: int = 12
    max_awards: int = 25
    max_entities: int = 5
    keyword: str = ""
    include_idv: bool = False
    # Subcontractors to screen on top of the primes, newest subaward first.
    # Off by default: it is extra requests and a different evidence quality.
    max_subaward_entities: int = 0
    domains: dict[str, str] = field(default_factory=dict)   # entity name -> domain
    fetch_filing_bodies: bool = True
    min_severity: str = "low"
    skip_web: bool = False
    # The watchlist that started this run, if one did. Its policy, laid over
    # the tenant's, decides what is screened for and what raises a notice.
    watchlist_id: str = ""
    # A whole office or agency (scopes.py): every contractor its awards name,
    # read over successive runs and screened `max_entities` at a time.
    scope: str = ""
    # Seconds this run may take, so a run over a scope stops in time to finish
    # properly. 0: Screener.SCOPE_RUN_SECONDS.
    time_budget: int = 0
    # A run a person asked for ("Run now" on a watchlist). Over a scope it
    # screens again those screened longest ago, not only those due, and reads
    # the latest months of the award record again unless read in the last few
    # hours. A scheduled run screens only what is due.
    rescreen_now: bool = False


@dataclass
class ScreenResult:
    run_id: str
    options: ScreenOptions
    contracts: list[Contract] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    stats: dict = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


class Screener:
    def __init__(self, config, http, store: Store, browser=None) -> None:
        self.cfg = config
        self.http = http
        self.store = store
        self.usaspending = USASpendingConnector(http)
        self.fpds = FPDSConnector(http)
        self.edgar = EdgarConnector(http)
        self.iapd = IAPDConnector(http)
        # Treasury, Commerce and State's sanctions and export lists, in one.
        self.lists = ScreeningLists(http)
        self.exclusions = SAMExclusionsConnector(http, getattr(config, "cache_dir", ".cache"))
        # FARA, ICIJ's Offshore Leaks and OpenSanctions, for the company's people.
        self.people_sources = people_sources_mod.Sources(
            http, getattr(config, "cache_dir", ".cache"))
        self.uspto = USPTOConnector(http, config.uspto_api_key)
        self.patent_dataset = PatentAssignmentDataset(
            getattr(config, "patent_assignments_index", ""))
        self.sam = SAMConnector(http, config.sam_api_key)
        self.web = WebWatchConnector(http, browser=browser)
        # Shares the web connector rather than holding an HTTP client, so
        # robots.txt and crawl delay are enforced in one place for both.
        self.feeds = FeedConnector(self.web)
        # No network and no credentials: a folder of saved alert emails, which
        # is the only route that reaches the IR hosts refusing a crawler.
        self.alerts = AlertConnector(getattr(config, "alerts_dir", ""))

    # ------------------------------------------------------------------ run
    def run(self, opts: ScreenOptions, progress=lambda msg: None,
            run_id: str = "") -> ScreenResult:
        # A queued run already has its row — the API created it so it could
        # return an id before the work started. When it did, the caller owns the
        # run's lifecycle and this method must not close it out.
        owns_run = not run_id
        subject = opts.recipient or opts.agency or opts.scope
        # Each run reads its own policy: a Screener reused across runs must
        # not carry one watchlist's settings into the next.
        self._watchlist_id = opts.watchlist_id
        self._cached_policy = None
        if owns_run:
            run_id = self.store.start_run(subject, opts.__dict__)
        result = ScreenResult(run_id=run_id, options=opts)
        if opts.scope:
            return self._run_scope(opts, result, progress, run_id, owns_run)

        # --- step 1: contracts ------------------------------------------
        progress(f"Searching USAspending for {subject} awards "
                 f"(last {opts.months_back} months)...")
        contracts = self.usaspending.search_awards(
            opts.agency, months_back=opts.months_back, limit=opts.max_awards,
            sub_agency=opts.sub_agency, include_idv=opts.include_idv,
            keyword=opts.keyword, recipient=opts.recipient)
        if not contracts:
            # The two dead ends need different advice: a misspelled agency is
            # looked up against a list, a contractor with no awards in the
            # window is a fact about the window.
            result.notes.append(
                f"No awards returned for contractor '{opts.recipient}' in the last "
                f"{opts.months_back} months. Check the spelling as it appears on an "
                f"award, or widen the window."
                if opts.recipient else
                f"No awards returned for '{opts.agency}'. Check the agency name "
                f"against `foci-screen agencies`.")
            if owns_run:
                self.store.finish_run(run_id)
            return result
        progress(f"  {len(contracts)} award(s) found.")

        # --- group by contractor before enriching (saves duplicate calls) --
        by_entity: dict[str, list[Contract]] = {}
        for c in contracts:
            key = (c.recipient_uei or c.recipient_name).upper()
            by_entity.setdefault(key, []).append(c)

        ranked = sorted(by_entity.items(),
                        key=lambda kv: -sum(c.award_amount for c in kv[1]))
        if opts.recipient:
            ranked = named_recipients(opts.recipient, ranked, result.notes)
        selected = ranked[:opts.max_entities]
        progress(f"  screening top {len(selected)} contractor(s) by obligated value.")

        selected += self._subaward_entities(opts, by_entity, result, progress)

        for _key, ent_contracts in selected:
            name = ent_contracts[0].recipient_name
            progress(f"\n[{name}]")
            for c in ent_contracts[:4]:
                progress(f"  enriching {c.piid} (USAspending detail + FPDS)...")
                self.usaspending.enrich(c)
                self.fpds.enrich(c)
            if any(c.is_sole_proprietor for c in ent_contracts if not c.is_subaward):
                # The prime's own SAM registration, as FPDS records it, says
                # this awardee is a person trading under their own name. The
                # same reason subcontractors who are people are not screened
                # applies, and here it is a recorded fact, not a guess from
                # the name.
                progress("  skipped: registered as a sole proprietor (FPDS).")
                result.notes.append(
                    f"Did not screen {name}: its SAM registration, as FPDS records it "
                    f"on award {ent_contracts[0].piid or ent_contracts[0].award_id}, is "
                    f"a sole proprietorship. Screening a named individual, then "
                    f"writing to their contracting officer about them, is not "
                    f"something this tool does by default.")
                continue
            entity = self._build_entity(name, ent_contracts, opts)
            # Indexed for search regardless of whether a finding results — an
            # award with no risk signal is still the record that answers "what
            # else does this contracting officer hold?"
            record_changes: list[dict] = []
            for c in ent_contracts:
                record_changes += self.store.save_contract(c, run_id, entity.key())
            if record_changes:
                progress(f"  {len(record_changes)} change(s) to the award record "
                         f"since the last screen.")
            finding = self._screen_entity(entity, ent_contracts, run_id, opts,
                                          progress, record_changes)
            # Screened, finding or not: screening it again is a second look.
            self.store.mark_entity_screened(entity.key(), self._unread_of(entity.key()))
            if finding:
                # Saved here rather than after the loop. A screen takes minutes
                # and, where there is no queue, runs inside a web process that
                # can be restarted or spun down under it. Holding every finding
                # until the end meant an interruption threw away contractors
                # that had been screened completely — the awards were already
                # in the contracts table, so the run lost precisely the part
                # that took the work. Suppression is unaffected: it reads other
                # runs, never this one.
                self.store.save_finding(finding)
                result.findings.append(finding)
            result.contracts.extend(ent_contracts)

        result.findings.sort(key=lambda f: -f.total_score)
        result.stats = dict(self.http.stats)
        result.stats["entities_screened"] = len(selected)
        result.stats["awards_examined"] = len(contracts)

        result.notes.extend(self.coverage_notes())

        if owns_run:
            self.store.finish_run(run_id, stats=result.stats)
        return result

    # ---------------------------------------------------- a whole office
    # A run over a scope reads its awards for part of the time it has — a month
    # of an office at a time, from FPDS; an agency's largest awards, from
    # USAspending — and keeps every one, whoever it names. Then it screens the
    # scope's contractors in turn, those never screened first, for the rest.
    # What it does not reach, the next run does; the watch says it has a
    # backlog until nothing is left.
    SCOPE_RUN_SECONDS = 240
    INDEX_SHARE = 0.4
    SCREEN_MARGIN = 45          # no new contractor with less than this left
    REREAD_MONTHS = 4           # DoD publishes contract actions 90 days late,
    REREAD_DAYS = 7             # so recent months are read again weekly
    REREAD_NOW_HOURS = 12       # ...or, asked for by a person, if not read today
    RESCREEN_DAYS = 30
    AGENCY_PAGES = 20           # USAspending: an agency's 2,000 largest awards
    PAGES_PER_QUERY = 300       # a guard against a feed that never ends
    # A run screens as many contractors as fit its time — about 30 in four
    # minutes — up to this many, whatever its watch's `max_entities` says.
    SCOPE_SCREEN_CAP = 100

    def _run_scope(self, opts: ScreenOptions, result: ScreenResult, progress,
                   run_id: str, owns_run: bool) -> ScreenResult:
        scope = scopes_mod.parse(opts.scope)
        started = time.monotonic()
        budget = opts.time_budget or self.SCOPE_RUN_SECONDS
        index_until = started + budget * self.INDEX_SHARE
        stop_at = started + budget
        # Nothing is retried or started past the point where the run must stop
        # to finish properly: a source that hangs cannot take the run with it.
        if hasattr(self.http, "deadline"):
            self.http.deadline = stop_at - 10
        progress(f"Reading the awards of {scope.title()}...")
        if scope.source == "fpds":
            indexed, left = self._index_fpds(scope, opts, run_id, index_until, progress)
        else:
            indexed, left = self._index_usaspending(scope, opts, run_id, index_until,
                                                    progress)
        progress(f"  {indexed} award(s) read this run; {left} part(s) still to read.")

        stale = scopes_mod.rescreen_before(self.RESCREEN_DAYS)
        # "Run now" on a scope where every contractor is up to date used to
        # read nothing, screen nothing and say "0" (November 2026). Asked for
        # by a person, it screens again those screened longest ago — after
        # any that are due, which come first in the same order.
        pick_before = "9999-12-31T00:00:00Z" if opts.rescreen_now else stale
        screened = 0
        for row in self.store.scope_candidates(
                scope, pick_before, max(opts.max_entities, self.SCOPE_SCREEN_CAP)):
            if time.monotonic() > stop_at - self.SCREEN_MARGIN:
                break
            key = row["entity_key"]
            contracts = [contract_from_row(r)
                         for r in self.store.contracts_where("entity_key", key, 6)]
            if not contracts:
                continue
            name = contracts[0].recipient_name or key
            progress(f"\n[{name}]")
            if any(c.is_sole_proprietor for c in contracts):
                result.notes.append(
                    f"Did not screen {name}: its SAM registration, as FPDS records it, is "
                    f"a sole proprietorship — a person, whom this tool does not screen.")
                self.store.mark_entity_screened(key)
                continue
            entity = self._build_entity(name, contracts, opts)
            finding = self._screen_entity(entity, contracts, run_id, opts, progress, [])
            self.store.mark_entity_screened(key, self._unread_of(key))
            screened += 1
            if finding:
                self.store.save_finding(finding)
                result.findings.append(finding)
            result.contracts.extend(contracts)

        if hasattr(self.http, "deadline"):
            self.http.deadline = 0.0
        summary = self.store.scope_summary(scope)
        unscreened = max(0, summary["contractors"] - summary["screened"])
        # Screened, but before the rules last changed (or a month ago): due again.
        due = self.store.scope_due(scope, stale)
        result.findings.sort(key=lambda f: -f.total_score)
        result.stats = dict(self.http.stats)
        result.stats.update({
            "scope": scope.id, "awards_indexed": indexed, "parts_left": left,
            "contractors": summary["contractors"], "screened_total": summary["screened"],
            "entities_screened": screened, "unscreened": unscreened, "due": due,
            # More to do than one run did: the watch runs again today.
            "backlog": bool(left or unscreened or due)})
        result.stats["awards_examined"] = indexed       # what the screen's page shows
        backlog = bool(left or unscreened or due)
        result.notes.append(
            f"{scope.title()}: {summary['contractors']} contractor(s) found so far, "
            f"{summary['screened']} screened"
            + (f"; {unscreened} still to screen" if unscreened else "")
            + (f"; {left} part(s) of the award record still to read" if left else "")
            + (f"; {due - unscreened} to screen again under the current rules"
               if due > unscreened else "")
            + (". Each run screens dozens more." if backlog else
               f". All are up to date: each was screened in the last {self.RESCREEN_DAYS}"
               f" days, under the current rules."))
        result.notes.extend(self.coverage_notes())
        if owns_run:
            self.store.finish_run(run_id, stats=result.stats)
        return result

    def _reread_before(self, opts: ScreenOptions) -> str:
        """Recent months of the award record read before this are read again:
        a week ago, or, on a run a person asked for, a few hours ago."""
        age = (timedelta(hours=self.REREAD_NOW_HOURS) if opts.rescreen_now
               else timedelta(days=self.REREAD_DAYS))
        return (datetime.now(timezone.utc) - age).replace(
            microsecond=0, tzinfo=None).isoformat() + "Z"

    def _index_fpds(self, scope, opts: ScreenOptions, run_id: str, until: float,
                    progress) -> tuple[int, int]:
        """Read the scope's months from FPDS, newest first, a page at a time,
        from where the last run stopped. (awards read, parts left unread)."""
        months = scopes_mod.months_back(date.today(), opts.months_back)
        recent = set(months[:self.REREAD_MONTHS])
        reread_before = self._reread_before(opts)
        state = {(r["month"], r["query"]): r for r in self.store.scope_index_rows(scope.id)}
        queries = scope.fpds_queries()
        indexed, left = 0, 0
        for month in months:
            first, last = scopes_mod.month_range(month)
            for qi, query in enumerate(queries):
                row = state.get((month, qi))
                if row and row["done"]:
                    if month in recent and (row["fetched_at"] or "") < reread_before:
                        self.store.reopen_scope_index(scope.id, month, qi)
                        row = None
                    else:
                        continue
                if time.monotonic() >= until:
                    left += 1
                    continue
                start = row["next_start"] if row else 0
                pages = 0
                while True:
                    contracts, more, answered = self.fpds.search_page(
                        f"{query} SIGNED_DATE:[{first},{last}]", start)
                    if not answered:
                        left += 1           # FPDS did not answer: next run, same page
                        break
                    for c in contracts:
                        self.store.save_contract(c, run_id, (c.recipient_uei
                                                             or c.recipient_name).upper())
                    indexed += len(contracts)
                    start += self.fpds.PAGE
                    pages += 1
                    done = not more or pages >= self.PAGES_PER_QUERY
                    out_of_time = time.monotonic() >= until
                    self.store.save_scope_index(scope.id, month, qi, next_start=start,
                                                done=done, awards=len(contracts))
                    if done:
                        break
                    if out_of_time:
                        left += 1
                        break
                progress(f"  {month}: read to action {start}.")
        return indexed, left

    def _index_usaspending(self, scope, opts: ScreenOptions, run_id: str, until: float,
                           progress) -> tuple[int, int]:
        """An agency's largest awards in the window, 100 a page, up to
        AGENCY_PAGES; read again from the first page a week after finishing."""
        agency, sub = (scope.values + ("",))[:2]
        reread_before = self._reread_before(opts)
        rows = self.store.scope_index_rows(scope.id)
        row = rows[0] if rows else None
        if row and row["done"]:
            if (row["fetched_at"] or "") >= reread_before:
                return 0, 0
            self.store.reopen_scope_index(scope.id, "all", 0)
            row = None
        page = (row["next_start"] if row else 0) + 1
        indexed = 0
        while time.monotonic() < until:
            contracts, more = self.usaspending.search_awards_page(
                agency, sub_agency=sub, months_back=opts.months_back, page=page)
            for c in contracts:
                self.store.save_contract(c, run_id, (c.recipient_uei
                                                     or c.recipient_name).upper())
            indexed += len(contracts)
            done = not more or page >= self.AGENCY_PAGES
            self.store.save_scope_index(scope.id, "all", 0, next_start=page, done=done,
                                        awards=len(contracts))
            progress(f"  page {page}: {len(contracts)} award(s).")
            if done:
                return indexed, 0
            page += 1
        return indexed, 1

    def _subaward_entities(self, opts: ScreenOptions,
                           already: dict[str, list[Contract]],
                           result: ScreenResult,
                           progress) -> list[tuple[str, list[Contract]]]:
        """Subcontractors to screen alongside the primes.

        Ranked by recency rather than value. Subaward amounts are self-reported
        by the prime and are wrong often enough that sorting on them would put
        the worst data at the top — and the premise of screening subcontractors
        at all is that the interesting ones are small, which a dollar ranking
        hides.
        """
        if opts.max_subaward_entities <= 0:
            return []

        progress(f"\nSearching subawards under {opts.agency} primes...")
        subs = self.usaspending.search_subawards(
            opts.agency, months_back=opts.months_back,
            limit=max(opts.max_awards, opts.max_subaward_entities * 4),
            sub_agency=opts.sub_agency, keyword=opts.keyword)
        if not subs:
            progress("  no subawards returned.")
            return []

        grouped: dict[str, list[Contract]] = {}
        individuals: set[str] = set()       # by the name heuristic
        registered: set[str] = set()        # by their own SAM registration
        decided: dict[str, bool] = {}
        for c in subs:
            key = (c.recipient_uei or c.recipient_name).upper()
            if not key or key in already:      # already screened as a prime
                continue
            if key in grouped:
                grouped[key].append(c)
                continue
            if len(grouped) >= opts.max_subaward_entities or key in decided:
                continue
            # Sole proprietors appear in subaward reporting. Screening a named
            # person, and writing to their customer's contracting officer about
            # them, is not what this tool is for. A subcontractor that has held
            # a prime award has its own SAM registration on FPDS, which says so
            # outright; only without one does the name decide.
            reg = self.fpds.vendor_registration(c.recipient_uei)
            if reg and reg["sole_proprietor"] is not None:
                person = decided[key] = reg["sole_proprietor"]
                if person:
                    registered.add(c.recipient_name)
                    continue
            else:
                person = decided[key] = looks_like_an_individual(c.recipient_name)
                if person:
                    individuals.add(c.recipient_name)
                    continue
            grouped.setdefault(key, []).append(c)

        picked = list(grouped.items())[:opts.max_subaward_entities]
        progress(f"  {len(subs)} subaward(s); screening {len(picked)} "
                 f"subcontractor(s) not already covered.")
        if registered:
            progress(f"  {len(registered)} subawardee(s) skipped: registered as sole "
                     f"proprietors.")
            result.notes.append(
                f"Skipped {len(registered)} subawardee(s) registered as sole "
                f"proprietors, according to their own SAM registration as FPDS records "
                f"it: {', '.join(sorted(registered))}. Screening a named individual — "
                f"then writing to their customer's contracting officer about them — is "
                f"not something this tool does by default.")
        if individuals:
            progress(f"  {len(individuals)} subawardee(s) skipped as individuals.")
            result.notes.append(
                f"Skipped {len(individuals)} subawardee(s) whose recipient looks like a "
                f"person rather than a company: {', '.join(sorted(individuals))}. "
                f"Subaward reporting includes sole proprietors, and screening a named "
                f"individual — then writing to their customer's contracting officer "
                f"about them — is not something this tool does by default. These have "
                f"no FPDS record of their own to say either way, so the test is a "
                f"heuristic: a company with a two-word name and no 'Inc' can land "
                f"here, and they are listed above so that is visible rather than "
                f"silent.")
        if picked:
            result.notes.append(
                f"{len(picked)} subcontractor(s) screened. Subaward values are "
                f"self-reported by the prime through FSRS and are frequently wrong, "
                f"so they are not used for ranking and should not be quoted as "
                f"obligated amounts. Any notice about a subcontractor is addressed "
                f"to the contracting officer on the prime contract, who is the "
                f"official able to act on it.")
        return picked

    def coverage_notes(self) -> list[str]:
        """Say so when a website was not fully read.

        A silent gap reads as "nothing found on their website", which is a
        different claim entirely — and a site that asked not to be crawled has not
        thereby said it has nothing to disclose.
        """
        notes: list[str] = []
        exclusions = getattr(self, "exclusions", None)
        if exclusions is not None and exclusions.coverage_note():
            notes.append(exclusions.coverage_note())
        lists = getattr(self, "lists", None)
        if lists is not None and getattr(lists, "coverage", ""):
            notes.append(lists.coverage)
        notes.extend(self._source_notes())
        if self.web.skipped_js_hosts:
            hosts = ", ".join(sorted(self.web.skipped_js_hosts))
            notes.append(
                f"Could not read {hosts} — the page requires a browser and none "
                f"is installed. Install the 'browser' extra and run "
                f"`playwright install chromium` to cover investor-relations pages.")

        # Where the website is closed to us, say where else the same disclosure
        # tends to surface, rather than leaving a reviewer with only a gap.
        elsewhere = ("Material announcements usually also appear as SEC 8-K filings, "
                     "which this screen reads, and on the company's main newsroom.")

        # A host can refuse its pages and serve its feed in the same run —
        # ir.hii.com does — and reporting that host as unread describes the
        # opposite of what happened. Split the two so each says something true.
        read_by_feed = getattr(getattr(self, "feeds", None), "hosts_read", set())
        unreadable = sorted(self.web.unreadable_hosts - read_by_feed)
        pages_closed_feed_open = sorted(self.web.unreadable_hosts & read_by_feed)

        if unreadable:
            hosts = ", ".join(unreadable)
            notes.append(
                f"Could not read {hosts} — the site did not serve readable content to "
                f"this tool's browser, which identifies itself. Investor-relations "
                f"platforms behind bot management typically refuse automated clients, "
                f"and the tool does not disguise itself to get past that. {elsewhere}")

        if pages_closed_feed_open:
            hosts = ", ".join(pages_closed_feed_open)
            notes.append(
                f"Read the release feed on {hosts}, but not its pages — the site "
                f"refuses an identified client the HTML it serves a browser. The "
                f"releases are covered; anything published only as a page on that "
                f"host is not.")

        by_host: dict[str, dict[str, int]] = {}
        for url, reason in self.web.skipped_robots.items():
            # A subdomain that was only ever a guess and does not exist is not
            # reduced coverage. Reporting it as "did not read" would put a
            # wall of hosts nobody claimed existed into a run's notes, and
            # bury the refusals that do mean something.
            if reason == "host does not exist":
                continue
            host = urlparse(url).netloc.lower()
            reasons = by_host.setdefault(host, {})
            reasons[reason] = reasons.get(reason, 0) + 1
        for host, reasons in sorted(by_host.items()):
            detail = "; ".join(f"{n} page(s): {why}" for why, n in reasons.items())
            unreachable = any("unreachable" in why for why in reasons)
            notes.append(
                f"Did not read {host} ({detail}). "
                + (f"The host did not answer, so its crawling rules could not be "
                   f"read and are treated as a refusal. {elsewhere}" if unreachable
                   else "Coverage of that site is incomplete by the site's own "
                        "request — check it by hand if it matters."))
        return notes

    def _source_notes(self) -> list[str]:
        """One line per source that did not answer during the run: how often,
        the last error, and whether an older copy stood in. Silence here would
        read as "nothing found there"."""
        failures = getattr(getattr(self, "http", None), "failures", None) or {}
        notes = []
        for host, f in sorted(failures.items()):
            if not (f.get("count") or f.get("skipped")):
                continue
            label = SOURCE_NAMES.get(host, host)
            parts = []
            if f.get("count"):
                parts.append(f"{f['count']} failed attempt(s), the last: {f['last_error']}")
            if f.get("skipped"):
                parts.append(f"{f['skipped']} request(s) not tried after that")
            if f.get("stale"):
                parts.append(f"an older saved copy used {f['stale']} time(s)")
            notes.append(f"{label} did not always answer during this run ("
                         + "; ".join(parts) + "). Contractors screened while it was "
                         "down are marked on their pages as not fully checked.")
        return notes

    # -------------------------------------------------------------- entity
    def _build_entity(self, name: str, contracts: list[Contract],
                      opts: ScreenOptions) -> Entity:
        first = contracts[0]
        entity_key = (first.recipient_uei or name).upper().strip()
        cik, matched, note = self._identity(entity_key, name, first)
        domain = opts.domains.get(name) or opts.domains.get(name.upper(), "")
        countries = sorted({c.recipient_country for c in contracts if c.recipient_country}
                           | {c.country_of_incorporation for c in contracts
                              if c.country_of_incorporation})
        return Entity(
            name=name, uei=first.recipient_uei,
            cage=next((c.cage_code for c in contracts if c.cage_code), ""),
            parent_name=first.parent_recipient_name,
            parent_uei=first.parent_recipient_uei,
            cik=cik, aliases=[matched] if matched else [], sec_note=note,
            domains=[domain] if domain else [],
            countries=countries,
            contracts=[c.piid or c.award_id for c in contracts])

    def _resolve_identity(self, entity_key: str, name: str,
                          first: Contract) -> tuple[str, str]:
        cik, matched, _ = self._identity(entity_key, name, first)
        return cik, matched

    def _identity(self, entity_key: str, name: str,
                  first: Contract) -> tuple[str, str, str]:
        """(CIK, registrant's title, a note on whose filings these are when
        that is not plainly this contractor)."""
        """Which SEC registrant this contractor is, preferring a human answer.

        A wrong CIK is the failure this project has already made once: EDGAR
        full-text search is constrained by CIK, so a bad mapping does not
        return nothing, it returns another company's exhibits under this
        company's name. Name similarity alone is rerun every screen and can
        land differently as the ticker file changes, so the answer is stored
        and a reviewer's verdict outranks it.
        """
        link = self.store.get_entity_link(entity_key)
        if link and link["status"] == "confirmed":
            return link["cik"] or "", link["matched_title"] or "", ""
        if link and link["status"] == "rejected":
            # Someone looked and said this contractor is not that registrant.
            # Re-deciding it by similarity would reintroduce the misattribution
            # they just removed.
            return "", "", ""

        # The parent the award record names, then the awardee itself. The
        # parent can be out of date — Spire Global's awards still name the SPAC
        # it merged with — and giving up on it left the awardee's own name,
        # which matched, untried.
        names = list(dict.fromkeys(n for n in (first.parent_recipient_name, name) if n))
        cik, matched, score = "", "", 0.0
        for candidate in names:
            got = self.edgar.resolve_cik_scored(candidate)
            if got[0]:
                cik, matched, score = got
                break
            if got[2] >= score:
                matched, score = got[1], got[2]
        note = ""
        if not cik:
            cik, matched, score, note = self._parent_by_filings(names, matched, score)
        elif _plain(matched) != _plain(name):
            note = f"SEC filings read: those of {matched.rstrip('.')}."
        self.store.record_auto_link(
            entity_key, entity_name=name, uei=first.recipient_uei, cik=cik,
            matched_title=matched, confidence=score)
        return cik, matched if cik else "", note

    def _parent_by_filings(self, names: list[str], matched: str,
                           score: float) -> tuple[str, str, float, str]:
        """A subsidiary whose name is not close enough to its public parent's
        ("MOMENTUS SPACE LLC", "Momentus Inc."): a registrant with the same
        distinctive name that names the awardee in its own filings. Both, or
        nothing — a similar name alone is how the wrong company's exhibits get
        attached to a contractor."""
        like = getattr(self.edgar, "registrants_named_like", None)
        names_it = getattr(self.edgar, "names_subsidiary", None)
        if like is None or names_it is None:
            return "", matched, score, ""
        for candidate in names:
            for cik, title in like(candidate):
                # Every filing "Aeternum Health, Inc." makes names "Aeternum":
                # finding the awardee's name there ties the two only when that
                # name says more than the registrant's own.
                if not names_more_than(candidate, title):
                    continue
                evidence = names_it(cik, candidate)
                if evidence:
                    return (cik, title, score,
                            f"SEC filings read: those of {title}, its parent, which names "
                            f"{_plain(candidate).title()} in its {evidence}.")
        return "", matched, score, ""

    # ------------------------------------------------------------ evidence
    def _gather(self, entity: Entity, opts: ScreenOptions,
                progress, coverage: dict | None = None) -> list[Document]:
        """Every source's documents about this contractor. `coverage` is filled
        with what each source said: checked, not checked and why, or not fully
        checked because it did not answer. Each source is asked on its own: one
        that fails is recorded and the rest still run."""
        docs: list[Document] = []
        checked = coverage if coverage is not None else {}
        http = getattr(self, "http", None)

        def step(label: str, fn) -> list:
            marks = http.failure_marks() if hasattr(http, "failure_marks") else {}
            try:
                got = fn() or []
            except Exception as exc:        # noqa: BLE001 - the other sources still run
                log.warning("%s failed for %s: %s", label, entity.name, exc)
                progress(f"  {label}: failed ({type(exc).__name__}: {exc}); carrying on.")
                checked[label] = f"not checked: it failed ({type(exc).__name__})"
                return []
            failed = http.failed_hosts_since(marks) if hasattr(http, "failed_hosts_since") \
                else []
            if failed:
                checked[label] = ("not fully checked: "
                                  + ", ".join(SOURCE_NAMES.get(h, h) for h in failed)
                                  + " did not answer")
            else:
                checked.setdefault(label, "checked")
            return got

        owners: list[Document] = []
        if entity.cik:
            progress(f"  SEC EDGAR: CIK {entity.cik} ({', '.join(entity.aliases)})")

            def filings():
                found = self.edgar.recent_filings(entity.cik, limit=12)
                if opts.fetch_filing_bodies:
                    for f in found[:6]:
                        self.edgar.fetch_filing_text(f)
                return found
            docs.extend(step("SEC filings", filings))
            progress("  SEC EDGAR full-text search for IP security agreements...")
            docs.extend(step("SEC full-text search", lambda: self.edgar.full_text_search(
                entity.parent_name or entity.name, cik=entity.cik)))
            progress("  SEC ownership filings (Schedule 13D/13G)...")
            owners = step("SEC ownership filings (5% holders)",
                          lambda: self.edgar.ownership_filings(entity.cik))
            docs.extend(owners)
            # Individuals are not investment advisers; looking them up in IAPD
            # would only find firms that share their surname.
            firms = [o for o in owners if o.meta.get("person_type") != "IN"]
            progress(f"  IAPD: {len(firms)} holder(s) to look up...")
            for owner in firms:
                docs.extend(step("IAPD (holders that are advisers)",
                                 lambda owner=owner: self.iapd.find_adviser(
                                     owner.meta["holder"], percent=owner.meta.get("percent"),
                                     filing=f"{owner.doc_type} filed {owner.published}",
                                     filing_url=owner.url)))
        else:
            progress("  SEC EDGAR: no confident CIK match (skipping filings, full-text "
                     "search, ownership filings and IAPD)")
            checked["SEC filings"] = ("not checked: no SEC record was matched to this "
                                      "contractor — pick one on its page to add it")

        progress("  SAM.gov exclusions (debarment and suspension)...")
        docs.extend(step("SAM.gov exclusions", lambda: self.exclusions.screen(
            entity.name, uei=entity.uei, cage=entity.cage,
            parent_name=entity.parent_name, parent_uei=entity.parent_uei)))
        exclusions_note = getattr(self.exclusions, "coverage_note", lambda: "")()
        if exclusions_note and checked.get("SAM.gov exclusions") == "checked":
            checked["SAM.gov exclusions"] = f"not fully checked: {exclusions_note}"

        progress("  U.S. sanctions and export screening lists...")
        lists = self.lists

        def screen_names():
            found = list(lists.screen(entity.name))
            if entity.parent_name and entity.parent_name != entity.name:
                found += lists.screen(entity.parent_name, whose="parent")
            # The company's 5% holders, from their 13D/13G filings: a listed
            # investor is the case FOCI exists for.
            for holder in dict.fromkeys(o.meta.get("holder", "") for o in owners
                                        if o.meta.get("person_type") != "IN"):
                if holder:
                    found += lists.screen(holder, whose="holder")
            return found
        docs.extend(step("Sanctions and export lists", screen_names))
        if not getattr(lists, "available", True):
            checked["Sanctions and export lists"] = "not checked: no list could be downloaded"
        elif getattr(lists, "complete", True) is False:
            checked["Sanctions and export lists"] = ("Treasury's lists only: trade.gov's "
                                                     "combined list could not be downloaded")

        # The company's people, as its own Form D names them (people.py): read
        # from the Form D on record, once a person has confirmed which SEC
        # filer the contractor is — never on a name match.
        store = getattr(self, "store", None)
        ciks = store.confirmed_ciks([entity.key()]) if hasattr(store, "confirmed_ciks") else {}
        snapshot = store.formd_snapshot(next(iter(ciks))) if ciks else None
        if snapshot and snapshot.get("filings"):
            progress("  the company's people (its Form D)...")
            cik = next(iter(ciks))

            sources = getattr(self, "people_sources", None)

            def company_people():
                found = people_mod.ties(snapshot, lists)
                # FARA, Offshore Leaks and OpenSanctions (people_sources.py).
                if sources is not None:
                    sources.apply(found, store=store)
                # Kept for signed-in accounts, who see who matched and which
                # entry. A source that could not be read keeps what the last
                # screen found from it: an outage is not "no match".
                unread = set(sources.unread()) if sources is not None else set()
                if people_mod.index_for(lists) is None:
                    unread.add("listed")
                matches = {p["person_id"]: {key: p.get(key) or [] for key in PERSON_MATCH_KEYS}
                           | {"name": p["name"]}
                           for p in found if any(p.get(key) for key in PERSON_MATCH_KEYS)}
                if unread:
                    matches = people_sources_mod.carry_over(
                        matches, store.person_matches(entity.key()), unread)
                store.save_person_matches(entity.key(), matches)
                return people_mod.documents(snapshot, cik, found=found)
            label = "The company's people (Form D)"
            docs.extend(step(label, company_people))
            notes = []
            if people_mod.index_for(lists) is None:
                notes.append("names not checked against the U.S. lists' individuals, as "
                             "trade.gov's combined list could not be downloaded")
            notes += sources.coverage() if sources is not None else []
            if notes and checked.get(label, "checked") == "checked":
                checked[label] = (("not fully checked: " if sources is not None
                                   and sources.failed() else "checked, except: ")
                                  + "; ".join(notes))
        else:
            checked["The company's people (Form D)"] = (
                "not checked: no Form D on record" if ciks else
                "not checked: no SEC record confirmed for this contractor — pick one on its "
                "page to add its Form D")

        # How likely it is to need money soon (financials.py): its statements as
        # the SEC publishes them, or, for a private company, its Form D record.
        facts_cik = entity.cik or (next(iter(ciks)) if ciks else "")
        http = getattr(self, "http", None)
        if (facts_cik and http is not None) or snapshot:
            progress("  the company's finances...")

            def finances():
                facts = financials_mod.fetch(http, facts_cik) if facts_cik and http else None
                # A going-concern doubt in its own 10-Ks and 10-Qs of the last
                # year and a half: the full-text search, each hit then read.
                filings, report = [], {"answered": False}
                edgar = getattr(self, "edgar", None)
                if entity.cik and hasattr(edgar, "full_text_search"):
                    filings = edgar.full_text_search(
                        entity.name, cik=entity.cik,
                        queries=[financials_mod.GOING_CONCERN_QUERY],
                        forms=financials_mod.GOING_CONCERN_FORMS, limit=2,
                        since=financials_mod.going_concern_since(), report=report)
                result = financials_mod.outlook(facts, snapshot, facts_cik, filings=filings)
                # Only when EDGAR answered: the card then says none of its
                # filings doubts it; a search that failed says nothing.
                result["going_concern_checked"] = bool(report.get("answered"))
                if hasattr(store, "save_financials"):
                    store.save_financials(entity.key(), result)
                return financials_mod.documents(result, entity.key())
            docs.extend(step("The company's finances", finances))
        else:
            checked["The company's finances"] = (
                "not checked: no SEC record for this contractor, so no published financial "
                "statements or Form D")

        if self.uspto.available:
            progress("  USPTO assignment records...")
            docs.extend(step("USPTO patent liens", lambda: self.uspto.assignments(
                entity.parent_name or entity.name)))
        elif self.patent_dataset.available:
            # The research dataset is a snapshot. Saying where it stops is the
            # difference between "no liens" and "no liens recorded by then".
            through = self.patent_dataset.latest_recorded() or "its last release"
            progress(f"  USPTO Patent Assignment Dataset (recorded through {through}; "
                     f"liens recorded later are NOT checked)...")

            def liens():
                seen: set[str] = set()
                found = []
                for name in dict.fromkeys(filter(None, (entity.name, entity.parent_name))):
                    for doc in self.patent_dataset.security_interests(name):
                        if doc.key not in seen:
                            seen.add(doc.key)
                            found.append(doc)
                return found
            docs.extend(step("USPTO patent liens", liens))
            checked["USPTO patent liens"] = (f"checked up to {through}, the dataset's "
                                             f"last recording; later liens not seen")
        else:
            progress("  USPTO: skipped (no USPTO_API_KEY or imported Patent Assignment "
                     "Dataset — IP liens NOT checked)")
            checked["USPTO patent liens"] = ("not checked: the site has no USPTO key or "
                                             "imported patent dataset")

        if self.sam.available and entity.uei:
            progress("  SAM.gov entity registration...")
            docs.extend(step("SAM.gov registration",
                             lambda: [d for d in [self.sam.entity(entity.uei)] if d]))

        if entity.domains and not opts.skip_web:
            for domain in entity.domains:
                # The feed first. Where a company publishes one it is the
                # better source — one document per release rather than a page
                # whose navigation changes on its own — and it is offered
                # rather than worked around, which matters on hosts whose bot
                # management refuses an identified crawler.
                progress(f"  looking for a release feed on {domain}...")
                releases = step("Company website",
                                lambda d=domain: self.feeds.collect(d, company=entity.name))
                if releases:
                    kinds = ", ".join(sorted({d.meta.get("release_kind", "press")
                                              for d in releases}))
                    progress(f"    {len(releases)} release(s) via feed ({kinds}).")
                docs.extend(releases)

                progress(f"  crawling {domain} (IR / press / legal)...")
                docs.extend(step("Company website",
                                 lambda d=domain: self.web.collect(d, company=entity.name)))

        # Saved alert emails, which reach the hosts that refuse a crawler.
        # Keyed on the release URL like the feed items, so an announcement
        # that arrived both ways is one document, not two that each read new.
        if self.alerts.available() and not opts.skip_web:
            mailed = step("Saved release emails",
                          lambda: self.alerts.collect(entity.name, entity.domains))
            if mailed:
                progress(f"  {len(mailed)} release(s) from saved email alerts.")
            docs.extend(mailed)

        return [d for d in docs if d.text.strip()]

    # ------------------------------------------------------------ screening
    def _unread_of(self, key: str) -> list[str] | None:
        """What the screen just made of `key` could not read ([] for nothing),
        or None when no screen of it said."""
        last = getattr(self, "_last_unread", None)
        return last[1] if last and last[0] == key else None

    def _screen_entity(self, entity: Entity, contracts: list[Contract], run_id: str,
                       opts: ScreenOptions, progress,
                       record_changes: list[dict] | None = None) -> Finding | None:
        policy = self._policy()
        # Asked before this screen records anything for the contractor: its
        # filings are linked to it below.
        first_screen = not self.store.screened_before(entity.key())
        coverage: dict[str, str] = {}
        docs = self._gather(entity, opts, progress, coverage)
        # Releases of a kind this tenant does not read are dropped before they
        # are observed, so switching a kind off also stops it building a
        # history — rather than storing everything and hiding some of it.
        wanted = [d for d in docs if screening.wants_document(d, policy)]
        if len(wanted) != len(docs):
            progress(f"  {len(docs) - len(wanted)} release(s) of a kind not screened "
                     f"here left out.")
        docs = wanted
        progress(f"  {len(docs)} document(s) collected; diffing against store...")

        pairs: list[tuple[Document, Change | None]] = []
        changed = 0
        for doc in docs:
            change = self.store.observe(doc)
            self.store.link_document(entity.key(), doc)
            if change.kind in ("new", "modified"):
                changed += 1
            pairs.append((doc, change))
        progress(f"  {changed} new/changed since last screen.")

        signals = engine.evaluate_documents(pairs, entity, contracts)
        signals += engine.evaluate_contracts(contracts, entity)
        # The award record moving is evidence in its own right, and unlike a
        # document it cannot be re-read later: the previous value is gone from
        # the contracts row the moment it is written over.
        signals += engine.evaluate_contract_changes(
            record_changes or [], entity, contracts)

        # Tenant overrides, applied before anything compounds: a retired rule
        # must not be able to escalate something by pairing with another.
        settings = self.store.rule_settings()
        before = len(signals)
        signals = engine.apply_rule_settings(signals, settings)
        if before != len(signals):
            progress(f"  {before - len(signals)} signal(s) dropped by rule settings.")

        # Categories switched off go the same way and at the same point, for
        # the same reason. A compound signal can still form from two halves
        # that are both screened, even if its own label is a category that is
        # not — its evidence is exactly what was asked for.
        before = len(signals)
        signals = screening.filter_signals(signals, policy)
        if before != len(signals):
            progress(f"  {before - len(signals)} signal(s) in categories not "
                     f"screened here.")

        # A company this size borrows, buys, sells and works abroad as a
        # matter of course; those flags are kept but not rated (before any
        # compound forms from them).
        established = self._established(entity, contracts)
        if established:
            engine.as_established(signals, established)
            progress(f"  an established company ({established}): its routine flags "
                     f"are not rated.")

        # First time we see an entity everything looks "new"; that would mark a
        # baseline scan as urgent. Damp it unless the evidence is independently strong.
        # "First time" is the first screen, not the first finding: asked by
        # earlier findings, a contractor that had always screened clean was
        # on its first screen every time, and the filing that ended that —
        # the change the screen is for — was recorded as nothing new.
        if first_screen:
            engine.as_baseline(signals)

        finding = engine.build_finding(entity, contracts, signals, run_id=run_id)
        finding.coverage = coverage
        # Kept for the screen's record (`_unread_of`): a clean screen saves no
        # finding, and a portfolio says MINIMAL RISK only for one that read
        # every source.
        self._last_unread = (entity.key(), _unread(coverage))
        progress(f"  -> {finding.severity.upper()} (score {finding.total_score}, "
                 f"{len(finding.signals)} signals)")
        if finding.severity == "info" and _read_in_full(coverage):
            # Clean, with every source read: what this contractor was flagged
            # for before no longer stands. Until this, a clean screen saved
            # nothing, and the last flag stayed on the site as its latest —
            # 487 of them in November 2026, made under rules since corrected.
            # Not when a source failed: a screen that could not read the SEC
            # finds nothing in the SEC, which is not the same as clean.
            gone = self.store.supersede_findings(entity.key())
            if gone:
                progress(f"  {gone} earlier finding(s) no longer stand.")
                # Nor does a notice drafted from them and not yet decided:
                # left pending, it stayed in the queue to be approved and sent.
                if hasattr(self.store, "withdraw_pending_notices"):
                    withdrawn = self.store.withdraw_pending_notices(
                        entity.key(), CLEAN_SCREEN_NOTE)
                    if withdrawn:
                        progress(f"  {withdrawn} undecided notice(s) withdrawn.")

        order = ["info", "low", "medium", "high", "critical"]
        if order.index(finding.severity) < order.index(opts.min_severity):
            # A finding below the recording threshold is still kept if it
            # carries something this tenant has asked to always hear about —
            # a new legal disclosure scores nothing on purpose, and dropping it
            # here would make "always notify on legal disclosures" a setting
            # that can never fire.
            if not screening.carries_event(finding.signals, policy):
                return None
        return finding

    def _established(self, entity: Entity, contracts: list[Contract]) -> str:
        """Why this contractor is an established company, or "": a year's
        revenue of $1 billion or more in the statements its screen read (its
        own, or its parent's whose filings are read as its), or $1 billion or
        more in the federal awards read for it."""
        found = self.store.financials(entity.key()) if hasattr(self.store, "financials") \
            else None
        stmt = (found or {}).get("statements") or {}
        revenue = (stmt.get("figures") or {}).get("revenue")
        if stmt.get("source") == "xbrl" and not stmt.get("stale") and revenue \
                and revenue >= engine.ESTABLISHED_REVENUE:
            who = stmt.get("company") or "its parent"
            year = f" for the year to {stmt['year_end']}" if stmt.get("year_end") else ""
            return f"{who} reported {engine.billions(revenue)} in revenue{year}"
        awarded = sum(c.award_amount or 0 for c in contracts if not c.is_subaward)
        if awarded >= engine.ESTABLISHED_AWARDS:
            return f"it holds {engine.billions(awarded)} in the federal awards read for it"
        return ""

    def _policy(self) -> screening.ScreeningPolicy:
        """The policy this run screens under, read once per run: the tenant's,
        with the watchlist's own settings on top when a watchlist started it."""
        cached = getattr(self, "_cached_policy", None)
        if cached is None:
            cached = screening.policy_for(self.store,
                                          getattr(self, "_watchlist_id", ""))
            self._cached_policy = cached
        return cached


def named_recipients(typed: str, ranked: list[tuple[str, list[Contract]]],
                     notes: list[str]) -> list[tuple[str, list[Contract]]]:
    """Of the recipients USAspending found for a company named `typed`, those
    that are that company, best named first and, within that, largest first.

    USAspending's recipient search matches the words inside other words and
    under other names: "Apex" brought back CAPEX CONSTRUCTION LLC, and
    "Leidos" brought back Dynetics, ahead of awards to Leidos itself (November
    2026). A screen of a company is a screen of a company of that name; the
    rest are named in `notes`, with what would screen them. A UEI typed is
    the recipient it identifies."""
    want = typed.strip().upper()
    graded = []
    for key, contracts in ranked:
        first = contracts[0]
        how = (aliases.SAME_NAME if want and want == (first.recipient_uei or "").upper()
               else aliases.how_named(typed, first.recipient_name))
        graded.append((how, key, contracts))
    kept = sorted((g for g in graded if g[0] != aliases.NOT_NAMED), key=lambda g: g[0])
    others = [g[2][0] for g in graded if g[0] == aliases.NOT_NAMED]
    if others:
        listed = "; ".join(f"{c.recipient_name} (UEI {c.recipient_uei})" if c.recipient_uei
                           else c.recipient_name for c in others[:5])
        more = f", and {len(others) - 5} more" if len(others) > 5 else ""
        notes.append(
            (f"Not screened: USAspending's search for “{typed}” also found awards "
             if kept else
             f"Nothing screened: no recipient named “{typed}” was found. "
             f"USAspending's search for it found awards ")
            + f"to {listed}{more}, whose names are not “{typed}”. If one of them "
              f"is the company you mean, under another name or its parent's, screen it by "
              f"its UEI.")
    distinct = list(dict.fromkeys(" ".join(aliases.name_words(c[0].recipient_name))
                                  for _, _, c in kept))
    if kept and kept[0][0] != aliases.SAME_NAME and len(distinct) > 1:
        notes.append(
            f"“{typed}” is part of the name of {len(distinct)} different "
            f"companies here; those whose names begin with it were screened first, the "
            f"largest by award value first. To screen one in particular, give its full "
            f"name or its UEI.")
    return [(key, contracts) for _, key, contracts in kept]


def _plain(name: str) -> str:
    """A name with case, punctuation and legal form set aside, to tell whether
    a registrant's title is the awardee's own name."""
    from .connectors.screening_lists import tokens
    return " ".join(tokens(name))


# On an undecided notice whose finding no longer stands (Store
# .withdraw_pending_notices, and the scheduler's housekeeping in api/app.py).
CLEAN_SCREEN_NOTE = ("Withdrawn: the finding this was drafted from no longer stands. A later "
                     "screen of this contractor read every source and found nothing, or the "
                     "rules now do not raise it. Nothing was sent.")


def _unread(coverage: dict[str, str]) -> list[str]:
    """The sources a screen meant to read and could not: one failed, or did
    not answer (_gather's `coverage`). A source left out on purpose — no SEC
    record matched, a kind of release not read here — is not among them."""
    return [label for label, v in coverage.items()
            if v.startswith("not fully checked") or v.startswith("not checked: it failed")]


def _read_in_full(coverage: dict[str, str]) -> bool:
    """Whether a screen read every source it meant to (`_unread`)."""
    return not _unread(coverage)


def contract_from_row(row: dict) -> Contract:
    """A stored award (a `contracts` row) back as a Contract, for screening a
    contractor whose awards were read on an earlier run."""
    sole = {"yes": True, "no": False}.get(row.get("sole_proprietor") or "")
    return Contract(
        award_id=row.get("award_id") or row.get("contract_key") or "",
        piid=row.get("piid") or "",
        recipient_name=row.get("entity_name") or "",
        recipient_uei=row.get("recipient_uei") or "",
        awarding_agency=row.get("agency") or "",
        awarding_sub_agency=row.get("sub_agency") or "",
        award_amount=float(row.get("amount") or 0),
        start_date=row.get("start_date") or "",
        end_date=row.get("end_date") or "",
        description=row.get("description") or "",
        naics_description=row.get("naics_description") or "",
        psc_description=row.get("psc_description") or "",
        solicitation_id=row.get("solicitation_id") or "",
        contracting_office_id=row.get("office_id") or "",
        contracting_office_name=row.get("office_name") or "",
        recipient_country=row.get("recipient_country") or "",
        country_of_incorporation=row.get("country_of_incorporation") or "",
        foreign_owned_and_located=bool(row.get("foreign_owned")),
        foreign_funding=row.get("foreign_funding") or "",
        is_sole_proprietor=sole,
        officer=ContractingOfficer(
            name=row.get("ko_name") or "", email=row.get("ko_email") or "",
            source=row.get("ko_source") or "", confidence=row.get("ko_confidence") or "low",
            office_code=row.get("office_id") or ""),
        ip_clause_hits=list(row.get("ip_clauses") or []),
        source_url=row.get("source_url") or "",
        is_subaward=bool(row.get("is_subaward")),
        prime_award_id=row.get("prime_award_id") or "",
        prime_recipient_name=row.get("prime_recipient_name") or "",
    )
