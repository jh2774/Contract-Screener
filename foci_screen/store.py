"""Persistence and change detection, over SQLite or Postgres.

The screening value is in the *delta*: a company that has always been
Delaware-incorporated is uninteresting, one that filed an 8-K last week about a
BVI investor is not. Every document we fetch is hashed and stored, so a later
run can tell new prose from prose we already screened.

Two dialects, one schema. SQLite is the right answer for a single analyst on a
laptop; it is the wrong answer the moment there is a web process and a worker
process, or a host with an ephemeral disk — which describes every deployment.
Passing a `postgres://` DSN switches dialect. The SQL is written once with `?`
placeholders and rewritten for Postgres on the way out; no `?` appears inside a
string literal anywhere in this module, which is what makes that safe.

**Tenancy.** Runs, findings, notices and watchlists carry a `tenant_id`. Snapshots
deliberately do not: a document's SHA is a fact about the world, not about who
is watching, so ten tenants screening the same prime fetch its 10-K once between
them. That sharing is the main reason the store is worth centralising at all.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import logging
import secrets
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import aliases
from .models import Change, Document, Finding, signal_key, signal_ref
from .scopes import RULES_VERSION

# A contractor in a scope is due a screen (alias s: its entity_screens row):
# never screened, screened before a date, or under earlier rules. Takes the
# date, then the current rules version.
_DUE = ("(s.screened_at IS NULL OR s.screened_at < ? OR"
        " COALESCE(s.rules_version, 0) < ?)")

log = logging.getLogger("foci.store")

DEFAULT_TENANT = "default"

# {pk} and {json} are substituted per dialect.
SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id      TEXT PRIMARY KEY,
    tenant_id   TEXT NOT NULL DEFAULT 'default',
    status      TEXT NOT NULL DEFAULT 'complete',
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    agency      TEXT,
    params      TEXT,
    progress    TEXT,
    stats       TEXT,
    error       TEXT
);
CREATE TABLE IF NOT EXISTS snapshots (
    source        TEXT NOT NULL,
    document_key  TEXT NOT NULL,
    sha256        TEXT NOT NULL,
    url           TEXT,
    title         TEXT,
    text          TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    PRIMARY KEY (source, document_key)
);
CREATE TABLE IF NOT EXISTS snapshot_history (
    id           {pk},
    source       TEXT NOT NULL,
    document_key TEXT NOT NULL,
    sha256       TEXT NOT NULL,
    observed_at  TEXT NOT NULL
);
-- Content-addressed prior revisions. Keyed by hash, so a body is stored once no
-- matter how many documents or tenants arrive at it — a filing exhibit that
-- appears under two companies costs one row. Pruned by `prune_snapshot_bodies`.
CREATE TABLE IF NOT EXISTS snapshot_bodies (
    sha256     TEXT PRIMARY KEY,
    text       TEXT NOT NULL,
    created_at TEXT NOT NULL
);
-- Snapshots are global; which documents were gathered for which contractor is
-- not. This is the per-tenant index over them.
CREATE TABLE IF NOT EXISTS entity_documents (
    tenant_id    TEXT NOT NULL DEFAULT 'default',
    entity_key   TEXT NOT NULL,
    source       TEXT NOT NULL,
    document_key TEXT NOT NULL,
    title        TEXT,
    url          TEXT,
    doc_type     TEXT,
    last_seen_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, entity_key, source, document_key)
);
CREATE TABLE IF NOT EXISTS findings (
    id          {pk},
    run_id      TEXT NOT NULL,
    tenant_id   TEXT NOT NULL DEFAULT 'default',
    entity_key  TEXT NOT NULL,
    entity_name TEXT NOT NULL,
    severity    TEXT NOT NULL,
    score       REAL NOT NULL,
    payload     TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    -- The rules it was made under (scopes.RULES_VERSION); 0 for before they
    -- were recorded.
    rules_version INTEGER NOT NULL DEFAULT 0,
    -- When it stopped standing: the contractor screened clean since, or the
    -- rules now no longer raise anything in it (risk/rescore.py). Kept for the
    -- contractor's history; left out of everything that shows what stands.
    superseded_at TEXT,
    -- Checked against the rules now, by rescore.RESCORE_VERSION.
    rescored    INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS notifications (
    id          {pk},
    run_id      TEXT NOT NULL,
    tenant_id   TEXT NOT NULL DEFAULT 'default',
    entity_key  TEXT NOT NULL,
    recipient   TEXT NOT NULL,
    subject     TEXT NOT NULL,
    status      TEXT NOT NULL,
    detail      TEXT,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notices (
    notice_id   TEXT PRIMARY KEY,
    tenant_id   TEXT NOT NULL DEFAULT 'default',
    run_id      TEXT NOT NULL,
    finding_id  TEXT,
    entity_key  TEXT NOT NULL,
    entity_name TEXT NOT NULL,
    severity    TEXT NOT NULL,
    recipient   TEXT,
    officer_confidence TEXT,
    subject     TEXT NOT NULL,
    body_text   TEXT NOT NULL,
    original_body_text TEXT,
    status      TEXT NOT NULL,
    decided_by  TEXT,
    decided_at  TEXT,
    decision_note TEXT,
    created_at  TEXT NOT NULL,
    signal_ids  TEXT,
    trigger_reason TEXT,
    delivered_to TEXT,
    delivered_at TEXT,
    delivery_detail TEXT
);
-- The latest reading of each investment firm's Form ADV, and every change seen
-- between readings. Global, like document snapshots: a filing is a public
-- fact, and two tenants watching one firm should download it once.
-- Every time an approved notice was sent anywhere: to the contracting officer
-- (which also moves the notice on — see notices.delivered_to) or as a copy
-- to an address the reviewer chose. Who asked, where it went after any
-- redirect, by which route, and what happened.
CREATE TABLE IF NOT EXISTS notice_sends (
    send_id      TEXT PRIMARY KEY,
    tenant_id    TEXT NOT NULL DEFAULT 'default',
    notice_id    TEXT NOT NULL,
    role         TEXT NOT NULL,
    recipient    TEXT NOT NULL,
    via          TEXT,
    status       TEXT NOT NULL,
    detail       TEXT,
    sent_by      TEXT,
    sent_at      TEXT NOT NULL
);
-- Every time someone emailed a portfolio: who, to whom, and what happened.
CREATE TABLE IF NOT EXISTS portfolio_emails (
    email_id     TEXT PRIMARY KEY,
    tenant_id    TEXT NOT NULL DEFAULT 'default',
    sender       TEXT NOT NULL,
    portfolio_name TEXT NOT NULL,
    recipients   TEXT NOT NULL,
    status       TEXT NOT NULL,
    detail       TEXT,
    sent_at      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS adv_snapshots (
    crd          TEXT PRIMARY KEY,
    snapshot     TEXT NOT NULL,
    filing_date  TEXT,
    checked_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS adv_changes (
    change_id    TEXT PRIMARY KEY,
    crd          TEXT NOT NULL,
    kind         TEXT NOT NULL,
    payload      TEXT NOT NULL,
    detected_at  TEXT NOT NULL
);
-- The same for a company's own Form D fundraising notices, keyed by its SEC
-- number (CIK). Global for the same reason. Which contractor a CIK belongs to
-- is a per-tenant decision, and lives in entity_links.
CREATE TABLE IF NOT EXISTS formd_snapshots (
    cik          TEXT PRIMARY KEY,
    snapshot     TEXT NOT NULL,
    latest_filed TEXT,
    checked_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS formd_changes (
    change_id    TEXT PRIMARY KEY,
    cik          TEXT NOT NULL,
    kind         TEXT NOT NULL,
    payload      TEXT NOT NULL,
    detected_at  TEXT NOT NULL
);
-- Every Form D and D/A seen, by the filer's name: from EDGAR's daily index
-- (source 'daily') and from looking a name up (source 'lookup'). Global, and
-- kept for every filer rather than only the names being watched today, so
-- that a company added to a watch next month has its recent history already
-- here. `facts` is the parsed filing, filled in when someone has reason to
-- read it.
CREATE TABLE IF NOT EXISTS formd_index (
    accession    TEXT PRIMARY KEY,
    cik          TEXT NOT NULL,
    name         TEXT NOT NULL,
    form         TEXT NOT NULL,
    filed        TEXT NOT NULL,
    source       TEXT NOT NULL DEFAULT 'daily',
    facts        TEXT
);
-- Which days of the daily index have been read.
CREATE TABLE IF NOT EXISTS edgar_days (
    day          TEXT PRIMARY KEY,
    filings      INTEGER NOT NULL DEFAULT 0,
    processed_at TEXT NOT NULL
);
-- Entities found by name whose filings have not been listed yet. Global.
CREATE TABLE IF NOT EXISTS edgar_entities (
    cik          TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    found_at     TEXT NOT NULL,
    listed_at    TEXT
);
-- Per tenant: the words to match investment vehicles on for one contractor,
-- which vehicles a person has said are unrelated, and whether to alert.
-- `watching_since` is the line between history and news: only a filing made
-- on or after it is ever sent to anyone.
CREATE TABLE IF NOT EXISTS vehicle_watches (
    tenant_id    TEXT NOT NULL DEFAULT 'default',
    entity_key   TEXT NOT NULL,
    phrase       TEXT NOT NULL,
    watching     INTEGER NOT NULL DEFAULT 0,
    watching_since TEXT,
    unrelated    TEXT,
    looked_at    TEXT,
    more_exist   INTEGER NOT NULL DEFAULT 0,
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (tenant_id, entity_key)
);
-- Who is emailed about which companies. `companies` holds portfolio keys:
-- contractor UEIs or names, and CRD:<number> for investment firms.
CREATE TABLE IF NOT EXISTS alert_subscriptions (
    subscription_id TEXT PRIMARY KEY,
    tenant_id    TEXT NOT NULL DEFAULT 'default',
    name         TEXT NOT NULL,
    emails       TEXT NOT NULL,
    companies    TEXT NOT NULL,
    portfolio_key TEXT,
    active       INTEGER NOT NULL DEFAULT 1,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    last_run_at  TEXT
);
-- What each subscription has already been told, so every item goes out once.
CREATE TABLE IF NOT EXISTS alert_sent (
    subscription_id TEXT NOT NULL,
    item_id      TEXT NOT NULL,
    sent_at      TEXT NOT NULL,
    PRIMARY KEY (subscription_id, item_id)
);
-- Addresses the mail service reported as dead or complaining (notify/
-- bounces.py). Not tenant-scoped, like snapshots: that an address bounces is a
-- fact about the address, not about whose list it is on.
CREATE TABLE IF NOT EXISTS mail_suppressions (
    email        TEXT PRIMARY KEY,
    kind         TEXT NOT NULL,
    reason       TEXT,
    provider     TEXT,
    first_at     TEXT NOT NULL,
    last_at      TEXT NOT NULL,
    events       INTEGER NOT NULL DEFAULT 1
);
-- An organisation owns a workspace: its tenant_id is the tenant everything
-- screened, decided and set up by its people is kept under.
CREATE TABLE IF NOT EXISTS organisations (
    tenant_id    TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    -- 1 when someone made it for themselves by signing up, rather than the
    -- site's operator (a key, the command line) or an invitation into one of
    -- theirs. What such a workspace sends is held to people who asked for it.
    self_made    INTEGER NOT NULL DEFAULT 0
);
-- Sign-in accounts (accounts.py). Not tenant-scoped: an account is what
-- selects the tenant. Each belongs to exactly one organisation, and holds the
-- portfolio key that used to live only in one browser.
CREATE TABLE IF NOT EXISTS users (
    user_id      TEXT PRIMARY KEY,
    email        TEXT NOT NULL UNIQUE,
    -- What to call them: "Hello Jordan," in what the site emails. Optional.
    name         TEXT,
    password_hash TEXT NOT NULL,
    tenant_id    TEXT NOT NULL,
    role         TEXT NOT NULL DEFAULT 'owner',
    portfolio_key TEXT,
    -- Which of the account's portfolios (account_portfolios) is the open one.
    portfolio_id TEXT,
    created_at   TEXT NOT NULL,
    email_verified_at TEXT,
    last_login_at TEXT,
    failed_logins INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT
);
-- The links sent by email for an account: confirm an address, reset a
-- password, join an organisation. Stored by a hash, like sessions, so the
-- database never holds a usable link; each works once and expires.
CREATE TABLE IF NOT EXISTS account_tokens (
    token_hash   TEXT PRIMARY KEY,
    purpose      TEXT NOT NULL,
    email        TEXT NOT NULL,
    user_id      TEXT,
    tenant_id    TEXT,
    role         TEXT,
    invited_by   TEXT,
    created_at   TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    used_at      TEXT
);
-- Every portfolio an account keeps. `users.portfolio_key` is the one open;
-- this is the list it is chosen from, so a person can watch several — one per
-- client, say — and each opens on any computer they sign in from.
CREATE TABLE IF NOT EXISTS account_portfolios (
    portfolio_id TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL,
    name         TEXT NOT NULL,
    portfolio_key TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
-- How far a watch on a scope (scopes.py) has read its awards: per month for an
-- office, read from FPDS a page at a time; one row ("all") for an agency read
-- from USAspending. `next_start` is where the next run picks up; `done` once
-- the whole of it is read, and `fetched_at` says when, so a recent month can be
-- read again for the awards DoD publishes 90 days late.
CREATE TABLE IF NOT EXISTS scope_index (
    tenant_id    TEXT NOT NULL,
    scope        TEXT NOT NULL,
    month        TEXT NOT NULL,
    query        INTEGER NOT NULL DEFAULT 0,
    next_start   INTEGER NOT NULL DEFAULT 0,
    done         INTEGER NOT NULL DEFAULT 0,
    awards       INTEGER NOT NULL DEFAULT 0,
    fetched_at   TEXT,
    PRIMARY KEY (tenant_id, scope, month, query)
);
-- When each scheduled job last called the site, what it was told, and when
-- it last got work done. A site with no scheduler of its own (Vercel) relies
-- on outside ones — GitHub Actions, Vercel's cron — and this is how it knows
-- they are still calling. Site-wide: the jobs cover every workspace.
CREATE TABLE IF NOT EXISTS job_calls (
    job        TEXT PRIMARY KEY,
    asked_at   TEXT NOT NULL,
    status     TEXT,
    worked_at  TEXT
);
-- How often visitors without an account have asked for costly work — screens,
-- and lookups that call outside services — by the hour and the day
-- (api/limits.py). A visitor is a hash of their address, never the address;
-- "*" is every such visitor together. Rows two days old are pruned as new
-- ones are written. Site-wide.
-- What the last screen found for each person a contractor's Form D names
-- (people.py): list entries with the same name and country, and those with
-- the same name only. Shown to signed-in accounts alone. Replaced at each
-- screen; a person is their people.person_id, the name is in the payload.
CREATE TABLE IF NOT EXISTS person_matches (
    tenant_id  TEXT NOT NULL,
    entity_key TEXT NOT NULL,
    person_id  TEXT NOT NULL,
    payload    TEXT NOT NULL,
    screened_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, entity_key, person_id)
);
-- Data the site loads for itself once a day and every screen reads, one row a
-- kind: OpenSanctions' people, filtered from its bulk files (people_sources.py).
-- In the database, not a cache file, so every instance shares one copy.
CREATE TABLE IF NOT EXISTS reference_data (
    kind       TEXT PRIMARY KEY,
    version    TEXT,
    payload    TEXT,
    built_at   TEXT,
    tried_at   TEXT,
    note       TEXT
);
-- The last screen's reading of a contractor's finances (financials.py): the
-- figures and ratios from its statements, or its Form D record, and what they
-- suggest about a need for money. Public figures, shown on its page.
CREATE TABLE IF NOT EXISTS entity_financials (
    tenant_id  TEXT NOT NULL,
    entity_key TEXT NOT NULL,
    payload    TEXT NOT NULL,
    computed_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, entity_key)
);
CREATE TABLE IF NOT EXISTS rate_counts (
    bucket     TEXT NOT NULL,
    visitor    TEXT NOT NULL,
    period     TEXT NOT NULL,
    n          INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (bucket, visitor, period)
);
-- When each contractor was last screened in full, finding or not. A watch on
-- a whole office screens dozens each run, those never screened first, then the
-- longest ago. `unread`: the sources that screen meant to read and could not,
-- as a JSON list ("[]", every one read); NULL for a screen recorded before
-- November 2026, or none made (a sole proprietor is not screened).
CREATE TABLE IF NOT EXISTS entity_screens (
    tenant_id    TEXT NOT NULL,
    entity_key   TEXT NOT NULL,
    screened_at  TEXT NOT NULL,
    rules_version INTEGER NOT NULL DEFAULT 0,
    unread       TEXT,
    PRIMARY KEY (tenant_id, entity_key)
);
-- What each account has searched for, opened and screened, newest first: the
-- signed-in dashboard is this, not everything ever screened. Seen by that
-- account only, and trimmed to the most recent few of each kind.
CREATE TABLE IF NOT EXISTS account_activity (
    user_id      TEXT NOT NULL,
    kind         TEXT NOT NULL,     -- search | company | screen
    target       TEXT NOT NULL,     -- the query, the contractor's key, the run id
    label        TEXT NOT NULL,
    at           TEXT NOT NULL,
    PRIMARY KEY (user_id, kind, target)
);
-- Signed-in sessions, by a hash of the cookie's token, never the token.
CREATE TABLE IF NOT EXISTS user_sessions (
    token_hash   TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    expires_at   TEXT NOT NULL
);
-- Every email composed, sent or not, with exactly what it said.
CREATE TABLE IF NOT EXISTS alert_deliveries (
    delivery_id  TEXT PRIMARY KEY,
    tenant_id    TEXT NOT NULL DEFAULT 'default',
    subscription_id TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    recipients   TEXT NOT NULL,
    subject      TEXT NOT NULL,
    body_text    TEXT NOT NULL,
    item_count   INTEGER NOT NULL DEFAULT 0,
    status       TEXT NOT NULL,
    detail       TEXT
);
-- One row per address on an alert list: whether it has agreed to be emailed
-- — pending (asked, not yet answered), confirmed, or unsubscribed — and the
-- token behind the links its emails carry, which is all that confirming or
-- unsubscribing takes. An address with no row was put on its list before
-- this existed, by someone holding a key, and is taken as confirmed. A row
-- outlives the address's removal from the list on purpose: someone who
-- unsubscribed is not quietly put back by whoever next saves the list.
CREATE TABLE IF NOT EXISTS alert_recipients (
    subscription_id TEXT NOT NULL,
    email        TEXT NOT NULL,
    tenant_id    TEXT NOT NULL DEFAULT 'default',
    token        TEXT NOT NULL,
    status       TEXT NOT NULL,
    added_at     TEXT NOT NULL,
    asked_at     TEXT,
    answered_at  TEXT,
    -- Whether unsubscribing is what took the address off the list. Only then
    -- does "undo" put it back: someone the list's owner removed must not be
    -- able to re-add themselves through an old email's link.
    restorable   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (subscription_id, email)
);
-- One row per tenant: what it screens for and what raises a notice. JSON
-- rather than columns because the shape will grow, and every read wants the
-- whole thing at once.
CREATE TABLE IF NOT EXISTS screening_policy (
    tenant_id   TEXT PRIMARY KEY,
    policy      TEXT NOT NULL,
    updated_by  TEXT,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS contracts (
    id            {pk},
    tenant_id     TEXT NOT NULL DEFAULT 'default',
    contract_key  TEXT NOT NULL,
    run_id        TEXT NOT NULL,
    piid          TEXT,
    award_id      TEXT,
    entity_key    TEXT NOT NULL,
    entity_name   TEXT NOT NULL,
    agency        TEXT,
    sub_agency    TEXT,
    amount        REAL DEFAULT 0,
    start_date    TEXT,
    end_date      TEXT,
    naics_description TEXT,
    psc_description   TEXT,
    description   TEXT,
    solicitation_id TEXT,
    recipient_uei TEXT,
    recipient_country TEXT,
    country_of_incorporation TEXT,
    foreign_owned INTEGER DEFAULT 0,
    foreign_funding TEXT,
    ko_name       TEXT,
    ko_email      TEXT,
    ko_source     TEXT,
    ko_confidence TEXT,
    ip_clauses    TEXT,
    source_url    TEXT,
    is_subaward   INTEGER DEFAULT 0,
    prime_award_id TEXT,
    prime_recipient_name TEXT,
    -- The contracting office that made the award (FPDS), and its name: what a
    -- watch on a whole office matches (scopes.py).
    office_id     TEXT,
    office_name   TEXT,
    -- From the vendor's SAM registration as FPDS carries it: yes, no, or blank
    -- for unknown. A sole proprietor is a person, and is not screened.
    sole_proprietor TEXT,
    updated_at    TEXT NOT NULL,
    UNIQUE (tenant_id, contract_key)
);
-- What changed about an award between one screen and the next. The contracts
-- row holds the present state; this holds the transition, which is the part a
-- reviewer needs to see. An award moving to a different UEI is a novation, and
-- a contractor's incorporation country moving is the most direct structural
-- FOCI signal in the record — neither is visible from the current value alone.
CREATE TABLE IF NOT EXISTS contract_changes (
    id            {pk},
    tenant_id     TEXT NOT NULL DEFAULT 'default',
    contract_key  TEXT NOT NULL,
    entity_key    TEXT NOT NULL,
    run_id        TEXT NOT NULL,
    field         TEXT NOT NULL,
    old_value     TEXT,
    new_value     TEXT,
    observed_at   TEXT NOT NULL
);
-- One reviewer's verdict on one signal. The only labelled data the tool ever
-- gets: without it, "is this rule earning its place?" is unanswerable and
-- weight tuning is guesswork.
CREATE TABLE IF NOT EXISTS dispositions (
    tenant_id   TEXT NOT NULL DEFAULT 'default',
    signal_id   TEXT NOT NULL,
    entity_key  TEXT NOT NULL,
    rule_id     TEXT NOT NULL,
    category    TEXT,
    severity    TEXT,
    verdict     TEXT NOT NULL,
    note        TEXT,
    decided_by  TEXT,
    decided_at  TEXT NOT NULL,
    run_id      TEXT,
    PRIMARY KEY (tenant_id, signal_id, entity_key)
);
-- Which SEC registrant (and eventually which CAGE, which CRD) a contractor is.
-- Name matching across USAspending, SEC, IAPD and USPTO is the weakest link in
-- the chain, and a wrong CIK does not fail loudly: it attributes another
-- company's filings with full confidence. Resolutions are therefore remembered
-- rather than recomputed each run, and a human verdict outranks the matcher
-- permanently in both directions.
CREATE TABLE IF NOT EXISTS entity_links (
    tenant_id     TEXT NOT NULL DEFAULT 'default',
    entity_key    TEXT NOT NULL,
    entity_name   TEXT,
    uei           TEXT,
    cik           TEXT,
    matched_title TEXT,
    confidence    REAL,
    status        TEXT NOT NULL DEFAULT 'auto',   -- auto | confirmed | rejected
    source        TEXT,
    note          TEXT,
    decided_by    TEXT,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (tenant_id, entity_key)
);
-- Per-tenant rule configuration. The weights in risk/engine.py are defaults,
-- not law; an analyst who can see from the precision report that a rule does
-- not earn its place should be able to retire it without a deploy.
CREATE TABLE IF NOT EXISTS rule_settings (
    tenant_id  TEXT NOT NULL DEFAULT 'default',
    rule_id    TEXT NOT NULL,
    enabled    INTEGER NOT NULL DEFAULT 1,
    weight     REAL NOT NULL DEFAULT 1.0,
    note       TEXT,
    decided_by TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, rule_id)
);
CREATE TABLE IF NOT EXISTS watchlists (
    watchlist_id TEXT PRIMARY KEY,
    tenant_id    TEXT NOT NULL DEFAULT 'default',
    name         TEXT NOT NULL,
    params       TEXT NOT NULL,
    active       INTEGER NOT NULL DEFAULT 1,
    last_run_at  TEXT,
    last_run_id  TEXT,
    -- A watch on a whole office with work still to do: months of awards not
    -- yet read, or contractors not yet screened. It may run again the same
    -- day, up to a daily number of runs, until it has caught up.
    backlog      INTEGER NOT NULL DEFAULT 0,
    runs_day     TEXT,
    runs_today   INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL,
    -- Only the screening-policy settings this watchlist changes, as JSON.
    -- Everything else follows the tenant's policy. NULL: follows it entirely.
    policy       TEXT
);
"""

INDEXES = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_alert_recipients_token ON alert_recipients(token);
CREATE INDEX IF NOT EXISTS idx_account_portfolios_user ON account_portfolios(user_id);
CREATE INDEX IF NOT EXISTS idx_notice_sends ON notice_sends(tenant_id, notice_id);
CREATE INDEX IF NOT EXISTS idx_portfolio_emails_sender ON portfolio_emails(sender, sent_at);
CREATE INDEX IF NOT EXISTS idx_findings_entity ON findings(entity_key);
CREATE INDEX IF NOT EXISTS idx_findings_run ON findings(run_id);
CREATE INDEX IF NOT EXISTS idx_findings_tenant ON findings(tenant_id, id);
CREATE INDEX IF NOT EXISTS idx_hist_doc ON snapshot_history(source, document_key);
CREATE INDEX IF NOT EXISTS idx_notices_tenant ON notices(tenant_id, status);
CREATE INDEX IF NOT EXISTS idx_runs_tenant ON runs(tenant_id, started_at);
CREATE INDEX IF NOT EXISTS idx_contracts_entity ON contracts(tenant_id, entity_key);
CREATE INDEX IF NOT EXISTS idx_contracts_ko ON contracts(tenant_id, ko_email);
CREATE INDEX IF NOT EXISTS idx_contracts_agency ON contracts(tenant_id, agency);
CREATE INDEX IF NOT EXISTS idx_contracts_office ON contracts(tenant_id, office_id);
CREATE INDEX IF NOT EXISTS idx_entdocs ON entity_documents(tenant_id, entity_key);
CREATE INDEX IF NOT EXISTS idx_disp_rule ON dispositions(tenant_id, rule_id);
CREATE INDEX IF NOT EXISTS idx_disp_entity ON dispositions(tenant_id, entity_key);
CREATE INDEX IF NOT EXISTS idx_cchanges ON contract_changes(tenant_id, entity_key);
CREATE INDEX IF NOT EXISTS idx_cchanges_run ON contract_changes(tenant_id, run_id);
CREATE INDEX IF NOT EXISTS idx_cchanges_old ON contract_changes(tenant_id, field, old_value);
CREATE INDEX IF NOT EXISTS idx_formd_index_cik ON formd_index(cik);
CREATE INDEX IF NOT EXISTS idx_formd_index_filed ON formd_index(filed);
"""

# Columns added after the first single-user release. `CREATE TABLE IF NOT
# EXISTS` does nothing to a table that already exists, so an existing database
# would keep its old shape and then fail on the first index over a new column.
# Applied only where the column is genuinely absent.
COLUMN_ADDITIONS = [
    ("entity_screens", "rules_version", "INTEGER NOT NULL DEFAULT 0"),
    ("entity_screens", "unread", "TEXT"),
    ("watchlists", "policy", "TEXT"),
    ("runs", "tenant_id", "TEXT NOT NULL DEFAULT 'default'"),
    ("runs", "status", "TEXT NOT NULL DEFAULT 'complete'"),
    ("runs", "progress", "TEXT"),
    ("runs", "stats", "TEXT"),
    ("runs", "error", "TEXT"),
    ("findings", "tenant_id", "TEXT NOT NULL DEFAULT 'default'"),
    ("notifications", "tenant_id", "TEXT NOT NULL DEFAULT 'default'"),
    ("notices", "original_body_text", "TEXT"),
    # Which evidence a notice covered, and why it was raised. Without the
    # first, a notice has no memory: the same finding queues the same draft on
    # every run. Without the second, a reviewer cannot tell a policy decision
    # from a threshold.
    ("notices", "signal_ids", "TEXT"),
    ("notices", "trigger_reason", "TEXT"),
    # Where an approved notice actually went, and what became of it. Approval
    # and delivery are separate events: a notice can be approved while delivery
    # is switched off, and the record has to say which one happened.
    ("notices", "delivered_to", "TEXT"),
    ("notices", "delivered_at", "TEXT"),
    ("notices", "delivery_detail", "TEXT"),
    ("contracts", "is_subaward", "INTEGER DEFAULT 0"),
    ("contracts", "prime_award_id", "TEXT"),
    ("contracts", "prime_recipient_name", "TEXT"),
    ("alert_recipients", "restorable", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "portfolio_id", "TEXT"),
    ("organisations", "self_made", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "name", "TEXT"),
    ("contracts", "office_id", "TEXT"),
    ("contracts", "office_name", "TEXT"),
    ("contracts", "sole_proprietor", "TEXT"),
    ("watchlists", "backlog", "INTEGER NOT NULL DEFAULT 0"),
    ("watchlists", "runs_day", "TEXT"),
    ("watchlists", "runs_today", "INTEGER NOT NULL DEFAULT 0"),
    ("findings", "rules_version", "INTEGER NOT NULL DEFAULT 0"),
    ("findings", "superseded_at", "TEXT"),
    ("findings", "rescored", "INTEGER NOT NULL DEFAULT 0"),
]


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0, tzinfo=None).isoformat() + "Z"


def _is_postgres(dsn: str) -> bool:
    return dsn.startswith("postgres://") or dsn.startswith("postgresql://")


DRIVER_MISSING = (
    "DATABASE_URL points at Postgres but the psycopg driver is not installed. "
    "Install the extra — pip install \".[api,queue,postgres]\" — and redeploy. "
    "Without it the service starts and then fails every request that touches "
    "the database."
)


def postgres_driver_available() -> bool:
    """Whether a Postgres DSN can actually be opened.

    Worth asking before anything tries: a build command that installed the
    package without the `postgres` extra produces a service that boots, serves
    the web UI, and then 500s on the first query.
    """
    try:
        import psycopg  # noqa: F401
    except ImportError:
        return False
    return True


# SQLite has no default LIKE escape character, so it has to be named in the
# statement. Postgres defaults to backslash and accepts the clause as written.
ESC = "ESCAPE '\\'"


# Columns an award carries that a partial upstream response may simply omit.
# Writing the blank over a known value loses data no later screen recovers, so
# the stored value stands until something replaces it with a real one. The cost
# is that a value genuinely cleared upstream persists here; for a screen, a
# stale country of incorporation is a far better failure than a missing one.
_KEEP_IF_BLANK = (
    "piid", "award_id", "entity_name", "agency", "sub_agency", "start_date",
    "end_date", "naics_description", "psc_description", "description",
    "solicitation_id", "recipient_uei", "recipient_country",
    "country_of_incorporation", "foreign_funding", "ko_name", "ko_email",
    "ko_source", "ko_confidence", "source_url", "prime_award_id",
    "prime_recipient_name", "office_id", "office_name", "sole_proprietor",
)
# Written unconditionally. `entity_key` is always supplied by the caller;
# `foreign_owned` and `is_subaward` are 0/1 with no "unknown" to protect, so a
# correction has to be able to clear them.
_ALWAYS_WRITE = ("run_id", "entity_key", "foreign_owned", "is_subaward",
                 "ip_clauses", "updated_at")


def _contract_update_clause() -> str:
    """The DO UPDATE SET list: every column except the row's identity."""
    parts = [f"{col}=excluded.{col}" for col in _ALWAYS_WRITE]
    parts += [f"{col}=COALESCE(NULLIF(excluded.{col}, ''), contracts.{col})"
              for col in _KEEP_IF_BLANK]
    # Zero here means the detail call did not return a figure; a real award of
    # nothing is rare, and silently zeroing one corrupts every total above it.
    parts.append("amount=COALESCE(NULLIF(excluded.amount, 0), contracts.amount)")
    return ", ".join(parts)


CONTRACT_UPDATE_CLAUSE = _contract_update_clause()


def _prefix(q: str) -> str:
    """A LIKE pattern anchored at the start, for ranking rather than filtering."""
    escaped = q.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}%"


def _like(q: str) -> str:
    r"""A LIKE pattern that matches `q` literally.

    `%` and `_` are wildcards, so an unescaped search term quietly means
    something other than what was typed. The backslash is escaped first, or it
    would escape the escapes. Pair every pattern with `ESC`.
    """
    escaped = q.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _schema_tables() -> list[str]:
    """Every table SCHEMA creates, by name."""
    import re
    return re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", SCHEMA)


def schema_fingerprint(pk: str) -> str:
    """What this code's schema is, in a few characters: it changes whenever a
    table, a column addition or an index here does."""
    text = SCHEMA.format(pk=pk) + INDEXES + repr(COLUMN_ADDITIONS)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _statements(ddl: str) -> list[str]:
    """Split DDL into statements, ignoring `--` comments.

    Splitting on `;` alone is not enough: a semicolon inside a comment —
    "Snapshots are global; which documents were gathered is not" — cuts the
    following CREATE TABLE in half, and the failure surfaces only on a fresh
    database. Comments are stripped first. No string literal in this schema
    contains `--`, which is what makes that safe.
    """
    stripped = "\n".join(line.split("--", 1)[0] for line in ddl.splitlines())
    return [s.strip() for s in stripped.split(";") if s.strip()]


def open_connection(dsn: str):
    """A raw connection to SQLite or Postgres, with rows addressable by name."""
    if _is_postgres(dsn):
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:      # say which extra, not "no module named"
            raise RuntimeError(DRIVER_MISSING) from exc

        from psycopg import sql

        from .dburl import schema_for

        # Render hands out postgres:// ; psycopg wants postgresql://
        url = dsn.replace("postgres://", "postgresql://", 1)
        for wait in (*POOL_FULL_WAITS, None):
            try:
                conn = psycopg.connect(url, row_factory=dict_row, autocommit=False)
                break
            except psycopg.OperationalError as exc:
                if wait is None or not _pool_full(exc):
                    raise
                log.warning("the database's pool is full; trying again in %.2fs", wait)
                time.sleep(wait)
        schema = schema_for(dsn)
        if schema:
            # Every table, index and query here is unqualified, so naming the
            # schema once per connection puts all of it there (see dburl).
            with conn.cursor() as cur:
                cur.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(
                    sql.Identifier(schema)))
                cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            conn.commit()
        return conn

    import sqlite3

    Path(dsn).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(dsn, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


class _Link:
    """One database connection and what goes with it: the lock every statement
    takes, how deep its holder is in a transaction, when it was last used, and
    how many Stores use it (Store.for_tenant)."""

    def __init__(self, conn) -> None:
        self.conn = conn
        self.lock = threading.RLock()
        self.depth = 0
        self.last_used = time.monotonic()
        self.users = 1


# A pooler that is full says so; wait a moment for a connection to come free
# rather than fail the request. Most requests take well under a second, so a
# burst of them — a page asks for several things at once — clears quickly.
POOL_FULL_WAITS = (0.25, 0.5, 1.0, 2.0)


def _pool_full(exc: Exception) -> bool:
    text = str(exc)
    return ("EMAXCONN" in text or "max clients reached" in text
            or "too many clients" in text or "remaining connection slots" in text)


def _connection_lost(exc: Exception) -> bool:
    """Whether an error means the connection itself is gone, not the statement."""
    try:
        import psycopg
    except ImportError:
        return False
    return isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError))


class Store:
    """Thread-safe over a single connection.

    One lock serialises every statement. At the scale this tool operates —
    an analyst team, a nightly batch — contention is irrelevant next to the
    minutes each screen spends waiting on government APIs, and a single
    connection removes a whole class of pool-exhaustion failure.

    One connection held for the life of the process has a cost of its own: it
    can be closed underneath it. A managed database restarts for maintenance,
    and a serverless host freezes the process between requests for long enough
    that the far end gives up on the socket. So a Postgres connection that has
    sat idle is checked before it is used and replaced if it has gone — see
    `_ensure_connection`. Without that the first request after a quiet spell
    fails, and so does every one after it until the process restarts.
    """

    # A connection used this recently is trusted without asking.
    IDLE_CHECK_SECONDS = 20

    def __init__(self, path: str = "foci_screen.db", tenant_id: str = DEFAULT_TENANT) -> None:
        self.path = path
        self.tenant_id = tenant_id or DEFAULT_TENANT
        self.is_postgres = _is_postgres(path)
        self._link = _Link(self._connect())
        self._migrate()

    def for_tenant(self, tenant_id: str) -> Store:
        """Another workspace's Store over this one's connection.

        A pooled database counts connections, not workspaces: Supabase's
        session pooler allows 15 in all, and a Store per workspace, each with
        its own connection, in each of the site's instances ran it out — every
        request that could not get one failed with a 500 (November 2026). The
        web app keeps one connection per process this way. The schema is not
        applied again; it is the same database."""
        with self._lock:
            other = object.__new__(Store)
            other.path, other.is_postgres = self.path, self.is_postgres
            other.tenant_id = tenant_id or DEFAULT_TENANT
            other._link = self._link
            self._link.users += 1
        return other

    # The connection and what goes with it live on the link, which Stores made
    # by `for_tenant` share. Read and written here as they always were.
    @property
    def _conn(self):
        return self._link.conn

    @_conn.setter
    def _conn(self, conn) -> None:
        self._link.conn = conn

    @property
    def _lock(self) -> threading.RLock:
        return self._link.lock

    @property
    def _depth(self) -> int:
        """Open `_tx` blocks held by the thread that has the lock."""
        return self._link.depth

    @_depth.setter
    def _depth(self, depth: int) -> None:
        self._link.depth = depth

    @property
    def _last_used(self) -> float:
        return self._link.last_used

    @_last_used.setter
    def _last_used(self, when: float) -> None:
        self._link.last_used = when

    # ------------------------------------------------------------- dialect
    def _connect(self):
        return open_connection(self.path)

    def _reconnect(self) -> None:
        log.warning("database connection was lost; reconnecting")
        try:
            self._conn.close()
        except Exception:       # noqa: BLE001 - it is already gone
            pass
        self._conn = self._connect()

    def _ensure_connection(self) -> None:
        """Make sure there is a live connection. Call with the lock held.

        Never inside an open transaction: replacing the connection there would
        silently drop the statements already made on it.
        """
        if not self.is_postgres or self._depth:
            return
        conn = self._conn
        lost = bool(getattr(conn, "closed", False) or getattr(conn, "broken", False))
        if not lost and time.monotonic() - self._last_used > self.IDLE_CHECK_SECONDS:
            try:
                conn.execute("SELECT 1")
                conn.commit()
            except Exception as exc:        # noqa: BLE001 - any failure here means gone
                log.info("idle database connection did not answer (%s)", type(exc).__name__)
                lost = True
        if lost:
            self._reconnect()
        self._last_used = time.monotonic()

    def _sql(self, sql: str) -> str:
        return sql.replace("?", "%s") if self.is_postgres else sql

    def _table_columns(self, cur, table: str) -> set[str]:
        """Existing column names, or empty if the table is absent."""
        if self.is_postgres:
            # In this connection's own schema: Supabase's other schemas hold
            # tables of their own, and a name shared with one of them would
            # otherwise answer for a table that is not there.
            cur.execute("SELECT column_name FROM information_schema.columns"
                        " WHERE table_name = %s AND table_schema = current_schema()",
                        (table,))
            return {r["column_name"] for r in cur.fetchall()}
        cur.execute(f"PRAGMA table_info({table})")
        return {r[1] for r in cur.fetchall()}

    def _migrate(self) -> None:
        """Bring the database up to this code's schema: create what is
        missing, add new columns, index.

        The schema applied is remembered as a fingerprint (`schema_version`,
        a table of its own outside SCHEMA, so `copy-db` neither copies nor
        counts it). When it matches, nothing is applied: on a hosted database
        each of the ~100 statements is a round trip, and every new instance
        of the site paid them before answering its first request."""
        pk = ("BIGSERIAL PRIMARY KEY" if self.is_postgres
              else "INTEGER PRIMARY KEY AUTOINCREMENT")
        mark = schema_fingerprint(pk)
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("CREATE TABLE IF NOT EXISTS schema_version (id INTEGER PRIMARY KEY,"
                        " fingerprint TEXT NOT NULL, applied_at TEXT NOT NULL)")
            cur.execute("SELECT fingerprint FROM schema_version WHERE id=1")
            row = cur.fetchone()
            if (row and (row["fingerprint"] if isinstance(row, dict) else row[0]) == mark
                    and self._tables_present(cur)):
                self._conn.commit()
                return

            for statement in _statements(SCHEMA.format(pk=pk)):
                cur.execute(statement)

            for table, column, ddl in COLUMN_ADDITIONS:
                columns = self._table_columns(cur, table)
                if columns and column not in columns:
                    log.info("migrating: adding %s.%s", table, column)
                    cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

            for statement in _statements(INDEXES):
                cur.execute(statement)

            self._backfill_bodies(cur)
            cur.execute(self._sql(
                "INSERT INTO schema_version (id, fingerprint, applied_at) VALUES (1, ?, ?)"
                " ON CONFLICT (id) DO UPDATE SET fingerprint=excluded.fingerprint,"
                " applied_at=excluded.applied_at"), (mark, _now()))
            self._conn.commit()

    def _tables_present(self, cur) -> bool:
        """Whether every table in SCHEMA is there, in one query: a fingerprint
        that matches says the schema was applied, not that nobody has dropped
        a table since (CI's live-Postgres tests drop them all between tests)."""
        names = _schema_tables()
        marks = ",".join("?" * len(names))
        if self.is_postgres:
            sql = ("SELECT COUNT(*) AS n FROM information_schema.tables WHERE"
                   f" table_schema = current_schema() AND table_name IN ({marks})")
        else:
            sql = ("SELECT COUNT(*) AS n FROM sqlite_master WHERE type='table'"
                   f" AND name IN ({marks})")
        cur.execute(self._sql(sql), tuple(names))
        row = cur.fetchone()
        return int(row["n"] if isinstance(row, dict) else row[0]) == len(names)

    def _backfill_bodies(self, cur) -> None:
        """Seed revision storage from the current snapshots on first upgrade.

        A database written before `snapshot_bodies` existed has plenty of
        history rows and no text to go with them. The *current* body is still
        on the snapshot row, though, so copying it across means the next change
        to each document is diffable — rather than every document needing to
        change twice before the feature works.
        """
        cur.execute("SELECT COUNT(*) AS n FROM snapshot_bodies")
        row = cur.fetchone()
        existing = (row["n"] if isinstance(row, dict) else row[0]) or 0
        if existing:
            return
        cur.execute(
            "INSERT INTO snapshot_bodies (sha256, text, created_at)"
            " SELECT sha256, text, last_seen_at FROM snapshots"
            " WHERE text IS NOT NULL AND text != ''"
            " ON CONFLICT (sha256) DO NOTHING")

    def close(self) -> None:
        """Let go of the connection; it closes when no Store shares it."""
        with self._lock:
            self._link.users -= 1
            if self._link.users == 0:
                self._conn.close()

    # ------------------------------------------------------------ plumbing
    @contextmanager
    def _tx(self):
        with self._lock:
            self._ensure_connection()
            cur = self._conn.cursor()
            self._depth += 1
            try:
                yield _Cursor(cur, self._sql)
                self._conn.commit()
            except Exception:
                try:
                    self._conn.rollback()
                except Exception:       # noqa: BLE001 - nothing to roll back on a dead socket
                    pass
                raise
            finally:
                self._depth -= 1
                self._last_used = time.monotonic()

    def _query(self, sql: str, params: tuple = ()) -> list[dict]:
        with self._lock:
            self._ensure_connection()
            try:
                return self._read(sql, params)
            except Exception as exc:
                # A read can simply be asked again. If the connection died
                # between the check above and the statement — or is one the
                # check trusted because it was used a moment ago — reconnect
                # once and repeat it, rather than fail a page load over it.
                if not (self.is_postgres and not self._depth and _connection_lost(exc)):
                    raise
                self._reconnect()
                return self._read(sql, params)
            finally:
                self._last_used = time.monotonic()

    def _read(self, sql: str, params: tuple) -> list[dict]:
        cur = self._conn.cursor()
        try:
            cur.execute(self._sql(sql), params)
            return [dict(r) for r in cur.fetchall()]
        finally:
            # Postgres opens a transaction on read; leaving it idle holds a
            # snapshot open and blocks vacuum.
            if self.is_postgres:
                try:
                    self._conn.commit()
                except Exception:       # noqa: BLE001 - the read's own error is the one to raise
                    pass

    # ------------------------------------------------------- cross-process lock
    def try_lock(self, name: str) -> bool:
        """Take a named lock that no other process holds, or return False.

        An in-process lock stops two threads doing the same job at once. It
        does nothing about two *instances* of the service, which a host that
        scales out will start without asking — and two instances each running
        the alert check would each email every recipient. On Postgres this is
        an advisory lock, held by the connection and released if it drops. A
        SQLite file belongs to one process, so there the caller's own lock is
        the whole answer.
        """
        if not self.is_postgres:
            return True
        row = self._one("SELECT pg_try_advisory_lock(hashtext(?)) AS locked",
                        (f"foci:{name}",))
        return bool(row and row["locked"])

    def unlock(self, name: str) -> None:
        if self.is_postgres:
            self._query("SELECT pg_advisory_unlock(hashtext(?)) AS unlocked",
                        (f"foci:{name}",))

    def _one(self, sql: str, params: tuple = ()) -> dict | None:
        rows = self._query(sql, params)
        return rows[0] if rows else None

    # -------------------------------------------------------------- run record
    def start_run(self, agency: str, params: dict, run_id: str = "",
                  status: str = "complete") -> str:
        run_id = run_id or uuid.uuid4().hex[:12]
        with self._tx() as c:
            c.execute("INSERT INTO runs (run_id, tenant_id, status, started_at, agency,"
                      " params) VALUES (?,?,?,?,?,?)",
                      (run_id, self.tenant_id, status, _now(), agency,
                       json.dumps(params, default=str)))
        return run_id

    def mark_running(self, run_id: str) -> None:
        with self._tx() as c:
            c.execute("UPDATE runs SET status=? WHERE run_id=?", ("running", run_id))

    def reap_interrupted_runs(self, note: str) -> int:
        """Close out runs whose process is gone, and say why.

        A screen marked `running` is only running while something is running
        it. When the process dies mid-screen — a free instance spinning down
        after its idle window, a deploy, an OOM — nothing ever writes the
        closing row, and the run sits at `running` for good. A client polling
        it waits on a screen that ended hours ago, which is a worse answer than
        "this was interrupted, start another".

        Only safe to call where no *other* process could own the run. The
        caller decides that; see the startup sweep in the API, which runs it
        only when screening happens in-process.
        """
        return self.close_stale_runs(note, statuses=("running",))

    def close_stale_runs(self, note: str, *, statuses: tuple[str, ...] = ("running",),
                         started_before: str = "") -> int:
        """Mark runs in `statuses` as interrupted, with `note` as the reason —
        only those started before `started_before` (an ISO time), if given.

        The age limit is what makes this safe where several copies of the
        site run at once, as on Vercel: a run younger than the longest a
        screen may take could belong to another copy that is still on it.
        """
        marks = ",".join("?" for _ in statuses)
        where = f" WHERE tenant_id=? AND status IN ({marks})"
        params: list = [self.tenant_id, *statuses]
        if started_before:
            where += " AND started_at < ?"
            params.append(started_before)
        stuck = self._query("SELECT run_id FROM runs" + where, tuple(params))
        if not stuck:
            return 0
        with self._tx() as c:
            c.execute("UPDATE runs SET status='interrupted', finished_at=?, error=?" + where,
                      (_now(), note, *params))
        return len(stuck)

    # Screens asked for outside the screening times by someone who is not an
    # admin: kept as `scheduled` until the next one (api: _run_later).
    def runs_scheduled(self) -> list[dict]:
        """Every tenant's screens waiting for a screening time, oldest first.
        `started_at`, while one waits, is when it was asked for."""
        return self._query("SELECT run_id, tenant_id, agency, params, started_at FROM runs"
                           " WHERE status='scheduled' ORDER BY started_at, run_id")

    def claim_scheduled_run(self, run_id: str) -> bool:
        """Move a waiting screen to the queue, unless another sweep has. Its
        start is now, not when it was asked for: a run that looked hours old
        would be closed as abandoned while it ran."""
        with self._tx() as c:
            c.execute("UPDATE runs SET status='queued', started_at=? WHERE run_id=? AND"
                      " status='scheduled'", (_now(), run_id))
            return c.rowcount() == 1

    def claim_run(self, run_id: str) -> bool:
        """Move a queued run to running, unless something else already has.

        Two tabs, or a page reloaded at the wrong moment, can ask for the same
        screen to be run twice; only the first is allowed to.
        """
        with self._tx() as c:
            c.execute("UPDATE runs SET status='running' WHERE run_id=? AND tenant_id=?"
                      " AND status='queued'", (run_id, self.tenant_id))
            return c.rowcount() == 1

    def finish_run(self, run_id: str, status: str = "complete",
                   stats: dict | None = None, error: str = "") -> None:
        with self._tx() as c:
            c.execute("UPDATE runs SET finished_at=?, status=?, stats=?, error=?"
                      " WHERE run_id=?",
                      (_now(), status, json.dumps(stats or {}, default=str),
                       error, run_id))

    def set_run_progress(self, run_id: str, message: str) -> None:
        with self._tx() as c:
            c.execute("UPDATE runs SET progress=? WHERE run_id=?", (message[:2000], run_id))

    def get_run(self, run_id: str) -> dict | None:
        return self._one("SELECT * FROM runs WHERE run_id=? AND tenant_id=?",
                         (run_id, self.tenant_id))

    # Tables that carry a run_id and belong to the tenant that made the run.
    # `snapshots` is deliberately absent: a document's hash is a fact about the
    # world, shared between tenants, and deleting it would take the change
    # baseline away from everyone else watching the same company.
    _RUN_OWNED = ("notices", "contract_changes", "contracts", "findings")

    def run_footprint(self, run_id: str) -> dict:
        """What deleting this run would remove, counted before anything goes."""
        out: dict[str, int] = {}
        for table in self._RUN_OWNED:
            row = self._one(
                f"SELECT COUNT(*) AS n FROM {table} WHERE tenant_id=? AND run_id=?",
                (self.tenant_id, run_id))
            out[table] = int((row or {}).get("n") or 0)
        return out

    def delete_run(self, run_id: str) -> dict:
        """Remove a run and everything it recorded. Not reversible.

        For undoing a screen somebody did not want — one run against the wrong
        agency puts contractors on the dashboard that nobody chose to watch,
        and there was no way to take them off.

        `notice_sends` is left alone: what was emailed, to whom and by whom
        stays on record after the screen behind it is gone.
        """
        removed = self.run_footprint(run_id)
        with self._tx() as c:
            for table in self._RUN_OWNED:
                c.execute(f"DELETE FROM {table} WHERE tenant_id=? AND run_id=?",
                          (self.tenant_id, run_id))
            c.execute("DELETE FROM runs WHERE tenant_id=? AND run_id=?",
                      (self.tenant_id, run_id))
        return removed

    def recent_runs(self, limit: int = 25) -> list[dict]:
        return self._query("SELECT run_id, status, started_at, finished_at, agency"
                           " FROM runs WHERE tenant_id=? ORDER BY started_at DESC"
                           " LIMIT ?", (self.tenant_id, limit))

    # ------------------------------------------------------- change detection
    def observe(self, doc: Document) -> Change:
        """Record `doc` and report what changed since we last saw it."""
        sha = doc.sha256()
        row = self._one("SELECT sha256, text, last_seen_at FROM snapshots"
                        " WHERE source=? AND document_key=?", (doc.source, doc.key))
        now = _now()

        if row is None:
            with self._tx() as c:
                # ON CONFLICT rather than a bare INSERT: two workers screening
                # different tenants can reach the same document at once.
                c.execute(
                    "INSERT INTO snapshots (source, document_key, sha256, url, title,"
                    " text, first_seen_at, last_seen_at) VALUES (?,?,?,?,?,?,?,?)"
                    " ON CONFLICT (source, document_key) DO UPDATE SET"
                    " sha256=excluded.sha256, text=excluded.text,"
                    " last_seen_at=excluded.last_seen_at",
                    (doc.source, doc.key, sha, doc.url, doc.title, doc.text, now, now))
                c.execute("INSERT INTO snapshot_history (source, document_key, sha256,"
                          " observed_at) VALUES (?,?,?,?)", (doc.source, doc.key, sha, now))
                self._keep_body(c, sha, doc.text)
            return Change(document_key=doc.key, source=doc.source, url=doc.url,
                          kind="new", added_text=doc.text, current_sha=sha)

        if row["sha256"] == sha:
            with self._tx() as c:
                c.execute("UPDATE snapshots SET last_seen_at=? WHERE source=?"
                          " AND document_key=?", (now, doc.source, doc.key))
            return Change(document_key=doc.key, source=doc.source, url=doc.url,
                          kind="unchanged", previous_sha=sha, current_sha=sha,
                          previous_seen_at=row["last_seen_at"])

        added = added_text(row["text"] or "", doc.text)
        with self._tx() as c:
            c.execute("UPDATE snapshots SET sha256=?, text=?, url=?, title=?, last_seen_at=?"
                      " WHERE source=? AND document_key=?",
                      (sha, doc.text, doc.url, doc.title, now, doc.source, doc.key))
            c.execute("INSERT INTO snapshot_history (source, document_key, sha256, observed_at)"
                      " VALUES (?,?,?,?)", (doc.source, doc.key, sha, now))
            # Keep the version being replaced as well as the new one, or the
            # first diff after an upgrade has nothing to compare against.
            self._keep_body(c, row["sha256"], row["text"] or "")
            self._keep_body(c, sha, doc.text)
        return Change(document_key=doc.key, source=doc.source, url=doc.url,
                      kind="modified", added_text=added, previous_sha=row["sha256"],
                      current_sha=sha, previous_seen_at=row["last_seen_at"])

    def _keep_body(self, cursor, sha: str, text: str) -> None:
        """Retain a revision's text so a later diff can show what changed."""
        cursor.execute(
            "INSERT INTO snapshot_bodies (sha256, text, created_at) VALUES (?,?,?)"
            " ON CONFLICT (sha256) DO NOTHING", (sha, text, _now()))

    def is_first_run_for(self, source: str) -> bool:
        row = self._one("SELECT COUNT(*) AS n FROM snapshots WHERE source=?", (source,))
        return (row or {}).get("n", 0) == 0

    # -------------------------------------------------------------- documents
    def link_document(self, entity_key: str, doc: Document) -> None:
        """Record that this document was gathered while screening this entity."""
        with self._tx() as c:
            c.execute(
                "INSERT INTO entity_documents (tenant_id, entity_key, source,"
                " document_key, title, url, doc_type, last_seen_at)"
                " VALUES (?,?,?,?,?,?,?,?)"
                " ON CONFLICT (tenant_id, entity_key, source, document_key)"
                " DO UPDATE SET title=excluded.title, url=excluded.url,"
                " doc_type=excluded.doc_type, last_seen_at=excluded.last_seen_at",
                (self.tenant_id, entity_key, doc.source, doc.key, doc.title,
                 doc.url, doc.doc_type, _now()))

    def documents_for_entity(self, entity_key: str) -> list[dict]:
        rows = self._query(
            "SELECT source, document_key, title, url, doc_type, last_seen_at"
            " FROM entity_documents WHERE tenant_id=? AND entity_key=?"
            " ORDER BY last_seen_at DESC", (self.tenant_id, entity_key.upper()))
        for r in rows:
            counts = self._one(
                "SELECT COUNT(*) AS n, MIN(observed_at) AS first_seen"
                " FROM snapshot_history WHERE source=? AND document_key=?",
                (r["source"], r["document_key"])) or {}
            r["revisions"] = counts.get("n") or 0
            r["first_seen"] = counts.get("first_seen")
        return rows

    def document_timeline(self, source: str, document_key: str,
                          limit: int = 50) -> list[dict]:
        """Every observed revision of one document, newest first.

        `has_body` says whether the text is still retained — pruning keeps only
        recent revisions, so an old hash can be known to have existed without
        being diffable. Saying so beats a diff that silently shows nothing.
        """
        rows = self._query(
            "SELECT h.sha256, h.observed_at,"
            " CASE WHEN b.sha256 IS NULL THEN 0 ELSE 1 END AS has_body"
            " FROM snapshot_history h"
            " LEFT JOIN snapshot_bodies b ON b.sha256 = h.sha256"
            " WHERE h.source=? AND h.document_key=?"
            " ORDER BY h.observed_at DESC, h.id DESC LIMIT ?",
            (source, document_key, limit))
        for r in rows:
            r["has_body"] = bool(r["has_body"])
        return rows

    def document_body(self, sha256: str) -> str | None:
        row = self._one("SELECT text FROM snapshot_bodies WHERE sha256=?", (sha256,))
        return row["text"] if row else None

    def document_diff(self, source: str, document_key: str,
                      from_sha: str = "", to_sha: str = "") -> dict:
        """Unified diff between two retained revisions.

        Defaults to the two most recent, which is the question actually being
        asked: what changed since we last looked?
        """
        history = self.document_timeline(source, document_key, limit=200)
        if not history:
            return {"error": "No revisions recorded for that document."}

        available = [h for h in history if h["has_body"]]
        if not to_sha:
            to_sha = available[0]["sha256"] if available else ""
        if not from_sha:
            later = [h for h in available if h["sha256"] != to_sha]
            from_sha = later[0]["sha256"] if later else ""

        new_text = self.document_body(to_sha) if to_sha else None
        old_text = self.document_body(from_sha) if from_sha else None
        if new_text is None:
            return {"error": "The text of that revision is no longer retained."}

        meta = {h["sha256"]: h for h in history}
        if old_text is None:
            # First time we ever saw it: everything is new, and that is not the
            # same claim as "the company changed something".
            return {
                "source": source, "document_key": document_key,
                "from": None, "to": meta.get(to_sha),
                "baseline": True,
                "lines": [{"kind": "add", "text": ln}
                          for ln in new_text.splitlines()[:2000]],
                "stats": {"added": len(new_text.splitlines()), "removed": 0},
            }

        lines, added, removed = _unified(old_text, new_text)
        return {
            "source": source, "document_key": document_key,
            "from": meta.get(from_sha), "to": meta.get(to_sha),
            "baseline": False,
            "lines": lines,
            "stats": {"added": added, "removed": removed},
        }

    def signals_for_document(self, entity_key: str, document_key: str) -> list[dict]:
        """Signals from this entity's latest finding that came from one document."""
        findings = self.search_findings(entity_key=entity_key.upper(), limit=1)
        if not findings:
            return []
        return [s for s in findings[0].get("signals", [])
                if s.get("document_key") == document_key]

    def prune_snapshot_bodies(self, keep_per_document: int = 20) -> dict:
        """Maintenance: drop old revision text and any body nothing references.

        Deliberately not called from `observe`. Screening is on a latency budget
        measured against government APIs, and a full scan of the body table has
        no business running inside it.
        """
        docs = self._query("SELECT DISTINCT source, document_key FROM snapshot_history")
        trimmed = 0
        for d in docs:
            history = self._query(
                "SELECT id FROM snapshot_history WHERE source=? AND document_key=?"
                " ORDER BY observed_at DESC, id DESC", (d["source"], d["document_key"]))
            stale = [row["id"] for row in history[keep_per_document:]]
            if not stale:
                continue
            with self._tx() as c:
                for row_id in stale:
                    c.execute("DELETE FROM snapshot_history WHERE id=?", (row_id,))
            trimmed += len(stale)

        with self._tx() as c:
            # A body is worth keeping while any history row or current snapshot
            # still points at it.
            c.execute("DELETE FROM snapshot_bodies WHERE sha256 NOT IN"
                      " (SELECT sha256 FROM snapshot_history)"
                      " AND sha256 NOT IN (SELECT sha256 FROM snapshots)")
        remaining = self._one("SELECT COUNT(*) AS n FROM snapshot_bodies") or {}
        return {"history_rows_removed": trimmed,
                "bodies_remaining": remaining.get("n") or 0}

    # -------------------------------------------------------------- findings
    def save_finding(self, finding: Finding) -> int:
        with self._tx() as c:
            c.execute(
                "INSERT INTO findings (run_id, tenant_id, entity_key, entity_name,"
                " severity, score, payload, created_at, rules_version)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (finding.run_id, self.tenant_id, finding.entity.key(), finding.entity.name,
                 finding.severity, finding.total_score,
                 json.dumps(finding.to_dict(), default=str), _now(), RULES_VERSION))
            return c.lastrowid()

    def supersede_findings(self, entity_key: str) -> int:
        """The contractor screened clean: what it was flagged for before no
        longer stands. Its findings stay in its history."""
        with self._tx() as c:
            c.execute("UPDATE findings SET superseded_at=? WHERE tenant_id=? AND"
                      " entity_key=? AND superseded_at IS NULL",
                      (_now(), self.tenant_id, entity_key))
            return c.rowcount()

    # ------------------------------------------- findings under earlier rules
    # For the scheduler, across every tenant: risk/rescore.py decides.
    def findings_to_rescore(self, version: int, limit: int = 200) -> list[dict]:
        """Standing findings made under earlier rules, not yet checked by
        `version` of the re-check."""
        return self._query(
            "SELECT id, tenant_id, entity_key, severity, payload FROM findings"
            " WHERE superseded_at IS NULL AND rules_version < ? AND rescored < ?"
            " ORDER BY id LIMIT ?", (RULES_VERSION, version, limit))

    def mark_rescored(self, finding_id: int, version: int) -> None:
        """Checked, and nothing in it changes."""
        with self._tx() as c:
            c.execute("UPDATE findings SET rescored=? WHERE id=?", (version, finding_id))

    def record_rescore(self, finding_id: int, version: int, payload: dict | None) -> None:
        """What the re-check made of a finding: rated again on what still
        stands (`payload`), or — None — no longer standing."""
        with self._tx() as c:
            if payload is None:
                c.execute("UPDATE findings SET rescored=?, superseded_at=? WHERE id=?",
                          (version, _now(), finding_id))
            else:
                c.execute("UPDATE findings SET rescored=?, severity=?, score=?, payload=?"
                          " WHERE id=?",
                          (version, payload.get("severity") or "info",
                           float(payload.get("total_score") or 0),
                           json.dumps(payload, default=str), finding_id))

    def pending_notices_from(self, tenant_id: str, finding_id: int, entity_key: str,
                             run_id: str) -> list[dict]:
        """Undecided notices drawn from a finding: by its id, or — for one
        written before notices recorded it — by its run and contractor."""
        return self._query(
            "SELECT notice_id, signal_ids FROM notices WHERE tenant_id=? AND"
            " status='pending' AND (finding_id=? OR ((finding_id IS NULL OR"
            " finding_id='') AND entity_key=? AND run_id=?))",
            (tenant_id, str(finding_id), entity_key, run_id))

    def withdraw_notice(self, tenant_id: str, notice_id: str, note: str) -> bool:
        """Set an undecided notice aside because what it says no longer
        stands: housekeeping, as `superseded` is, not a reviewer's rejection.
        It stays on the Notices page with the reason."""
        with self._tx() as c:
            c.execute("UPDATE notices SET status='withdrawn', decided_by='system',"
                      " decided_at=?, decision_note=? WHERE tenant_id=? AND notice_id=?"
                      " AND status='pending'", (_now(), note, tenant_id, notice_id))
            return c.rowcount() == 1

    def withdraw_pending_notices(self, entity_key: str, note: str) -> int:
        """Set aside every undecided notice about a contractor, when a screen
        that read every source found nothing and its findings no longer stand
        (`supersede_findings`). Left pending, a draft about a flag since gone
        sat in the queue to be approved and sent (November 2026). A decision
        already made is not touched."""
        with self._tx() as c:
            c.execute("UPDATE notices SET status='withdrawn', decided_by='system',"
                      " decided_at=?, decision_note=? WHERE tenant_id=? AND entity_key=?"
                      " AND status='pending'", (_now(), note, self.tenant_id, entity_key))
            return c.rowcount()

    def notices_left_behind(self, limit: int = 200) -> list[dict]:
        """Undecided notices, in every workspace, whose finding no longer
        stands: the finding of the notice's own run and contractor is on
        record and superseded. For the scheduler's housekeeping
        (`withdraw_notice`), which clears those left before a clean screen
        withdrew its contractor's notices itself. A notice with no finding on
        record is left alone: nothing says its basis has gone."""
        mine = "f.tenant_id=n.tenant_id AND f.entity_key=n.entity_key AND f.run_id=n.run_id"
        return self._query(
            f"SELECT n.tenant_id, n.notice_id, n.entity_key FROM notices n"
            f" WHERE n.status='pending'"
            f" AND EXISTS (SELECT 1 FROM findings f WHERE {mine}"
            f" AND f.superseded_at IS NOT NULL)"
            f" AND NOT EXISTS (SELECT 1 FROM findings f WHERE {mine}"
            f" AND f.superseded_at IS NULL) ORDER BY n.notice_id LIMIT ?", (limit,))

    def previous_signal_ids(self, entity_key: str, exclude_run: str = "") -> set[str]:
        """Rule ids already reported for this entity — used to suppress repeats."""
        rows = self._query("SELECT payload FROM findings WHERE entity_key=?"
                           " AND run_id != ? AND tenant_id=?",
                           (entity_key, exclude_run, self.tenant_id))
        seen: set[str] = set()
        for r in rows:
            try:
                payload = json.loads(r["payload"])
            except Exception:
                continue
            for s in payload.get("signals", []):
                sig = f"{s.get('rule_id')}::{(s.get('evidence') or '')[:120]}"
                seen.add(sig)
        return seen

    def findings_for_run(self, run_id: str) -> list[dict]:
        rows = self._query("SELECT id, payload, rules_version FROM findings WHERE run_id=?"
                           " AND tenant_id=? ORDER BY score DESC", (run_id, self.tenant_id))
        return [_with_id(r) for r in rows]

    def search_findings(self, severity: str = "", since: str = "",
                        entity_key: str = "", limit: int = 50) -> list[dict]:
        """Findings that stand, newest first: not those a clean screen or the
        rules now have overtaken (`superseded_at`), which stay in history."""
        sql = ["SELECT id, payload, rules_version FROM findings WHERE tenant_id=?"
               " AND superseded_at IS NULL"]
        params: list = [self.tenant_id]
        if severity:
            sql.append("AND severity=?")
            params.append(severity)
        if since:
            sql.append("AND created_at >= ?")
            params.append(since)
        if entity_key:
            sql.append("AND entity_key=?")
            params.append(entity_key)
        sql.append("ORDER BY id DESC LIMIT ?")
        params.append(limit)
        return [_with_id(r) for r in self._query(" ".join(sql), tuple(params))]

    def entity_history(self, entity_key: str, limit: int = 50) -> list[dict]:
        return self._query(
            "SELECT run_id, severity, score, created_at FROM findings"
            " WHERE entity_key=? AND tenant_id=? ORDER BY id DESC LIMIT ?",
            (entity_key.upper(), self.tenant_id, limit))

    def log_notification(self, run_id: str, entity_key: str, recipient: str,
                         subject: str, status: str, detail: str = "") -> None:
        with self._tx() as c:
            c.execute("INSERT INTO notifications (run_id, tenant_id, entity_key, recipient,"
                      " subject, status, detail, created_at) VALUES (?,?,?,?,?,?,?,?)",
                      (run_id, self.tenant_id, entity_key, recipient, subject,
                       status, detail, _now()))

    def recent_findings(self, limit: int = 50) -> list[dict]:
        return self._query(
            "SELECT run_id, entity_name, severity, score, created_at FROM findings"
            " WHERE tenant_id=? AND superseded_at IS NULL ORDER BY id DESC LIMIT ?",
            (self.tenant_id, limit))

    # --------------------------------------------------------------- notices
    def create_notice(self, *, run_id: str, entity_key: str, entity_name: str,
                      severity: str, recipient: str, officer_confidence: str,
                      subject: str, body_text: str, finding_id: str = "",
                      status: str = "pending", signal_ids: list[str] | None = None,
                      trigger_reason: str = "") -> str:
        notice_id = uuid.uuid4().hex[:12]
        with self._tx() as c:
            c.execute(
                "INSERT INTO notices (notice_id, tenant_id, run_id, finding_id, entity_key,"
                " entity_name, severity, recipient, officer_confidence, subject, body_text,"
                " status, created_at, signal_ids, trigger_reason)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (notice_id, self.tenant_id, run_id, finding_id, entity_key, entity_name,
                 severity, recipient, officer_confidence, subject, body_text,
                 status, _now(), json.dumps(signal_ids or []), trigger_reason))
        return notice_id

    def finding_for_notice(self, notice: dict) -> dict | None:
        """The finding a notice was raised from: by its id where the notice
        has one, otherwise the contractor's finding in the notice's run."""
        row = None
        if str(notice.get("finding_id") or "").isdigit():
            row = self._one("SELECT id, payload FROM findings WHERE id=? AND tenant_id=?",
                            (int(notice["finding_id"]), self.tenant_id))
        if row is None:
            row = self._one("SELECT id, payload FROM findings WHERE run_id=? AND"
                            " entity_key=? AND tenant_id=? ORDER BY id DESC LIMIT 1",
                            (notice.get("run_id") or "", notice.get("entity_key") or "",
                             self.tenant_id))
        return _with_id(row) if row else None

    def document_titles(self, keys: list[str]) -> dict[str, str]:
        """{document key: its title}, for the documents named."""
        keys = list(dict.fromkeys(k for k in keys if k))[:200]
        if not keys:
            return {}
        marks = ",".join("?" for _ in keys)
        rows = self._query(f"SELECT document_key, title FROM snapshots"
                           f" WHERE document_key IN ({marks})", tuple(keys))
        return {r["document_key"]: r["title"] or "" for r in rows}

    def notified_signal_ids(self, entity_key: str) -> set[str]:
        """Evidence about this contractor that a notice has already covered.

        Any status counts but one. An approved notice has been said; a
        rejected one is a reviewer deciding it should not be — the only
        labelled false positive this tool gets — and raising the same evidence
        again would overrule them. A superseded one was replaced by a notice
        that carried it on. A withdrawn one does not count: it was set aside
        because some of what it said no longer stands, and what still does may
        be raised again.

        Notices written before `signal_ids` existed have none recorded, so the
        signals of the finding each one was raised from stand in for them.
        Without that fallback, the first screen after an upgrade would
        re-notify everything that had ever been notified.
        """
        seen: set[str] = set()
        rows = self._query(
            "SELECT run_id, signal_ids FROM notices WHERE tenant_id=? AND entity_key=?"
            " AND status <> 'withdrawn'", (self.tenant_id, entity_key))
        legacy_runs: list[str] = []
        for r in rows:
            try:
                ids = json.loads(r.get("signal_ids") or "[]")
            except ValueError:
                ids = []
            if ids:
                seen.update(ids)
            else:
                legacy_runs.append(r["run_id"])

        for run_id in legacy_runs:
            for f in self._query(
                    "SELECT id, payload FROM findings WHERE tenant_id=? AND entity_key=?"
                    " AND run_id=?", (self.tenant_id, entity_key, run_id)):
                # Through _with_id, not json.loads: a stored payload need not
                # carry signal_id, and reading it raw returned nothing — which
                # is the failure this fallback exists to prevent.
                payload = _with_id(f)
                seen.update(s["signal_id"] for s in payload.get("signals", [])
                            if s.get("signal_id"))

        # And by rule and document. A signal's id is its rule and the passage
        # it quotes; when the rules come to quote a better passage of the same
        # unchanged document, the id changes and the evidence does not. Without
        # this, every re-screen after such a change re-raised what a reviewer
        # had already approved or rejected.
        for run_id in {r["run_id"] for r in rows}:
            for f in self._query(
                    "SELECT id, payload FROM findings WHERE tenant_id=? AND entity_key=?"
                    " AND run_id=?", (self.tenant_id, entity_key, run_id)):
                seen.update(signal_ref(s.get("rule_id", ""), s.get("document_key", ""))
                            for s in _with_id(f).get("signals", [])
                            if s.get("document_key"))
        return seen

    def supersede_pending(self, entity_key: str, by_notice_id: str) -> int:
        """Retire older undecided drafts for a contractor that has a newer one.

        One pending notice per contractor. The newer draft carries the current
        finding in full, and two drafts about the same company in the queue
        invite approving the stale one. Only pending notices are touched —
        a decision already made is final.
        """
        rows = self._query(
            "SELECT notice_id FROM notices WHERE tenant_id=? AND entity_key=?"
            " AND status='pending' AND notice_id != ?",
            (self.tenant_id, entity_key, by_notice_id))
        if not rows:
            return 0
        with self._tx() as c:
            c.execute(
                "UPDATE notices SET status='superseded', decided_by='system',"
                " decided_at=?, decision_note=? WHERE tenant_id=? AND entity_key=?"
                " AND status='pending' AND notice_id != ?",
                (_now(), f"Superseded by {by_notice_id}: newer evidence for the same "
                         f"contractor.", self.tenant_id, entity_key, by_notice_id))
        return len(rows)

    # --------------------------------------------------------------- Form ADV
    def adv_snapshot(self, crd: str) -> dict | None:
        row = self._one("SELECT snapshot, checked_at FROM adv_snapshots WHERE crd=?",
                        (str(crd),))
        if not row:
            return None
        try:
            return {**json.loads(row["snapshot"]), "checked_at": row["checked_at"]}
        except (ValueError, TypeError):
            return None

    def adv_snapshots_mentioning(self, words: list[str]) -> list[dict]:
        """Stored Form ADV readings whose text contains any of `words`, as
        [{crd, snapshot}].

        A coarse filter, so that finding which firms list a fund does not mean
        parsing every firm on file; the caller decides what really matches.
        """
        wanted = [w for w in dict.fromkeys(words) if w][:40]
        if not wanted:
            return []
        where = " OR ".join(f"LOWER(snapshot) LIKE ? {ESC}" for _ in wanted)
        out = []
        for row in self._query(f"SELECT crd, snapshot FROM adv_snapshots WHERE {where}"
                               " ORDER BY crd", tuple(_like(w) for w in wanted)):
            try:
                out.append({"crd": row["crd"], "snapshot": json.loads(row["snapshot"])})
            except (ValueError, TypeError):
                continue
        return out

    def save_adv_snapshot(self, crd: str, snapshot: dict, filing_date: str) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT INTO adv_snapshots (crd, snapshot, filing_date, checked_at)"
                " VALUES (?,?,?,?) ON CONFLICT (crd) DO UPDATE SET"
                " snapshot=excluded.snapshot, filing_date=excluded.filing_date,"
                " checked_at=excluded.checked_at",
                (str(crd), json.dumps(snapshot), filing_date, _now()))

    def record_adv_changes(self, changes: list[dict]) -> int:
        """Store changes; one already seen (same id) is not stored twice."""
        added = 0
        with self._tx() as c:
            for ch in changes:
                c.execute(
                    "INSERT INTO adv_changes (change_id, crd, kind, payload, detected_at)"
                    " VALUES (?,?,?,?,?) ON CONFLICT (change_id) DO NOTHING",
                    (ch["change_id"], ch["crd"], ch["kind"], json.dumps(ch), _now()))
                added += 1
        return added

    def adv_changes(self, crds: list[str] | None = None, limit: int = 100) -> list[dict]:
        sql = "SELECT payload, detected_at FROM adv_changes"
        params: list = []
        if crds is not None:
            if not crds:
                return []
            sql += f" WHERE crd IN ({','.join('?' for _ in crds)})"
            params += [str(c) for c in crds]
        sql += " ORDER BY detected_at DESC LIMIT ?"
        params.append(limit)
        out = []
        for r in self._query(sql, tuple(params)):
            try:
                out.append({**json.loads(r["payload"]), "detected_at": r["detected_at"]})
            except (ValueError, TypeError):
                continue
        return out

    # ----------------------------------------------------------------- Form D
    def formd_snapshot(self, cik: str) -> dict | None:
        row = self._one("SELECT snapshot, checked_at FROM formd_snapshots WHERE cik=?",
                        (str(int(cik)),))
        if not row:
            return None
        try:
            return {**json.loads(row["snapshot"]), "checked_at": row["checked_at"]}
        except (ValueError, TypeError):
            return None

    def save_formd_snapshot(self, cik: str, snapshot: dict, latest_filed: str) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT INTO formd_snapshots (cik, snapshot, latest_filed, checked_at)"
                " VALUES (?,?,?,?) ON CONFLICT (cik) DO UPDATE SET"
                " snapshot=excluded.snapshot, latest_filed=excluded.latest_filed,"
                " checked_at=excluded.checked_at",
                (str(int(cik)), json.dumps(snapshot), latest_filed, _now()))

    def record_formd_changes(self, changes: list[dict]) -> int:
        with self._tx() as c:
            for ch in changes:
                c.execute(
                    "INSERT INTO formd_changes (change_id, cik, kind, payload, detected_at)"
                    " VALUES (?,?,?,?,?) ON CONFLICT (change_id) DO NOTHING",
                    (ch["change_id"], str(int(ch["cik"])), ch["kind"], json.dumps(ch),
                     _now()))
        return len(changes)

    def formd_changes(self, ciks: list[str] | None = None, limit: int = 100) -> list[dict]:
        sql = "SELECT payload, detected_at FROM formd_changes"
        params: list = []
        if ciks is not None:
            if not ciks:
                return []
            sql += f" WHERE cik IN ({','.join('?' for _ in ciks)})"
            params += [str(int(c)) for c in ciks]
        sql += " ORDER BY detected_at DESC LIMIT ?"
        params.append(limit)
        out = []
        for r in self._query(sql, tuple(params)):
            try:
                out.append({**json.loads(r["payload"]), "detected_at": r["detected_at"]})
            except (ValueError, TypeError):
                continue
        return out

    def confirmed_ciks(self, entity_keys: list[str]) -> dict[str, str]:
        """{CIK: entity key} for the contractors whose SEC identity a person confirmed.

        Only confirmed links. A name-similarity match is good enough to narrow
        a search, not to email someone that a company raised money.
        """
        return {cik: key for key, cik in self.confirmed_cik_by_key(entity_keys).items()}

    def confirmed_cik_by_key(self, entity_keys: list[str]) -> dict[str, str]:
        """{entity key, upper-cased: its confirmed CIK}, in the order given."""
        keys = list(dict.fromkeys(k.upper() for k in entity_keys if k))
        links = {r["entity_key"]: r for r in self._rows_in(
            "SELECT entity_key, status, cik FROM entity_links WHERE tenant_id=?"
            " AND entity_key IN ({marks})", keys)}
        out: dict[str, str] = {}
        for key in keys:
            link = links.get(key)
            if link and link.get("status") == "confirmed" and (link.get("cik") or "").strip():
                try:
                    out[key] = str(int(link["cik"]))
                except ValueError:
                    continue
        return out

    # ------------------------------------------- many contractors at once
    # A page listing contractors asked these one contractor at a time: 400
    # statements for a portfolio of 40, each a round trip to the database —
    # a second or more of waiting on a hosted one (November 2026). These ask
    # for all of them together.
    def _rows_in(self, sql: str, keys: list, *params) -> list[dict]:
        """Rows for `sql`, whose `{marks}` takes the keys, after `tenant_id`
        and before `params`; a few hundred keys a query."""
        rows: list[dict] = []
        for part in _chunked(list(keys)):
            rows += self._query(sql.format(marks=",".join("?" * len(part))),
                                (self.tenant_id, *part, *params))
        return rows

    def latest_findings(self, entity_keys: list[str]) -> dict[str, dict]:
        """{entity key: its latest standing finding, as `search_findings` gives
        it} for those that have one."""
        return {r["entity_key"]: _with_id(r) for r in self._rows_in(
            "SELECT id, entity_key, payload, rules_version FROM findings WHERE id IN"
            " (SELECT MAX(id) FROM findings WHERE tenant_id=? AND superseded_at IS NULL"
            " AND entity_key IN ({marks}) GROUP BY entity_key)",
            list(dict.fromkeys(k for k in entity_keys if k)))}

    def latest_severities(self, entity_keys: list[str]) -> dict[str, dict]:
        """{entity key: {severity, score, created_at} of its latest standing
        finding} — `latest_severity` for many, without the payloads."""
        return {r["entity_key"]: r for r in self._rows_in(
            "SELECT entity_key, severity, score, created_at FROM findings WHERE id IN"
            " (SELECT MAX(id) FROM findings WHERE tenant_id=? AND superseded_at IS NULL"
            " AND entity_key IN ({marks}) GROUP BY entity_key)",
            list(dict.fromkeys(k for k in entity_keys if k)))}

    def contract_totals_by_entity(self, entity_keys: list[str]) -> dict[str, dict]:
        """{entity key: {contract_count, obligated, entity_name}} over every
        award of each, for those with awards."""
        out = {}
        for r in self._rows_in(
                "SELECT entity_key, COUNT(*) AS contract_count,"
                " COALESCE(SUM(amount), 0) AS obligated, MAX(entity_name) AS entity_name"
                " FROM contracts WHERE tenant_id=? AND entity_key IN ({marks})"
                " GROUP BY entity_key", list(dict.fromkeys(k for k in entity_keys if k))):
            out[r["entity_key"]] = {"contract_count": int(r["contract_count"] or 0),
                                    "obligated": float(r["obligated"] or 0.0),
                                    "entity_name": r["entity_name"] or ""}
        return out

    def resolve_entity_keys(self, keys: list[str]) -> dict[str, str]:
        """`resolve_entity_key` for many: {what was typed, upper-cased: the key
        its awards are filed under}."""
        typed = [k for k in dict.fromkeys((k or "").strip().upper() for k in keys) if k]
        present = {r["entity_key"] for r in self._rows_in(
            "SELECT DISTINCT entity_key FROM contracts WHERE tenant_id=?"
            " AND entity_key IN ({marks})", typed)}
        names = [k for k in typed if k not in present]
        by_name: dict[str, set[str]] = {}
        for r in self._rows_in(
                "SELECT DISTINCT entity_key, UPPER(entity_name) AS name FROM contracts"
                " WHERE tenant_id=? AND UPPER(entity_name) IN ({marks})", names):
            by_name.setdefault(r["name"], set()).add(r["entity_key"])
        # A name resolves only when exactly one screened contractor carries it.
        return {k: (next(iter(by_name[k])) if len(by_name.get(k, ())) == 1 else k)
                for k in typed}

    def vehicle_watches_by_key(self) -> dict[str, dict]:
        """Every fund watch in the workspace, by its key, in one query."""
        return {r["entity_key"]: _decode_watch(r) for r in self._query(
            "SELECT * FROM vehicle_watches WHERE tenant_id=?", (self.tenant_id,))}

    # ------------------------------------------- the index of Form D filers
    def add_formd_index(self, rows: list[dict], source: str = "daily") -> int:
        """Record filings by filer name. One already known is left as it is."""
        with self._tx() as c:
            for r in rows:
                c.execute(
                    "INSERT INTO formd_index (accession, cik, name, form, filed, source)"
                    " VALUES (?,?,?,?,?,?) ON CONFLICT (accession) DO NOTHING",
                    (r["accession"], str(int(r["cik"])), r["name"], r["form"], r["filed"],
                     source))
        return len(rows)

    def formd_index_named(self, word: str, since: str = "") -> list[dict]:
        """Filings whose filer name contains `word`, newest first.

        A coarse filter on one word; the caller decides what really matches.
        """
        sql = (f"SELECT accession, cik, name, form, filed, source, facts FROM formd_index"
               f" WHERE LOWER(name) LIKE ? {ESC}")
        params: list = [_like(word)]
        if since:
            sql += " AND filed >= ?"
            params.append(since)
        rows = self._query(sql + " ORDER BY filed DESC, accession DESC", tuple(params))
        for r in rows:
            try:
                r["facts"] = json.loads(r["facts"]) if r["facts"] else None
            except (ValueError, TypeError):
                r["facts"] = None
        return rows

    def set_formd_facts(self, accession: str, facts: dict) -> None:
        with self._tx() as c:
            c.execute("UPDATE formd_index SET facts=? WHERE accession=?",
                      (json.dumps(facts), accession))

    def edgar_days(self) -> set[str]:
        """Days of the daily index already read, as YYYYMMDD."""
        return {r["day"] for r in self._query("SELECT day FROM edgar_days")}

    def mark_edgar_day(self, day: str, filings: int) -> None:
        with self._tx() as c:
            c.execute("INSERT INTO edgar_days (day, filings, processed_at) VALUES (?,?,?)"
                      " ON CONFLICT (day) DO NOTHING", (day, filings, _now()))

    def add_edgar_entities(self, entities: list[dict]) -> None:
        with self._tx() as c:
            for e in entities:
                c.execute("INSERT INTO edgar_entities (cik, name, found_at) VALUES (?,?,?)"
                          " ON CONFLICT (cik) DO NOTHING",
                          (str(int(e["cik"])), e["name"], _now()))

    def edgar_entities_named(self, word: str) -> list[dict]:
        return self._query(
            f"SELECT cik, name, found_at, listed_at FROM edgar_entities"
            f" WHERE LOWER(name) LIKE ? {ESC}", (_like(word),))

    def mark_entity_listed(self, cik: str) -> None:
        with self._tx() as c:
            c.execute("UPDATE edgar_entities SET listed_at=? WHERE cik=?",
                      (_now(), str(int(cik))))

    # ------------------------------------------ what to match for a contractor
    def vehicle_watch(self, entity_key: str) -> dict | None:
        row = self._one("SELECT * FROM vehicle_watches WHERE tenant_id=? AND entity_key=?",
                        (self.tenant_id, entity_key.upper()))
        return _decode_watch(row) if row else None

    def save_vehicle_watch(self, entity_key: str, *, phrase: str | None = None,
                           watching: bool | None = None, unrelated: list[str] | None = None,
                           looked: bool = False, more_exist: bool | None = None) -> dict:
        """Create or change a watch. Anything not given is left as it was.

        `watching_since` is set at the moment watching is switched on, and
        again whenever the phrase changes while it is on: different words
        match different vehicles, and their past filings are not news either.
        """
        key = entity_key.upper()
        old = self.vehicle_watch(key) or {}
        new_phrase = (phrase if phrase is not None else old.get("phrase", "")).strip()
        now_watching = bool(old.get("watching")) if watching is None else bool(watching)
        since = old.get("watching_since")
        turned_on = now_watching and not old.get("watching")
        reworded = now_watching and new_phrase != (old.get("phrase") or "")
        if turned_on or reworded or (now_watching and not since):
            since = _now()[:10]
        with self._tx() as c:
            c.execute(
                "INSERT INTO vehicle_watches (tenant_id, entity_key, phrase, watching,"
                " watching_since, unrelated, looked_at, more_exist, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT (tenant_id, entity_key) DO UPDATE SET"
                " phrase=excluded.phrase, watching=excluded.watching,"
                " watching_since=excluded.watching_since, unrelated=excluded.unrelated,"
                " looked_at=excluded.looked_at, more_exist=excluded.more_exist,"
                " updated_at=excluded.updated_at",
                (self.tenant_id, key, new_phrase, int(now_watching), since,
                 json.dumps(sorted(set(unrelated if unrelated is not None
                                       else old.get("unrelated", [])))),
                 _now() if looked else old.get("looked_at"),
                 int(old.get("more_exist", False) if more_exist is None else more_exist),
                 _now()))
        return self.vehicle_watch(key)

    def vehicle_watches(self, watching_only: bool = True) -> list[dict]:
        rows = self._query(
            "SELECT * FROM vehicle_watches WHERE tenant_id=?"
            + (" AND watching=1" if watching_only else ""), (self.tenant_id,))
        return [_decode_watch(r) for r in rows]

    # ---------------------------------------------------------- email alerts
    def alert_subscriptions(self, active_only: bool = False) -> list[dict]:
        sql = "SELECT * FROM alert_subscriptions WHERE tenant_id=?"
        if active_only:
            sql += " AND active=1"
        rows = self._query(sql + " ORDER BY created_at", (self.tenant_id,))
        for r in rows:
            r["emails"] = json.loads(r.get("emails") or "[]")
            r["companies"] = json.loads(r.get("companies") or "[]")
            r["active"] = bool(r.get("active"))
        return rows

    def alert_subscription(self, subscription_id: str) -> dict | None:
        return next((s for s in self.alert_subscriptions()
                     if s["subscription_id"] == subscription_id), None)

    def save_alert_subscription(self, *, name: str, emails: list[str],
                                companies: list[str], portfolio_key: str = "",
                                active: bool = True,
                                subscription_id: str = "") -> str:
        subscription_id = subscription_id or uuid.uuid4().hex[:12]
        now = _now()
        with self._tx() as c:
            c.execute(
                "INSERT INTO alert_subscriptions (subscription_id, tenant_id, name, emails,"
                " companies, portfolio_key, active, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT (subscription_id) DO UPDATE SET"
                " name=excluded.name, emails=excluded.emails,"
                " companies=excluded.companies, portfolio_key=excluded.portfolio_key,"
                " active=excluded.active, updated_at=excluded.updated_at",
                (subscription_id, self.tenant_id, name, json.dumps(emails),
                 json.dumps(companies), portfolio_key, 1 if active else 0, now, now))
        return subscription_id

    def delete_alert_subscription(self, subscription_id: str) -> bool:
        if not self.alert_subscription(subscription_id):
            return False
        with self._tx() as c:
            c.execute("DELETE FROM alert_subscriptions WHERE tenant_id=? AND"
                      " subscription_id=?", (self.tenant_id, subscription_id))
            c.execute("DELETE FROM alert_sent WHERE subscription_id=?", (subscription_id,))
            c.execute("DELETE FROM alert_recipients WHERE subscription_id=?",
                      (subscription_id,))
        return True

    # ----------------------------------------------------------- accounts
    # Not tenant-scoped: called on any Store, they read the shared tables.

    def create_user(self, *, email: str, password_hash: str, tenant_id: str,
                    role: str = "owner", organisation: str = "",
                    verified: bool = False, self_made: bool = False,
                    name: str = "") -> dict:
        """Returns the new account. Raises ValueError if the address is taken.

        The organisation is created with the account when it does not exist
        yet, named `organisation` (or after the address's domain); `self_made`
        records that it came from a sign-up.
        """
        if self.user_by_email(email):
            raise ValueError("An account with that email address already exists.")
        user_id = uuid.uuid4().hex[:16]
        now = _now()
        with self._tx() as c:
            if self.organisation(tenant_id) is None:
                c.execute("INSERT INTO organisations (tenant_id, name, created_at,"
                          " self_made) VALUES (?,?,?,?) ON CONFLICT (tenant_id) DO NOTHING",
                          (tenant_id, organisation.strip()
                           or email.rsplit("@", 1)[-1], now, 1 if self_made else 0))
            c.execute("INSERT INTO users (user_id, email, password_hash, tenant_id, role,"
                      " created_at, email_verified_at, name) VALUES (?,?,?,?,?,?,?,?)",
                      (user_id, email, password_hash, tenant_id, role, now,
                       now if verified else None, name.strip() or None))
        return self.user_by_id(user_id)

    def set_user_name(self, user_id: str, name: str) -> None:
        with self._tx() as c:
            c.execute("UPDATE users SET name=? WHERE user_id=?",
                      (name.strip() or None, user_id))

    def known_name(self, email: str) -> str:
        """A name this site has for an address: its account's, or a contracting
        officer's from the awards that name them. "" if none."""
        email = (email or "").strip().lower()
        row = self._one("SELECT name FROM users WHERE email=? AND name IS NOT NULL",
                        (email,))
        if row and row.get("name"):
            return row["name"]
        row = self._one("SELECT MAX(ko_name) AS n FROM contracts WHERE LOWER(ko_email)=?",
                        (email,))
        return (row or {}).get("n") or ""

    # What an account has searched for, opened and screened (account_activity).
    ACTIVITY_KEPT = 30

    def remember_activity(self, user_id: str, kind: str, target: str, label: str) -> None:
        """Note it, or move it to the top if it is already there."""
        target, label = target.strip()[:300], (label.strip() or target.strip())[:300]
        if not target:
            return
        with self._tx() as c:
            c.execute("INSERT INTO account_activity (user_id, kind, target, label, at)"
                      " VALUES (?,?,?,?,?) ON CONFLICT (user_id, kind, target) DO UPDATE"
                      " SET label=excluded.label, at=excluded.at",
                      (user_id, kind, target, label, _now()))
            c.execute("DELETE FROM account_activity WHERE user_id=? AND kind=? AND target"
                      " NOT IN (SELECT target FROM account_activity WHERE user_id=? AND"
                      " kind=? ORDER BY at DESC, target LIMIT ?)",
                      (user_id, kind, user_id, kind, self.ACTIVITY_KEPT))

    def activity(self, user_id: str, kind: str, limit: int = 10) -> list[dict]:
        return self._query("SELECT target, label, at FROM account_activity WHERE user_id=?"
                           " AND kind=? ORDER BY at DESC, target LIMIT ?",
                           (user_id, kind, limit))

    def clear_activity(self, user_id: str) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM account_activity WHERE user_id=?", (user_id,))

    def organisation(self, tenant_id: str) -> dict | None:
        return self._one("SELECT * FROM organisations WHERE tenant_id=?", (tenant_id,))

    def rename_organisation(self, tenant_id: str, name: str) -> None:
        with self._tx() as c:
            c.execute("UPDATE organisations SET name=? WHERE tenant_id=?",
                      (name.strip(), tenant_id))

    def organisation_members(self, tenant_id: str) -> list[dict]:
        return self._query(
            "SELECT user_id, email, role, created_at, email_verified_at, last_login_at"
            " FROM users WHERE tenant_id=? ORDER BY created_at", (tenant_id,))

    def remove_user(self, user_id: str) -> None:
        """Delete the account and end its sessions. Its organisation's work stays."""
        with self._tx() as c:
            c.execute("DELETE FROM user_sessions WHERE user_id=?", (user_id,))
            c.execute("DELETE FROM account_tokens WHERE user_id=?", (user_id,))
            c.execute("DELETE FROM account_portfolios WHERE user_id=?", (user_id,))
            c.execute("DELETE FROM account_activity WHERE user_id=?", (user_id,))
            c.execute("DELETE FROM users WHERE user_id=?", (user_id,))

    def mark_email_verified(self, user_id: str) -> None:
        with self._tx() as c:
            c.execute("UPDATE users SET email_verified_at=COALESCE(email_verified_at, ?)"
                      " WHERE user_id=?", (_now(), user_id))

    # The links sent by email. A token is created with its purpose and
    # whatever it carries, and is consumed once.
    def create_account_token(self, token_hash: str, *, purpose: str, email: str,
                             hours: float, user_id: str = "", tenant_id: str = "",
                             role: str = "", invited_by: str = "") -> None:
        expires = (datetime.now(timezone.utc) + timedelta(hours=hours)) \
            .replace(microsecond=0, tzinfo=None).isoformat() + "Z"
        with self._tx() as c:
            c.execute("DELETE FROM account_tokens WHERE expires_at < ?", (_now(),))
            c.execute("INSERT INTO account_tokens (token_hash, purpose, email, user_id,"
                      " tenant_id, role, invited_by, created_at, expires_at)"
                      " VALUES (?,?,?,?,?,?,?,?,?)",
                      (token_hash, purpose, email, user_id or None, tenant_id or None,
                       role or None, invited_by or None, _now(), expires))

    def account_token(self, token_hash: str, purpose: str) -> dict | None:
        """A live, unused token of this purpose, or None."""
        return self._one("SELECT * FROM account_tokens WHERE token_hash=? AND purpose=?"
                         " AND used_at IS NULL AND expires_at > ?",
                         (token_hash, purpose, _now()))

    def use_account_token(self, token_hash: str) -> bool:
        """Consume a token. False if it was used a moment ago by someone else."""
        with self._tx() as c:
            c.execute("UPDATE account_tokens SET used_at=? WHERE token_hash=?"
                      " AND used_at IS NULL", (_now(), token_hash))
            return c.rowcount() == 1

    def account_tokens_since(self, purpose: str, when: str, *, email: str = "",
                             tenant_id: str = "") -> int:
        """Links of one kind made since `when` — for one address, one
        organisation, or the whole site."""
        sql, args = "SELECT COUNT(*) AS n FROM account_tokens WHERE purpose=? AND" \
                    " created_at >= ?", [purpose, when]
        if email:
            sql += " AND email=?"
            args.append(email)
        if tenant_id:
            sql += " AND tenant_id=?"
            args.append(tenant_id)
        return int((self._one(sql, tuple(args)) or {}).get("n") or 0)

    def users_created_since(self, when: str) -> int:
        return int((self._one("SELECT COUNT(*) AS n FROM users WHERE created_at >= ?",
                              (when,)) or {}).get("n") or 0)

    def last_account_token(self, email: str, purpose: str) -> dict | None:
        return self._one("SELECT * FROM account_tokens WHERE email=? AND purpose=?"
                         " ORDER BY created_at DESC LIMIT 1", (email, purpose))

    def pending_invites(self, tenant_id: str) -> list[dict]:
        return self._query(
            "SELECT token_hash, email, role, invited_by, created_at, expires_at"
            " FROM account_tokens WHERE purpose='invite' AND tenant_id=?"
            " AND used_at IS NULL AND expires_at > ? ORDER BY created_at",
            (tenant_id, _now()))

    def revoke_invites(self, tenant_id: str, email: str) -> int:
        with self._tx() as c:
            c.execute("UPDATE account_tokens SET used_at=? WHERE purpose='invite'"
                      " AND tenant_id=? AND email=? AND used_at IS NULL",
                      (_now(), tenant_id, email))
            return c.rowcount()

    def user_by_email(self, email: str) -> dict | None:
        return self._one("SELECT * FROM users WHERE email=?", (email.strip().lower(),))

    def user_by_id(self, user_id: str) -> dict | None:
        return self._one("SELECT * FROM users WHERE user_id=?", (user_id,))

    def count_users(self) -> int:
        return int((self._one("SELECT COUNT(*) AS n FROM users") or {}).get("n") or 0)

    def record_login(self, user_id: str, ok: bool, *, max_failures: int,
                     lock_minutes: int) -> None:
        """A success clears the failure count; enough failures lock the account."""
        with self._tx() as c:
            if ok:
                c.execute("UPDATE users SET failed_logins=0, locked_until=NULL,"
                          " last_login_at=? WHERE user_id=?", (_now(), user_id))
                return
            c.execute("UPDATE users SET failed_logins=failed_logins+1 WHERE user_id=?",
                      (user_id,))
        user = self.user_by_id(user_id) or {}
        if int(user.get("failed_logins") or 0) >= max_failures:
            until = (datetime.now(timezone.utc) + timedelta(minutes=lock_minutes)) \
                .replace(microsecond=0, tzinfo=None).isoformat() + "Z"
            with self._tx() as c:
                c.execute("UPDATE users SET failed_logins=0, locked_until=? WHERE user_id=?",
                          (until, user_id))

    def set_password(self, user_id: str, password_hash: str) -> None:
        """Change the password and end every session the account has."""
        with self._tx() as c:
            c.execute("UPDATE users SET password_hash=? WHERE user_id=?",
                      (password_hash, user_id))
            c.execute("DELETE FROM user_sessions WHERE user_id=?", (user_id,))

    # The account's portfolios. Each is a key, as the one in the browser is;
    # `users.portfolio_key` is a copy of the open one's, which is what the
    # rest of the site reads.
    def account_portfolios(self, user_id: str) -> list[dict]:
        return self._query("SELECT * FROM account_portfolios WHERE user_id=?"
                           " ORDER BY updated_at DESC, portfolio_id", (user_id,))

    def account_portfolio(self, user_id: str, portfolio_id: str) -> dict | None:
        """One of this account's portfolios; None for anyone else's."""
        return self._one("SELECT * FROM account_portfolios WHERE user_id=? AND"
                         " portfolio_id=?", (user_id, portfolio_id))

    def keep_account_portfolio(self, user_id: str, name: str, portfolio_key: str,
                               portfolio_id: str = "", open_it: bool = True) -> str:
        """Add a portfolio to the account, or give one already there its newer
        key; with `open_it`, it becomes the open one. Returns its id, or ""
        for an id that is not this account's."""
        now = _now()
        if portfolio_id and not self.account_portfolio(user_id, portfolio_id):
            return ""
        with self._tx() as c:
            if portfolio_id:
                c.execute("UPDATE account_portfolios SET name=?, portfolio_key=?,"
                          " updated_at=? WHERE user_id=? AND portfolio_id=?",
                          (name, portfolio_key, now, user_id, portfolio_id))
            else:
                portfolio_id = uuid.uuid4().hex[:12]
                c.execute("INSERT INTO account_portfolios (portfolio_id, user_id, name,"
                          " portfolio_key, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                          (portfolio_id, user_id, name, portfolio_key, now, now))
            if open_it:
                c.execute("UPDATE users SET portfolio_key=?, portfolio_id=? WHERE user_id=?",
                          (portfolio_key, portfolio_id, user_id))
        return portfolio_id

    def open_account_portfolio(self, user_id: str, portfolio_id: str) -> bool:
        row = self.account_portfolio(user_id, portfolio_id)
        if row is None:
            return False
        with self._tx() as c:
            c.execute("UPDATE users SET portfolio_key=?, portfolio_id=? WHERE user_id=?",
                      (row["portfolio_key"], portfolio_id, user_id))
        return True

    def delete_account_portfolio(self, user_id: str, portfolio_id: str) -> bool:
        """Take one off the account; if it was open, nothing is open after."""
        with self._tx() as c:
            c.execute("DELETE FROM account_portfolios WHERE user_id=? AND portfolio_id=?",
                      (user_id, portfolio_id))
            if c.rowcount() != 1:
                return False
            c.execute("UPDATE users SET portfolio_key=NULL, portfolio_id=NULL"
                      " WHERE user_id=? AND portfolio_id=?", (user_id, portfolio_id))
        return True

    def set_user_portfolio(self, user_id: str, portfolio_key: str) -> None:
        """The open portfolio's key; empty closes it (it stays in the list)."""
        with self._tx() as c:
            if portfolio_key:
                c.execute("UPDATE users SET portfolio_key=? WHERE user_id=?",
                          (portfolio_key, user_id))
            else:
                c.execute("UPDATE users SET portfolio_key=NULL, portfolio_id=NULL"
                          " WHERE user_id=?", (user_id,))

    def create_session(self, token_hash: str, user_id: str, days: int) -> None:
        expires = (datetime.now(timezone.utc) + timedelta(days=days)) \
            .replace(microsecond=0, tzinfo=None).isoformat() + "Z"
        with self._tx() as c:
            # Expired sessions are swept as new ones are made, which is often
            # enough for a table that only grows by sign-ins.
            c.execute("DELETE FROM user_sessions WHERE expires_at < ?", (_now(),))
            c.execute("INSERT INTO user_sessions (token_hash, user_id, created_at,"
                      " expires_at) VALUES (?,?,?,?)",
                      (token_hash, user_id, _now(), expires))

    def session_user(self, token_hash: str) -> dict | None:
        """The account behind a live session, or None."""
        return self._one(
            "SELECT u.* FROM user_sessions s JOIN users u ON u.user_id = s.user_id"
            " WHERE s.token_hash=? AND s.expires_at > ?", (token_hash, _now()))

    def end_session(self, token_hash: str) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM user_sessions WHERE token_hash=?", (token_hash,))

    # ----------------------------------------------------- unsubscribing
    def unsubscribe_token(self, subscription_id: str, email: str) -> str:
        """The secret behind one address's links. An address on a list with no
        record yet was put there before records were kept, by someone holding a
        key, and is recorded now as confirmed.

        Random rather than derived from a server secret, so there is no key to
        configure or rotate, and a link stays valid for as long as its row does.
        """
        email = email.strip().lower()
        row = self.alert_recipients(subscription_id).get(email) \
            or self.add_alert_recipient(subscription_id, email, "confirmed")
        return row["token"]

    def optout_by_token(self, token: str) -> dict | None:
        """The row behind a link, whichever tenant it belongs to, with
        `opted_out_at` set when the address has unsubscribed.

        Deliberately not tenant-scoped: the person clicking has no key, and
        the token is what identifies the tenant.
        """
        row = self.alert_recipient_by_token(token)
        if row is None:
            return None
        return {**row, "opted_out_at": row["answered_at"]
                if row["status"] == "unsubscribed" else None}

    def opted_out(self, subscription_id: str) -> dict[str, str]:
        """{address: when} for everyone who has unsubscribed from a list."""
        return {r["email"]: r["answered_at"] for r in self._query(
            "SELECT email, answered_at FROM alert_recipients WHERE tenant_id=?"
            " AND subscription_id=? AND status='unsubscribed'",
            (self.tenant_id, subscription_id))}

    def set_opted_out(self, token: str, out: bool) -> dict | None:
        """Unsubscribe, or undo it. Returns the updated row, or None for an
        unknown token.

        Unsubscribing takes the address off the list. Undoing clears the
        opt-out, and puts the address back only if unsubscribing is what took
        it off — not if the list's owner had already removed it. Either way
        the link proved the address is theirs, so undoing confirms it.
        """
        row = self.optout_by_token(token)
        if row is None or row["tenant_id"] != self.tenant_id:
            return None
        if bool(row["opted_out_at"]) == out:
            return row                              # already so; a second click
        sub = self.alert_subscription(row["subscription_id"])
        listed = sub is not None and row["email"] in {e.lower() for e in sub["emails"]}
        with self._tx() as c:
            if out:
                c.execute("UPDATE alert_recipients SET status='unsubscribed', answered_at=?,"
                          " restorable=? WHERE token=?", (_now(), 1 if listed else 0, token))
                emails = [e for e in sub["emails"] if e.lower() != row["email"]] \
                    if listed else None
            else:
                c.execute("UPDATE alert_recipients SET status='confirmed', answered_at=?,"
                          " restorable=0 WHERE token=?", (_now(), token))
                emails = sub["emails"] + [row["email"]] \
                    if sub is not None and row["restorable"] and not listed else None
            if emails is not None:
                c.execute("UPDATE alert_subscriptions SET emails=?, updated_at=?"
                          " WHERE tenant_id=? AND subscription_id=?",
                          (json.dumps(emails), _now(), self.tenant_id,
                           row["subscription_id"]))
        return self.optout_by_token(token)

    # ------------------------------------------------- bounces, complaints
    def suppress_address(self, email: str, kind: str, reason: str = "",
                         provider: str = "") -> None:
        """Record a bounce or complaint. A complaint is never downgraded to a
        bounce by a later report: it is the stronger reason not to send."""
        email, now = email.strip().lower(), _now()
        with self._tx() as c:
            c.execute(
                "INSERT INTO mail_suppressions (email, kind, reason, provider, first_at,"
                " last_at, events) VALUES (?,?,?,?,?,?,1) ON CONFLICT (email) DO UPDATE SET"
                " kind=CASE WHEN mail_suppressions.kind='complaint' THEN 'complaint'"
                " ELSE excluded.kind END,"
                " reason=excluded.reason, provider=excluded.provider,"
                " last_at=excluded.last_at, events=mail_suppressions.events+1",
                (email, kind, reason, provider, now, now))

    def suppressed(self, emails: list[str] | None = None) -> dict[str, dict]:
        """{address: row} for suppressed addresses, optionally among `emails`."""
        if emails is not None:
            wanted = sorted({e.strip().lower() for e in emails if e})
            if not wanted:
                return {}
            marks = ",".join("?" for _ in wanted)
            rows = self._query(f"SELECT * FROM mail_suppressions WHERE email IN ({marks})",
                               tuple(wanted))
        else:
            rows = self._query("SELECT * FROM mail_suppressions ORDER BY last_at DESC")
        return {r["email"]: r for r in rows}

    def clear_suppression(self, email: str, *, allow_complaint: bool = False) -> str:
        """Returns "ok", "not_found" or "complaint" (refused without allow_complaint)."""
        row = self.suppressed([email]).get(email.strip().lower())
        if row is None:
            return "not_found"
        if row["kind"] == "complaint" and not allow_complaint:
            return "complaint"
        with self._tx() as c:
            c.execute("DELETE FROM mail_suppressions WHERE email=?", (row["email"],))
        return "ok"

    def alert_already_sent(self, subscription_id: str) -> set[str]:
        return {r["item_id"] for r in self._query(
            "SELECT item_id FROM alert_sent WHERE subscription_id=?", (subscription_id,))}

    def mark_alert_sent(self, subscription_id: str, item_ids: list[str]) -> None:
        now = _now()
        with self._tx() as c:
            for item_id in item_ids:
                c.execute("INSERT INTO alert_sent (subscription_id, item_id, sent_at)"
                          " VALUES (?,?,?) ON CONFLICT (subscription_id, item_id)"
                          " DO NOTHING", (subscription_id, item_id, now))

    def touch_alert_subscription(self, subscription_id: str) -> None:
        with self._tx() as c:
            c.execute("UPDATE alert_subscriptions SET last_run_at=? WHERE tenant_id=?"
                      " AND subscription_id=?", (_now(), self.tenant_id, subscription_id))

    def log_alert_delivery(self, *, subscription_id: str, recipients: list[str],
                           subject: str, body_text: str, item_count: int,
                           status: str, detail: str = "") -> str:
        delivery_id = uuid.uuid4().hex[:12]
        with self._tx() as c:
            c.execute(
                "INSERT INTO alert_deliveries (delivery_id, tenant_id, subscription_id,"
                " created_at, recipients, subject, body_text, item_count, status, detail)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (delivery_id, self.tenant_id, subscription_id, _now(),
                 json.dumps(recipients), subject, body_text, item_count, status, detail))
        return delivery_id

    def alert_deliveries(self, subscription_id: str = "", limit: int = 30) -> list[dict]:
        sql = "SELECT * FROM alert_deliveries WHERE tenant_id=?"
        params: list = [self.tenant_id]
        if subscription_id:
            sql += " AND subscription_id=?"
            params.append(subscription_id)
        rows = self._query(sql + " ORDER BY created_at DESC LIMIT ?", (*params, limit))
        for r in rows:
            r["recipients"] = json.loads(r.get("recipients") or "[]")
        return rows

    # ------------------------------------------------ who agreed to be emailed
    def alert_recipients(self, subscription_id: str) -> dict[str, dict]:
        """{address: consent record} for a list's addresses that have one."""
        rows = self._query("SELECT * FROM alert_recipients WHERE subscription_id=?",
                           (subscription_id,))
        return {r["email"]: r for r in rows}

    def add_alert_recipient(self, subscription_id: str, email: str, status: str) -> dict:
        """Record an address as on a list, as `status`. One already recorded is
        left as it is: an unsubscribe is undone only by the person, from their
        own link (`set_opted_out`)."""
        email = email.strip().lower()
        existing = self.alert_recipients(subscription_id).get(email)
        if existing:
            return existing
        with self._tx() as c:
            # Another process may have recorded it first; theirs is kept.
            c.execute("INSERT INTO alert_recipients (subscription_id, email, tenant_id,"
                      " token, status, added_at) VALUES (?,?,?,?,?,?)"
                      " ON CONFLICT (subscription_id, email) DO NOTHING",
                      (subscription_id, email, self.tenant_id,
                       secrets.token_urlsafe(24), status, _now()))
        return self.alert_recipients(subscription_id)[email]

    def mark_alert_recipient_asked(self, subscription_id: str, email: str) -> None:
        with self._tx() as c:
            c.execute("UPDATE alert_recipients SET asked_at=? WHERE subscription_id=?"
                      " AND email=?", (_now(), subscription_id, email))

    def alert_recipient_last_asked(self, email: str) -> str:
        """When this address was last asked to confirm, for any list of any
        tenant, or "" if never: a request a day is the most anyone gets."""
        row = self._one("SELECT MAX(asked_at) AS asked FROM alert_recipients WHERE email=?",
                        (email,))
        return str((row or {}).get("asked") or "")

    def alert_recipients_asked_since(self, when: str) -> int:
        """Requests to confirm sent since `when`, by every tenant: the mail
        service's daily allowance is the site's, not one tenant's."""
        row = self._one("SELECT COUNT(*) AS n FROM alert_recipients WHERE asked_at >= ?",
                        (when,))
        return int(row["n"]) if row else 0

    def alert_recipient_by_token(self, token: str) -> dict | None:
        """Whichever tenant's it is: the token is the whole of the authority to
        confirm, or unsubscribe, that one address on that one list."""
        return self._one("SELECT * FROM alert_recipients WHERE token=?", (token,))

    def confirm_alert_recipient(self, token: str) -> dict | None:
        """The person agreed, from the link in their request to confirm. An
        address that has since unsubscribed is left unsubscribed."""
        row = self.alert_recipient_by_token(token)
        if not row or row["status"] != "pending":
            return row
        with self._tx() as c:
            c.execute("UPDATE alert_recipients SET status='confirmed', answered_at=?"
                      " WHERE token=? AND status='pending'", (_now(), token))
        return self.alert_recipient_by_token(token)

    def notices_for_entities(self, entity_keys: list[str], limit: int = 200) -> list[dict]:
        if not entity_keys:
            return []
        marks = ",".join("?" for _ in entity_keys)
        return self._query(
            f"SELECT * FROM notices WHERE tenant_id=? AND entity_key IN ({marks})"
            f" AND status IN ('pending','approved','drafted','sent')"
            f" ORDER BY created_at DESC LIMIT ?",
            (self.tenant_id, *entity_keys, limit))

    # --------------------------------------------------------- screening policy
    def screening_policy(self) -> dict:
        """The tenant's stored policy as a dict, or {} for the defaults."""
        row = self._one("SELECT policy FROM screening_policy WHERE tenant_id=?",
                        (self.tenant_id,))
        if not row:
            return {}
        try:
            return json.loads(row["policy"]) or {}
        except (ValueError, TypeError):
            log.warning("screening policy for %s is unreadable; using defaults",
                        self.tenant_id)
            return {}

    def set_screening_policy(self, policy: dict, updated_by: str = "") -> None:
        with self._tx() as c:
            c.execute(
                "INSERT INTO screening_policy (tenant_id, policy, updated_by, updated_at)"
                " VALUES (?,?,?,?) ON CONFLICT (tenant_id) DO UPDATE SET"
                " policy=excluded.policy, updated_by=excluded.updated_by,"
                " updated_at=excluded.updated_at",
                (self.tenant_id, json.dumps(policy), updated_by, _now()))

    def clear_screening_policy(self) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM screening_policy WHERE tenant_id=?", (self.tenant_id,))

    def get_notice(self, notice_id: str) -> dict | None:
        return self._one("SELECT * FROM notices WHERE notice_id=? AND tenant_id=?",
                         (notice_id, self.tenant_id))

    def list_notices(self, status: str = "", limit: int = 50) -> list[dict]:
        if status:
            return self._query("SELECT * FROM notices WHERE tenant_id=? AND status=?"
                               " ORDER BY created_at DESC LIMIT ?",
                               (self.tenant_id, status, limit))
        return self._query("SELECT * FROM notices WHERE tenant_id=?"
                           " ORDER BY created_at DESC LIMIT ?", (self.tenant_id, limit))

    def decide_notice(self, notice_id: str, status: str, decided_by: str,
                      note: str = "", body_text: str = "") -> str:
        """Record an approve or reject. Returns "ok", "not_found" or "already_decided".

        A decision is final. Letting a rejected notice be approved afterwards
        would make the rejection — the only labelled false-positive data the tool
        gets — quietly untrue, and would let a second reviewer overrule the first
        with no record that they had.

        An edited body keeps the generated text alongside it. What the tool
        wrote and what a person sent are different claims, and the gap between
        them is exactly what someone asks about when a notice is challenged.
        """
        existing = self.get_notice(notice_id)
        if existing is None:
            return "not_found"
        if existing["status"] != "pending":
            return "already_decided"

        edited = bool(body_text) and body_text.strip() != (existing["body_text"] or "").strip()
        with self._tx() as c:
            # The status guard in the WHERE clause closes the race between two
            # reviewers deciding the same notice at once.
            if edited:
                c.execute("UPDATE notices SET status=?, decided_by=?, decided_at=?,"
                          " decision_note=?, body_text=?,"
                          " original_body_text=COALESCE(original_body_text, body_text)"
                          " WHERE notice_id=? AND tenant_id=? AND status='pending'",
                          (status, decided_by, _now(), note, body_text,
                           notice_id, self.tenant_id))
            else:
                c.execute("UPDATE notices SET status=?, decided_by=?, decided_at=?,"
                          " decision_note=?"
                          " WHERE notice_id=? AND tenant_id=? AND status='pending'",
                          (status, decided_by, _now(), note, notice_id, self.tenant_id))
            if c.rowcount() == 0:
                return "already_decided"
        return "ok"

    def record_notice_delivery(self, notice_id: str, status: str, *,
                               delivered_to: str = "", detail: str = "") -> str:
        """Record what happened when an approved notice was handed to Gmail.

        `status` is the delivery outcome: "drafted" or "sent" move the notice on,
        so it leaves the approved-but-undelivered pile; anything else ("rendered",
        "error") leaves it approved, with the reason kept, so it can be tried
        again once delivery is switched on or fixed.

        Returns "ok", "not_found" or "not_approved". Only an approved notice can
        be delivered — the guard is in the UPDATE as well, so a notice decided
        a moment ago by someone else cannot be sent from a stale read.
        """
        existing = self.get_notice(notice_id)
        if existing is None:
            return "not_found"
        if existing["status"] != "approved":
            return "not_approved"
        moved = status in ("drafted", "sent")
        with self._tx() as c:
            c.execute("UPDATE notices SET status=?, delivered_to=?, delivered_at=?,"
                      " delivery_detail=?"
                      " WHERE notice_id=? AND tenant_id=? AND status='approved'",
                      (status if moved else "approved", delivered_to or None,
                       _now() if moved else None, detail[:1000],
                       notice_id, self.tenant_id))
            if c.rowcount() == 0:
                return "not_approved"
        return "ok"

    def log_notice_send(self, notice_id: str, *, role: str, recipient: str, via: str,
                        status: str, detail: str = "", sent_by: str = "") -> str:
        # Ordered by time to the microsecond: two sends in the same second —
        # the officer's and a copy — are listed in the order they were made.
        send_id = f"{time.time_ns() // 1000:014x}{uuid.uuid4().hex[:6]}"
        with self._tx() as c:
            c.execute("INSERT INTO notice_sends (send_id, tenant_id, notice_id, role,"
                      " recipient, via, status, detail, sent_by, sent_at)"
                      " VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (send_id, self.tenant_id, notice_id, role, recipient, via or "",
                       status, detail[:1000], sent_by, _now()))
        return send_id

    def notice_sends(self, notice_ids: list[str]) -> dict[str, list[dict]]:
        """{notice id: its sends, oldest first} for the notices asked about."""
        if not notice_ids:
            return {}
        marks = ",".join("?" for _ in notice_ids)
        out: dict[str, list[dict]] = {}
        for r in self._query(f"SELECT * FROM notice_sends WHERE tenant_id=? AND notice_id"
                             f" IN ({marks}) ORDER BY sent_at, send_id",
                             (self.tenant_id, *notice_ids)):
            out.setdefault(r["notice_id"], []).append(r)
        return out

    # ------------------------------------------------- emailed portfolios
    def log_portfolio_email(self, sender: str, portfolio_name: str, recipients: list[str],
                            status: str, detail: str = "") -> None:
        with self._tx() as c:
            c.execute("INSERT INTO portfolio_emails (email_id, tenant_id, sender,"
                      " portfolio_name, recipients, status, detail, sent_at)"
                      " VALUES (?,?,?,?,?,?,?,?)",
                      (uuid.uuid4().hex[:12], self.tenant_id, sender, portfolio_name,
                       json.dumps(recipients), status, detail[:1000], _now()))

    def portfolio_emails_since(self, sender: str, when: str) -> int:
        """Addresses `sender` has emailed portfolios to since `when`."""
        rows = self._query("SELECT recipients FROM portfolio_emails WHERE sender=? AND"
                           " sent_at >= ?", (sender, when))
        return sum(len(json.loads(r["recipients"] or "[]")) for r in rows)

    def undelivered_notices(self, limit: int = 200) -> list[dict]:
        """Approved notices that have not yet become a Gmail draft or a send."""
        return self._query("SELECT * FROM notices WHERE tenant_id=? AND status='approved'"
                           " ORDER BY decided_at, created_at LIMIT ?",
                           (self.tenant_id, limit))

    def notice_edits(self, notice: dict) -> dict | None:
        """What a reviewer changed, as diff lines. None if the text is as generated."""
        original = notice.get("original_body_text")
        if not original:
            return None
        lines, added, removed = _unified(original, notice.get("body_text") or "")
        return {"lines": lines, "stats": {"added": added, "removed": removed}}

    # ---------------------------------------------------------- dispositions
    VERDICTS = ("true_positive", "false_positive", "unclear")

    def record_disposition(self, *, signal_id: str, entity_key: str, rule_id: str,
                           verdict: str, category: str = "", severity: str = "",
                           note: str = "", decided_by: str = "", run_id: str = "") -> None:
        """Record what a reviewer concluded about one signal.

        Re-deciding replaces the previous verdict: a reviewer who looks again
        and changes their mind is producing better data, not a second data
        point. Notice decisions are final because they are actions; these are
        judgements, and judgements can be revised.
        """
        if verdict not in self.VERDICTS:
            raise ValueError(f"verdict must be one of {self.VERDICTS}, got {verdict!r}")
        with self._tx() as c:
            c.execute(
                "INSERT INTO dispositions (tenant_id, signal_id, entity_key, rule_id,"
                " category, severity, verdict, note, decided_by, decided_at, run_id)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT (tenant_id, signal_id, entity_key) DO UPDATE SET"
                " verdict=excluded.verdict, note=excluded.note,"
                " decided_by=excluded.decided_by, decided_at=excluded.decided_at",
                (self.tenant_id, signal_id, entity_key.upper(), rule_id, category,
                 severity, verdict, note, decided_by, _now(), run_id))

    def dispositions_for_entity(self, entity_key: str) -> dict[str, dict]:
        rows = self._query("SELECT * FROM dispositions WHERE tenant_id=? AND entity_key=?",
                           (self.tenant_id, entity_key.upper()))
        return {r["signal_id"]: r for r in rows}

    def rule_precision(self) -> list[dict]:
        """Per-rule precision, for deciding which rules earn their place.

        `unclear` is counted but kept out of the precision denominator: a
        reviewer who could not tell has not said the rule was wrong, and
        folding that into a score would quietly punish rules that raise
        genuinely hard questions.
        """
        fired = {r["rule_id"]: r["n"] for r in self._query(
            "SELECT rule_id, COUNT(*) AS n FROM dispositions WHERE tenant_id=?"
            " GROUP BY rule_id", (self.tenant_id,))}
        rows = self._query(
            "SELECT rule_id, verdict, COUNT(*) AS n, MAX(category) AS category"
            " FROM dispositions WHERE tenant_id=? GROUP BY rule_id, verdict",
            (self.tenant_id,))

        by_rule: dict[str, dict] = {}
        for r in rows:
            entry = by_rule.setdefault(r["rule_id"], {
                "rule_id": r["rule_id"], "category": r["category"],
                "true_positive": 0, "false_positive": 0, "unclear": 0})
            entry[r["verdict"]] = r["n"]

        out = []
        for entry in by_rule.values():
            judged = entry["true_positive"] + entry["false_positive"]
            entry["reviewed"] = fired.get(entry["rule_id"], 0)
            entry["precision"] = (round(entry["true_positive"] / judged, 3)
                                  if judged else None)
            out.append(entry)
        # Worst first: the point of the page is finding rules to retire.
        return sorted(out, key=lambda e: (e["precision"] if e["precision"] is not None
                                          else 2, -e["reviewed"]))

    # ------------------------------------------------------------ rule settings
    def rule_settings(self) -> dict[str, dict]:
        """Tenant overrides, keyed by rule id. Absent means engine defaults."""
        rows = self._query("SELECT * FROM rule_settings WHERE tenant_id=?",
                           (self.tenant_id,))
        return {r["rule_id"]: {"enabled": bool(r["enabled"]),
                               "weight": float(r["weight"]),
                               "note": r["note"] or "",
                               "decided_by": r["decided_by"] or "",
                               "updated_at": r["updated_at"]} for r in rows}

    def set_rule_setting(self, rule_id: str, *, enabled: bool = True,
                         weight: float = 1.0, note: str = "",
                         decided_by: str = "") -> dict:
        weight = max(0.0, min(5.0, float(weight)))
        with self._tx() as c:
            c.execute(
                "INSERT INTO rule_settings (tenant_id, rule_id, enabled, weight, note,"
                " decided_by, updated_at) VALUES (?,?,?,?,?,?,?)"
                " ON CONFLICT (tenant_id, rule_id) DO UPDATE SET"
                " enabled=excluded.enabled, weight=excluded.weight, note=excluded.note,"
                " decided_by=excluded.decided_by, updated_at=excluded.updated_at",
                (self.tenant_id, rule_id, 1 if enabled else 0, weight, note,
                 decided_by, _now()))
        return self.rule_settings().get(rule_id, {})

    def clear_rule_setting(self, rule_id: str) -> None:
        """Back to the engine default, which is not the same as weight 1.0 —
        it removes the row, so a later change to the default takes effect."""
        with self._tx() as c:
            c.execute("DELETE FROM rule_settings WHERE tenant_id=? AND rule_id=?",
                      (self.tenant_id, rule_id))

    def rules_seen(self, limit_findings: int = 300) -> dict[str, str]:
        """Rule ids that have actually fired here, mapped to their category.

        The engine's rule ids are string literals inside the rule functions and
        cannot be enumerated reliably, so the catalogue is built from what has
        been observed rather than from a hand-maintained list that would drift.
        """
        rows = self._query("SELECT payload FROM findings WHERE tenant_id=?"
                           " ORDER BY id DESC LIMIT ?", (self.tenant_id, limit_findings))
        seen: dict[str, str] = {}
        for r in rows:
            try:
                payload = json.loads(r["payload"])
            except (ValueError, TypeError):
                continue
            for s in payload.get("signals", []):
                rule_id = s.get("rule_id")
                if rule_id:
                    seen.setdefault(rule_id, s.get("category") or "")
        return seen

    # --------------------------------------------------------- entity identity
    LINK_STATUSES = ("auto", "confirmed", "rejected")

    def keys_followed_further(self, entity_keys: list[str]) -> list[str]:
        """Of these contractors, those with more to follow than notices: an SEC
        record a person confirmed, or a fund watch. Two queries, however many
        are asked about — for an alert list on a whole office."""
        wanted = {k.upper() for k in entity_keys if k}
        rows = self._query("SELECT entity_key FROM entity_links WHERE tenant_id=? AND"
                           " status='confirmed'", (self.tenant_id,))
        rows += self._query("SELECT entity_key FROM vehicle_watches WHERE tenant_id=?",
                            (self.tenant_id,))
        return sorted({r["entity_key"].upper() for r in rows} & wanted)

    def get_entity_link(self, entity_key: str) -> dict | None:
        return self._one("SELECT * FROM entity_links WHERE tenant_id=? AND entity_key=?",
                         (self.tenant_id, entity_key.upper()))

    def record_auto_link(self, entity_key: str, *, entity_name: str = "", uei: str = "",
                         cik: str = "", matched_title: str = "",
                         confidence: float = 0.0) -> None:
        """Remember what the name matcher concluded.

        Never overwrites a human decision. A reviewer who has confirmed or
        rejected a mapping has supplied better information than a similarity
        score, and a later run finding a different name match must not quietly
        undo that.
        """
        existing = self.get_entity_link(entity_key)
        if existing and existing["status"] in ("confirmed", "rejected"):
            return
        with self._tx() as c:
            c.execute(
                "INSERT INTO entity_links (tenant_id, entity_key, entity_name, uei,"
                " cik, matched_title, confidence, status, source, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT (tenant_id, entity_key) DO UPDATE SET"
                " entity_name=excluded.entity_name, uei=excluded.uei,"
                " cik=excluded.cik, matched_title=excluded.matched_title,"
                " confidence=excluded.confidence, updated_at=excluded.updated_at",
                (self.tenant_id, entity_key.upper(), entity_name, uei, cik,
                 matched_title, float(confidence or 0.0), "auto",
                 "edgar_name_match", _now()))

    def forget_auto_link(self, tenant_id: str, entity_key: str, cik: str) -> bool:
        """Take the registrant out of a link the name matcher made, when the
        rules now would not make it (risk/rescore.py), so the contractor's
        page stops offering it to confirm. A person's decision is never
        touched, nor a link that has since moved to another registrant; the
        next screen decides afresh."""
        with self._tx() as c:
            c.execute("UPDATE entity_links SET cik='', updated_at=? WHERE tenant_id=?"
                      " AND entity_key=? AND status='auto' AND cik=?",
                      (_now(), tenant_id, entity_key.upper(), cik))
            return c.rowcount() == 1

    def set_entity_link(self, entity_key: str, *, status: str, cik: str | None = None,
                        note: str = "", decided_by: str = "",
                        matched_title: str = "") -> dict:
        """Record a human decision about who this contractor is.

        `rejected` is not merely "unconfirmed": it means no SEC registrant has
        been identified, and the screen must stop attributing filings to this
        contractor until someone says otherwise.
        """
        if status not in self.LINK_STATUSES:
            raise ValueError(f"status must be one of {self.LINK_STATUSES}, got {status!r}")

        existing = self.get_entity_link(entity_key) or {}
        new_cik = "" if status == "rejected" else (
            cik if cik is not None else existing.get("cik") or "")
        with self._tx() as c:
            c.execute(
                "INSERT INTO entity_links (tenant_id, entity_key, entity_name, uei,"
                " cik, matched_title, confidence, status, source, note, decided_by,"
                " updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT (tenant_id, entity_key) DO UPDATE SET"
                " cik=excluded.cik, status=excluded.status, note=excluded.note,"
                " matched_title=excluded.matched_title,"
                " decided_by=excluded.decided_by, source=excluded.source,"
                " updated_at=excluded.updated_at",
                (self.tenant_id, entity_key.upper(), existing.get("entity_name", ""),
                 existing.get("uei", ""), new_cik,
                 matched_title or existing.get("matched_title", ""),
                 existing.get("confidence") or 0.0, status, "manual", note,
                 decided_by, _now()))
        return self.get_entity_link(entity_key)

    def entity_links(self, status: str = "", limit: int = 200) -> list[dict]:
        """Resolutions, least confident first — that is the review queue."""
        if status:
            return self._query(
                "SELECT * FROM entity_links WHERE tenant_id=? AND status=?"
                " ORDER BY confidence ASC, entity_name LIMIT ?",
                (self.tenant_id, status, limit))
        return self._query(
            "SELECT * FROM entity_links WHERE tenant_id=?"
            " ORDER BY status, confidence ASC LIMIT ?", (self.tenant_id, limit))

    # ------------------------------------------------------------ watchlists
    def create_watchlist(self, name: str, params: dict,
                         policy: dict | None = None) -> str:
        watchlist_id = uuid.uuid4().hex[:12]
        with self._tx() as c:
            c.execute("INSERT INTO watchlists (watchlist_id, tenant_id, name, params,"
                      " active, created_at, policy) VALUES (?,?,?,?,?,?,?)",
                      (watchlist_id, self.tenant_id, name,
                       json.dumps(params, default=str), 1, _now(),
                       json.dumps(policy) if policy else None))
        return watchlist_id

    def get_watchlist(self, watchlist_id: str) -> dict | None:
        return self._one("SELECT * FROM watchlists WHERE watchlist_id=? AND tenant_id=?",
                         (watchlist_id, self.tenant_id))

    def watchlist_policy(self, watchlist_id: str) -> dict | None:
        """The settings this watchlist overrides, or None to follow the tenant."""
        row = self.get_watchlist(watchlist_id)
        if not row or not row.get("policy"):
            return None
        try:
            return json.loads(row["policy"]) or None
        except (ValueError, TypeError):
            return None

    def set_watchlist_policy(self, watchlist_id: str, policy: dict | None) -> bool:
        if self.get_watchlist(watchlist_id) is None:
            return False
        with self._tx() as c:
            c.execute("UPDATE watchlists SET policy=? WHERE watchlist_id=? AND tenant_id=?",
                      (json.dumps(policy) if policy else None, watchlist_id,
                       self.tenant_id))
        return True

    def list_watchlists(self, active_only: bool = False) -> list[dict]:
        sql = "SELECT * FROM watchlists WHERE tenant_id=?"
        if active_only:
            sql += " AND active=1"
        return self._query(sql + " ORDER BY created_at DESC", (self.tenant_id,))

    def note_job(self, job: str, status: str, worked: bool = False) -> None:
        """A scheduled job called: when, what it was told, and — if it got
        something done — that it worked now."""
        now = _now()
        with self._tx() as c:
            c.execute("INSERT INTO job_calls (job, asked_at, status, worked_at)"
                      " VALUES (?,?,?,?) ON CONFLICT (job) DO UPDATE SET"
                      " asked_at=excluded.asked_at, status=excluded.status,"
                      " worked_at=COALESCE(excluded.worked_at, job_calls.worked_at)",
                      (job, now, status, now if worked else None))

    def job_calls(self) -> dict[str, dict]:
        """{job: its last call}, for /health and the system check."""
        return {r["job"]: r for r in self._query("SELECT * FROM job_calls")}

    def save_person_matches(self, entity_key: str, matches: dict[str, dict]) -> None:
        """{person_id: what the lists gave} for a contractor's people, as this
        screen found them; what an earlier screen found goes."""
        now = _now()
        with self._tx() as c:
            c.execute("DELETE FROM person_matches WHERE tenant_id=? AND entity_key=?",
                      (self.tenant_id, entity_key))
            for person_id, payload in matches.items():
                c.execute("INSERT INTO person_matches (tenant_id, entity_key, person_id,"
                          " payload, screened_at) VALUES (?,?,?,?,?)",
                          (self.tenant_id, entity_key, person_id,
                           json.dumps(payload, default=str), now))

    def person_matches(self, entity_key: str) -> dict[str, dict]:
        out = {}
        for r in self._query("SELECT person_id, payload, screened_at FROM person_matches"
                             " WHERE tenant_id=? AND entity_key=?",
                             (self.tenant_id, entity_key)):
            try:
                out[r["person_id"]] = {**json.loads(r["payload"]),
                                       "screened_at": r["screened_at"]}
            except (TypeError, ValueError):
                continue
        return out

    def save_financials(self, entity_key: str, payload: dict) -> None:
        with self._tx() as c:
            c.execute("INSERT INTO entity_financials (tenant_id, entity_key, payload,"
                      " computed_at) VALUES (?,?,?,?) ON CONFLICT (tenant_id, entity_key)"
                      " DO UPDATE SET payload=excluded.payload,"
                      " computed_at=excluded.computed_at",
                      (self.tenant_id, entity_key, json.dumps(payload, default=str), _now()))

    def financials(self, entity_key: str) -> dict | None:
        """The last screen's reading of the contractor's finances, while the
        contractor is still tied to the registrant they were read from.

        A link rejected, confirmed to another registrant, or no longer made
        leaves the reading in place until a screen replaces it, and a screen
        with no SEC record reads none: shown regardless, it is another
        company's statements on this contractor's page.
        """
        row = self._one("SELECT payload, computed_at FROM entity_financials WHERE"
                        " tenant_id=? AND entity_key=?", (self.tenant_id, entity_key))
        if not row:
            return None
        try:
            found = {**json.loads(row["payload"]), "computed_at": row["computed_at"]}
        except (TypeError, ValueError):
            return None
        link = self.get_entity_link(entity_key)
        if link is not None and found.get("cik") and \
                (link.get("cik") or "").zfill(10) != str(found["cik"]).zfill(10):
            return None
        return found

    # ------------------------------------------------------ reference data
    def claim_reference_refresh(self, kind: str, tried_before: str) -> bool:
        """Whether this caller may rebuild `kind` now: no one has tried since
        `tried_before`. Marks the try, so two instances never both build."""
        with self._tx() as c:
            c.execute("INSERT INTO reference_data (kind) VALUES (?)"
                      " ON CONFLICT (kind) DO NOTHING", (kind,))
            c.execute("UPDATE reference_data SET tried_at=? WHERE kind=? AND"
                      " (tried_at IS NULL OR tried_at < ?)", (_now(), kind, tried_before))
            return c.rowcount() == 1

    def save_reference_data(self, kind: str, version: str, payload: str,
                            note: str = "") -> None:
        now = _now()
        with self._tx() as c:
            c.execute("INSERT INTO reference_data (kind, version, payload, built_at, tried_at,"
                      " note) VALUES (?,?,?,?,?,?) ON CONFLICT (kind) DO UPDATE SET"
                      " version=excluded.version, payload=excluded.payload,"
                      " built_at=excluded.built_at, note=excluded.note",
                      (kind, version, payload, now, now, note))

    def touch_reference_data(self, kind: str) -> None:
        """The stored copy is still current: only when it was checked moves."""
        now = _now()
        with self._tx() as c:
            c.execute("UPDATE reference_data SET built_at=?, tried_at=? WHERE kind=?",
                      (now, now, kind))

    def note_reference_data(self, kind: str, note: str) -> None:
        """Why the last try did not build it; what was built before stays."""
        with self._tx() as c:
            c.execute("UPDATE reference_data SET note=? WHERE kind=?", (note, kind))

    def reference_data_info(self, kind: str) -> dict | None:
        """Its version, when built and last tried, and the note — not the data."""
        return self._one("SELECT version, built_at, tried_at, note FROM reference_data"
                         " WHERE kind=?", (kind,))

    def reference_data(self, kind: str) -> dict | None:
        row = self._one("SELECT version, payload, built_at FROM reference_data WHERE kind=?"
                        " AND payload IS NOT NULL", (kind,))
        if not row:
            return None
        try:
            return {**row, "payload": json.loads(row["payload"])}
        except (TypeError, ValueError):
            return None

    def rate_count(self, bucket: str, visitor: str, period: str) -> int:
        row = self._one("SELECT n FROM rate_counts WHERE bucket=? AND visitor=? AND period=?",
                        (bucket, visitor, period))
        return int(row["n"]) if row else 0

    def rate_add(self, bucket: str, counts: list[tuple[str, str]], prune_before: str) -> None:
        """One more for each (visitor, period); and rows for periods before
        `prune_before` go."""
        with self._tx() as c:
            for visitor, period in counts:
                c.execute("INSERT INTO rate_counts (bucket, visitor, period, n) VALUES"
                          " (?,?,?,1) ON CONFLICT (bucket, visitor, period) DO UPDATE SET"
                          " n=rate_counts.n+1", (bucket, visitor, period))
            c.execute("DELETE FROM rate_counts WHERE period < ?", (prune_before,))

    def all_active_watchlists(self) -> list[dict]:
        """Every tenant's active watchlists — for the scheduler, not the API."""
        return self._query("SELECT * FROM watchlists WHERE active=1 ORDER BY tenant_id")

    # The condition for a watchlist being due: not run since `before`, or —
    # one with a backlog — not run in the last few minutes and under its runs
    # for the day.
    _DUE = ("active=1 AND (last_run_at IS NULL OR last_run_at < ? OR (backlog=1 AND"
            " last_run_at < ? AND (runs_day IS NULL OR runs_day <> ? OR runs_today < ?)))")

    def watchlists_due(self, before: str, *, catch_up_before: str = "", today: str = "",
                       runs_per_day: int = 0) -> list[dict]:
        """Every tenant's active watchlists due a run, oldest first — for the
        daily sweep, which covers every workspace. One catching up on a whole
        office is due again `catch_up_before`, up to `runs_per_day` a day."""
        return self._query(
            f"SELECT * FROM watchlists WHERE {self._DUE}"
            " ORDER BY last_run_at IS NOT NULL, last_run_at, watchlist_id",
            (before, catch_up_before or before, today, runs_per_day))

    def claim_watchlist_run(self, watchlist_id: str, before: str, *,
                            catch_up_before: str = "", today: str = "",
                            runs_per_day: int = 0) -> bool:
        """Mark a watchlist as run now, unless it is no longer due: two sweeps
        at once must not screen the same list twice. Counts the day's runs."""
        with self._tx() as c:
            c.execute(
                f"UPDATE watchlists SET last_run_at=?, runs_today=CASE WHEN runs_day=?"
                f" THEN runs_today + 1 ELSE 1 END, runs_day=? WHERE watchlist_id=? AND"
                f" {self._DUE}",
                (_now(), today, today, watchlist_id, before, catch_up_before or before,
                 today, runs_per_day))
            return c.rowcount() == 1

    def set_watchlist_backlog(self, watchlist_id: str, backlog: bool) -> None:
        with self._tx() as c:
            c.execute("UPDATE watchlists SET backlog=? WHERE watchlist_id=?",
                      (1 if backlog else 0, watchlist_id))

    def alert_workspaces_due(self, before: str) -> list[str]:
        """Workspaces with an active alert list not checked since `before`."""
        rows = self._query(
            "SELECT tenant_id, MIN(COALESCE(last_run_at, '')) AS oldest FROM"
            " alert_subscriptions WHERE active=1 AND (last_run_at IS NULL OR"
            " last_run_at < ?) GROUP BY tenant_id ORDER BY oldest, tenant_id", (before,))
        return [r["tenant_id"] for r in rows]

    def set_watchlist_active(self, watchlist_id: str, active: bool) -> bool:
        if self._one("SELECT watchlist_id FROM watchlists WHERE watchlist_id=?"
                     " AND tenant_id=?", (watchlist_id, self.tenant_id)) is None:
            return False
        with self._tx() as c:
            c.execute("UPDATE watchlists SET active=? WHERE watchlist_id=? AND tenant_id=?",
                      (1 if active else 0, watchlist_id, self.tenant_id))
        return True

    def mark_watchlist_run(self, watchlist_id: str, run_id: str) -> None:
        with self._tx() as c:
            c.execute("UPDATE watchlists SET last_run_at=?, last_run_id=?"
                      " WHERE watchlist_id=?", (_now(), run_id, watchlist_id))


    # -------------------------------------------------------------- contracts
    # Fields whose movement between screens is worth recording. Amounts and
    # dates move on ordinary modifications and would drown the interesting
    # ones; these describe *who* holds the award and *where they are*.
    WATCHED_FIELDS = (
        ("entity_key", "contractor"),
        ("entity_name", "contractor name"),
        ("recipient_uei", "UEI"),
        ("country_of_incorporation", "country of incorporation"),
        ("recipient_country", "registered address country"),
        ("foreign_owned", "FPDS foreign-owned flag"),
        ("ko_email", "contracting officer"),
    )

    def save_contract(self, contract, run_id: str, entity_key: str) -> list[dict]:
        """Index one award so it can be searched, and report what moved.

        The finding payload already carries its contracts, but as JSON — you
        cannot search inside it, which is the whole reason this table exists.

        Returns the changes observed against the stored row, oldest state to
        newest. A first sighting returns nothing: there is no transition, and
        calling a baseline a change is the mistake the document side of this
        tool already takes care to avoid.
        """
        key = (contract.piid or contract.award_id or "").strip()
        if not key:
            return []
        o = contract.officer
        changes = self._contract_changes(key, contract, entity_key, run_id)
        with self._tx() as c:
            c.execute(
                "INSERT INTO contracts (tenant_id, contract_key, run_id, piid, award_id,"
                " entity_key, entity_name, agency, sub_agency, amount, start_date,"
                " end_date, naics_description, psc_description, description,"
                " solicitation_id, recipient_uei, recipient_country,"
                " country_of_incorporation, foreign_owned, foreign_funding, ko_name,"
                " ko_email, ko_source, ko_confidence, ip_clauses, source_url,"
                " is_subaward, prime_award_id, prime_recipient_name, office_id,"
                " office_name, sole_proprietor, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                # Every column except the identity of the row — see
                # CONTRACT_UPDATE_CLAUSE. The list used to carry entity_name
                # but not entity_key, uei or country_of_incorporation, so an
                # award that changed hands kept the old contractor's key under
                # the new contractor's name, and an entity whose incorporation
                # country moved to a covered nation went on reading as it did
                # the first time it was seen. Those are the fields a FOCI
                # screen exists to watch.
                " ON CONFLICT (tenant_id, contract_key) DO UPDATE SET "
                + CONTRACT_UPDATE_CLAUSE,
                (self.tenant_id, key, run_id, contract.piid, contract.award_id,
                 entity_key, contract.recipient_name, contract.awarding_agency,
                 contract.awarding_sub_agency, float(contract.award_amount or 0),
                 contract.start_date, contract.end_date, contract.naics_description,
                 contract.psc_description, contract.description,
                 contract.solicitation_id, contract.recipient_uei,
                 contract.recipient_country, contract.country_of_incorporation,
                 1 if contract.foreign_owned_and_located else 0,
                 contract.foreign_funding, o.name, o.email, o.source, o.confidence,
                 json.dumps(contract.ip_clause_hits or []), contract.source_url,
                 1 if contract.is_subaward else 0, contract.prime_award_id,
                 contract.prime_recipient_name,
                 getattr(contract, "contracting_office_id", "") or "",
                 getattr(contract, "contracting_office_name", "") or "",
                 {True: "yes", False: "no"}.get(getattr(contract, "is_sole_proprietor", None),
                                                 ""),
                 _now()))
        return changes

    # ------------------------------------------------------ whole offices
    # A watch on a scope (scopes.py): every contractor its awards name.

    def scope_index_rows(self, scope_id: str) -> list[dict]:
        return self._query("SELECT * FROM scope_index WHERE tenant_id=? AND scope=?"
                           " ORDER BY month DESC, query", (self.tenant_id, scope_id))

    def save_scope_index(self, scope_id: str, month: str, query: int, *,
                         next_start: int, done: bool, awards: int) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT INTO scope_index (tenant_id, scope, month, query, next_start, done,"
                " awards, fetched_at) VALUES (?,?,?,?,?,?,?,?)"
                " ON CONFLICT (tenant_id, scope, month, query) DO UPDATE SET"
                " next_start=excluded.next_start, done=excluded.done,"
                " awards=scope_index.awards + excluded.awards,"
                " fetched_at=excluded.fetched_at",
                (self.tenant_id, scope_id, month, query, next_start, 1 if done else 0,
                 awards, _now()))

    def reopen_scope_index(self, scope_id: str, month: str, query: int) -> None:
        """Read a month again from its first page: DoD publishes late."""
        with self._tx() as c:
            c.execute("UPDATE scope_index SET next_start=0, done=0, awards=0 WHERE"
                      " tenant_id=? AND scope=? AND month=? AND query=?",
                      (self.tenant_id, scope_id, month, query))

    def screened_before(self, entity_key: str) -> bool:
        """Whether this contractor has had a full screen here: one recorded as
        such, a finding, or a filing read for it. Awards read for a whole
        office do not count — the firm has not been looked at yet."""
        key = (entity_key or "").strip().upper()
        if not key:
            return False
        for table in ("entity_screens", "findings", "entity_documents"):
            if self._one(f"SELECT 1 AS found FROM {table} WHERE tenant_id=? AND"
                         f" entity_key=? LIMIT 1", (self.tenant_id, key)):
                return True
        return False

    def mark_entity_screened(self, entity_key: str, unread: list[str] | None = None) -> None:
        """Screened now, under the current rules (`scopes.RULES_VERSION`).
        `unread`: the sources the screen could not read — [] for none; None
        when no screen was made, or what it read is not known."""
        with self._tx() as c:
            c.execute("INSERT INTO entity_screens (tenant_id, entity_key, screened_at,"
                      " rules_version, unread) VALUES (?,?,?,?,?)"
                      " ON CONFLICT (tenant_id, entity_key)"
                      " DO UPDATE SET screened_at=excluded.screened_at,"
                      " rules_version=excluded.rules_version, unread=excluded.unread",
                      (self.tenant_id, entity_key, _now(), RULES_VERSION,
                       None if unread is None else json.dumps(list(unread))))

    def screen_states(self, entity_keys: list[str]) -> dict[str, dict]:
        """{entity key: {screened, sole_proprietor, unread, screened_at}} for
        each key asked, in one statement however many.

        `screened`: screened here — a screen recorded, a finding ever made or
        a filing linked (as `screened_before`), not only awards read for a
        whole office. `sole_proprietor`: its awards say it is one, a person,
        whom the screen passes over (a whole office's run records it as
        screened, so it is not up to date again tomorrow). `unread`: the
        sources its last screen could not read; a screen recorded before
        November 2026 did not say, and is taken to have read them all."""
        keys = list(dict.fromkeys(k for k in entity_keys if k))
        out = {k: {"screened": False, "sole_proprietor": False, "unread": [],
                   "screened_at": None} for k in keys}
        for part in _chunked(keys, 200):
            marks = ",".join("?" * len(part))
            rows = self._query(
                f"SELECT entity_key, 'screen' AS kind, unread, screened_at FROM entity_screens"
                f" WHERE tenant_id=? AND entity_key IN ({marks})"
                f" UNION ALL SELECT DISTINCT entity_key, 'finding', NULL, NULL FROM findings"
                f" WHERE tenant_id=? AND entity_key IN ({marks})"
                f" UNION ALL SELECT DISTINCT entity_key, 'document', NULL, NULL"
                f" FROM entity_documents WHERE tenant_id=? AND entity_key IN ({marks})"
                f" UNION ALL SELECT DISTINCT entity_key, 'sole', NULL, NULL FROM contracts"
                f" WHERE tenant_id=? AND entity_key IN ({marks}) AND sole_proprietor='yes'",
                (self.tenant_id, *part) * 4)
            for r in rows:
                state = out[r["entity_key"]]
                if r["kind"] == "sole":
                    state["sole_proprietor"] = True
                    continue
                state["screened"] = True
                if r["kind"] == "screen":
                    state["unread"] = decode_unread(r["unread"]) or []
                    state["screened_at"] = r["screened_at"]
        return out

    def scope_entity_keys(self, scope) -> list[str]:
        clause, params = scope.sql()
        rows = self._query(f"SELECT DISTINCT entity_key FROM contracts WHERE tenant_id=?"
                           f" AND ({clause}) ORDER BY entity_key",
                           (self.tenant_id, *params))
        return [r["entity_key"] for r in rows]

    def scope_candidates(self, scope, screened_before: str, limit: int) -> list[dict]:
        """Contractors in a scope to screen next: never screened first, largest
        first; then those screened under earlier rules or before
        `screened_before`, longest ago first."""
        clause, params = scope.sql("c")
        return self._query(
            f"SELECT c.entity_key, MAX(c.entity_name) AS entity_name,"
            f" SUM(c.amount) AS obligated, s.screened_at FROM contracts c"
            f" LEFT JOIN entity_screens s ON s.tenant_id=c.tenant_id AND"
            f" s.entity_key=c.entity_key"
            f" WHERE c.tenant_id=? AND ({clause}) AND {_DUE}"
            f" GROUP BY c.entity_key, s.screened_at"
            f" ORDER BY (s.screened_at IS NOT NULL), s.screened_at, SUM(c.amount) DESC,"
            f" c.entity_key LIMIT ?",
            (self.tenant_id, *params, screened_before, RULES_VERSION, limit))

    def scope_due(self, scope, screened_before: str) -> int:
        """How many of a scope's contractors are due a screen: never screened,
        screened under earlier rules, or last screened before `screened_before`."""
        clause, params = scope.sql("c")
        row = self._one(
            f"SELECT COUNT(DISTINCT c.entity_key) AS n FROM contracts c"
            f" LEFT JOIN entity_screens s ON s.tenant_id=c.tenant_id AND"
            f" s.entity_key=c.entity_key"
            f" WHERE c.tenant_id=? AND ({clause}) AND {_DUE}",
            (self.tenant_id, *params, screened_before, RULES_VERSION)) or {}
        return int(row.get("n") or 0)

    _SEVERITY_RANK = ("CASE f.severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1"
                      " WHEN 'medium' THEN 2 WHEN 'low' THEN 3 WHEN 'info' THEN 4"
                      " ELSE 5 END")

    def scope_rows(self, scope, limit: int = 100, offset: int = 0) -> list[dict]:
        """A scope's contractors for its portfolio: the most serious latest
        finding first, then the largest; each with its awards and when it was
        last screened. One query, however many there are."""
        clause, params = scope.sql("c")
        return self._query(
            f"SELECT e.entity_key, e.entity_name, e.contract_count, e.obligated,"
            f" s.screened_at, f.severity, f.score, f.created_at AS finding_at"
            f" FROM (SELECT c.entity_key, MAX(c.entity_name) AS entity_name,"
            f" COUNT(*) AS contract_count, SUM(c.amount) AS obligated FROM contracts c"
            f" WHERE c.tenant_id=? AND ({clause}) GROUP BY c.entity_key) e"
            f" LEFT JOIN entity_screens s ON s.tenant_id=? AND s.entity_key=e.entity_key"
            f" LEFT JOIN findings f ON f.id=(SELECT MAX(id) FROM findings g WHERE"
            f" g.tenant_id=? AND g.entity_key=e.entity_key AND g.superseded_at IS NULL)"
            f" ORDER BY {self._SEVERITY_RANK}, e.obligated DESC, e.entity_key"
            f" LIMIT ? OFFSET ?",
            (self.tenant_id, *params, self.tenant_id, self.tenant_id, limit, offset))

    def rating_counts(self, scope=None) -> dict[str, int]:
        """How every contractor of a scope — or, with none, of the workspace —
        stands, counted: by the severity of its latest standing finding, or,
        with none, as "minimal risk" or "no findings" (`rating_word`, as its
        row says it). The counts add up to the contractors, so a chart of
        them agrees with the list under it. Six statements, however many
        contractors there are."""
        if scope is None:
            keys = [r["entity_key"] for r in self._query(
                "SELECT DISTINCT entity_key FROM contracts WHERE tenant_id=?",
                (self.tenant_id,))]
        else:
            keys = self.scope_entity_keys(scope)
        severity = {r["entity_key"]: r["severity"] for r in self._query(
            "SELECT entity_key, severity FROM findings WHERE id IN (SELECT MAX(id) FROM"
            " findings WHERE tenant_id=? AND superseded_at IS NULL GROUP BY entity_key)",
            (self.tenant_id,))}
        unread = {r["entity_key"]: decode_unread(r["unread"]) or [] for r in self._query(
            "SELECT entity_key, unread FROM entity_screens WHERE tenant_id=?",
            (self.tenant_id,))}

        def having(sql: str) -> set[str]:
            return {r["entity_key"] for r in self._query(sql, (self.tenant_id,))}
        found = having("SELECT DISTINCT entity_key FROM findings WHERE tenant_id=?")
        read = having("SELECT DISTINCT entity_key FROM entity_documents WHERE tenant_id=?")
        sole = having("SELECT DISTINCT entity_key FROM contracts WHERE tenant_id=?"
                      " AND sole_proprietor='yes'")
        if scope is None:
            # A contractor whose awards have all moved away keeps its finding.
            keys += [k for k in severity if k not in set(keys)]
        counts: dict[str, int] = {}
        for key in keys:
            word = rating_word(severity.get(key), {
                "screened": key in unread or key in found or key in read,
                "sole_proprietor": key in sole, "unread": unread.get(key) or []})
            counts[word] = counts.get(word, 0) + 1
        return counts

    def scope_summary(self, scope) -> dict:
        """How many contractors and awards a scope holds, how many contractors
        have been screened, and their latest findings by severity."""
        clause, params = scope.sql("c")
        head = self._one(
            f"SELECT COUNT(DISTINCT c.entity_key) AS contractors, COUNT(*) AS awards,"
            f" SUM(c.amount) AS obligated FROM contracts c WHERE c.tenant_id=? AND ({clause})",
            (self.tenant_id, *params)) or {}
        screened = self._one(
            f"SELECT COUNT(*) AS n FROM entity_screens s WHERE s.tenant_id=? AND"
            f" s.entity_key IN (SELECT c.entity_key FROM contracts c WHERE c.tenant_id=?"
            f" AND ({clause}))", (self.tenant_id, self.tenant_id, *params)) or {}
        rows = self._query(
            f"SELECT f.severity, COUNT(*) AS n FROM findings f WHERE f.id IN ("
            # Standing findings only, as every list of contractors has it: without
            # this the office's chart went on counting the 484 findings of 4
            # November that the rules have since retired (November 2026).
            f"SELECT MAX(g.id) FROM findings g WHERE g.tenant_id=? AND"
            f" g.superseded_at IS NULL AND g.entity_key IN"
            f" (SELECT c.entity_key FROM contracts c WHERE c.tenant_id=? AND ({clause}))"
            f" GROUP BY g.entity_key) GROUP BY f.severity",
            (self.tenant_id, self.tenant_id, *params))
        return {"contractors": int(head.get("contractors") or 0),
                "awards": int(head.get("awards") or 0),
                "obligated": float(head.get("obligated") or 0),
                "screened": int(screened.get("n") or 0),
                "severity": {r["severity"]: int(r["n"]) for r in rows if r["severity"]}}

    def _contract_changes(self, key: str, contract, entity_key: str,
                          run_id: str) -> list[dict]:
        """Diff the incoming award against the stored one, and record it."""
        existing = self._one(
            "SELECT * FROM contracts WHERE tenant_id=? AND contract_key=?",
            (self.tenant_id, key))
        if not existing:
            return []

        incoming = {
            "entity_key": entity_key,
            "entity_name": contract.recipient_name,
            "recipient_uei": contract.recipient_uei,
            "country_of_incorporation": contract.country_of_incorporation,
            "recipient_country": contract.recipient_country,
            "foreign_owned": 1 if contract.foreign_owned_and_located else 0,
            "ko_email": contract.officer.email,
        }

        changes: list[dict] = []
        now = _now()
        for field_name, label in self.WATCHED_FIELDS:
            old, new = existing.get(field_name), incoming.get(field_name)
            old_s = "" if old is None else str(old).strip()
            new_s = "" if new is None else str(new).strip()
            # A field the new record simply does not carry is missing data, not
            # a change. Reporting "country of incorporation: USA → (blank)" as
            # a movement would put a connector outage in front of a reviewer as
            # though the contractor had done something.
            if not new_s or old_s == new_s:
                continue
            changes.append({"contract_key": key, "field": field_name,
                            "label": label, "old": old_s, "new": new_s,
                            "piid": contract.piid or contract.award_id,
                            "observed_at": now})

        if changes:
            with self._tx() as c:
                for ch in changes:
                    c.execute(
                        "INSERT INTO contract_changes (tenant_id, contract_key,"
                        " entity_key, run_id, field, old_value, new_value, observed_at)"
                        " VALUES (?,?,?,?,?,?,?,?)",
                        (self.tenant_id, key, entity_key, run_id, ch["field"],
                         ch["old"], ch["new"], now))
        return changes

    def contract_changes(self, entity_key: str = "", run_id: str = "",
                         limit: int = 100) -> list[dict]:
        sql = "SELECT * FROM contract_changes WHERE tenant_id=?"
        params: list = [self.tenant_id]
        if entity_key:
            sql += " AND entity_key=?"
            params.append(entity_key)
        if run_id:
            sql += " AND run_id=?"
            params.append(run_id)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        rows = self._query(sql, tuple(params))
        labels = dict(self.WATCHED_FIELDS)
        for r in rows:
            r["label"] = labels.get(r["field"], r["field"])
        return rows

    def contract_change_events(self, entity_key: str, limit: int = 50) -> list[dict]:
        """What moved in this contractor's award record, one row per event.

        Two things `contract_changes` alone gets wrong for a contractor's page.

        A change is filed under the contractor that holds the award *now*, so
        a novation from A to B appeared only on B's page — and A, the side
        that lost the work, showed nothing. Here a contractor also sees awards
        whose previous holder it was, marked as departed.

        And one event recorded per award reads as many events. A contractor
        that re-registers in another country does so once, but with twelve
        awards it showed twelve identical rows. Rows from the same screen with
        the same field and the same before and after are one event here,
        carrying the awards it touched.
        """
        key = entity_key.upper().strip()
        rows = self._query(
            "SELECT * FROM contract_changes WHERE tenant_id=?"
            " AND (entity_key=? OR (field='entity_key' AND old_value=?))"
            " ORDER BY id DESC LIMIT ?",
            (self.tenant_id, key, key, limit * 20))
        labels = dict(self.WATCHED_FIELDS)

        events: dict[tuple, dict] = {}
        for r in rows:
            moved = r["field"] == "entity_key"
            departed = moved and r["old_value"] == key and r["entity_key"] != key
            if not departed and r["entity_key"] != key:
                continue
            group = (r["run_id"], r["field"], r["old_value"], r["new_value"], departed)
            ev = events.get(group)
            if ev is None:
                if len(events) >= limit:
                    continue
                ev = events[group] = {
                    "field": r["field"], "label": labels.get(r["field"], r["field"]),
                    "old_value": r["old_value"], "new_value": r["new_value"],
                    "run_id": r["run_id"], "observed_at": r["observed_at"],
                    "direction": ("departed" if departed
                                  else "arrived" if moved else ""),
                    "contracts": []}
            if r["contract_key"] not in ev["contracts"]:
                ev["contracts"].append(r["contract_key"])

        # An award arriving brings its UEI and contractor name with it. Shown
        # separately those read as three events; they are one, and the
        # "moved here" row already names and links the previous holder.
        arrivals = {(ev["run_id"], c) for ev in events.values()
                    if ev["direction"] == "arrived" for c in ev["contracts"]}
        events = {g: ev for g, ev in events.items()
                  if not (ev["field"] in ("recipient_uei", "entity_name")
                          and all((ev["run_id"], c) in arrivals for c in ev["contracts"]))}

        for ev in events.values():
            ev["contract_count"] = len(ev["contracts"])
            if ev["direction"]:
                # The other party, by name. A departed award's row names its
                # new holder; an arrived award's change of name names the old.
                ev["counterparty_key"] = (ev["new_value"] if ev["direction"] == "departed"
                                          else ev["old_value"])
                ev["counterparty_name"] = self._name_at_move(
                    ev["contracts"][0], ev["run_id"],
                    "new" if ev["direction"] == "departed" else "old")
        return list(events.values())

    def departed_entity_name(self, entity_key: str, departed: list[dict]) -> str:
        """The name a contractor went by, from the awards that left it.

        Its contract rows now carry the new holder's name, so the only place
        the old one survives is the name change recorded with the move.
        """
        for ev in departed:
            for contract_key in ev["contracts"]:
                name = self._name_at_move(contract_key, ev["run_id"], "old")
                if name:
                    return name
        return ""

    def _name_at_move(self, contract_key: str, run_id: str, side: str) -> str:
        """The contractor name on one side of a recorded move, if it was recorded."""
        row = self._one(
            "SELECT old_value, new_value FROM contract_changes WHERE tenant_id=?"
            " AND contract_key=? AND run_id=? AND field='entity_name'",
            (self.tenant_id, contract_key, run_id))
        if row:
            return row["new_value" if side == "new" else "old_value"] or ""
        if side == "new":
            current = self._one(
                "SELECT entity_name FROM contracts WHERE tenant_id=? AND contract_key=?",
                (self.tenant_id, contract_key))
            return (current or {}).get("entity_name") or ""
        return ""

    def get_contract(self, contract_key: str) -> dict | None:
        row = self._one("SELECT * FROM contracts WHERE tenant_id=? AND contract_key=?",
                        (self.tenant_id, contract_key))
        return _decode_contract(row) if row else None

    FILTERABLE = {"entity_key", "ko_email", "agency", "sub_agency", "run_id"}

    def contracts_where(self, column: str, value: str, limit: int = 200,
                        offset: int = 0) -> list[dict]:
        """Contracts filtered on one indexed column. `column` is never user input.

        Largest first, then by key: equal amounts are common, and without a
        tiebreak a page boundary can repeat some awards and skip others.
        """
        if column not in self.FILTERABLE:
            raise ValueError(f"not a filterable column: {column}")
        rows = self._query(
            f"SELECT * FROM contracts WHERE tenant_id=? AND {column}=?"
            " ORDER BY amount DESC, contract_key LIMIT ? OFFSET ?",
            (self.tenant_id, value, limit, offset))
        return [_decode_contract(r) for r in rows]

    def entity_keys_where(self, column: str, value: str) -> list[str]:
        """Every contractor with an award matching, not only those on one page."""
        if column not in self.FILTERABLE:
            raise ValueError(f"not a filterable column: {column}")
        return [r["entity_key"] for r in self._query(
            f"SELECT DISTINCT entity_key FROM contracts WHERE tenant_id=? AND {column}=?",
            (self.tenant_id, value))]

    def resolve_entity_key(self, key: str) -> str:
        """The key this database files a company under, given what a person typed.

        A portfolio built by typing company names holds names, while awards are
        filed under the contractor's UEI. Without this the two never meet: a
        company screened yesterday still reads "not screened here" in the
        portfolio that prompted the screen. A name resolves only when exactly
        one screened contractor carries it — two contractors sharing a name
        are left for a person to tell apart.
        """
        key = (key or "").strip().upper()
        if not key or self._one(
                "SELECT 1 AS found FROM contracts WHERE tenant_id=? AND entity_key=? LIMIT 1",
                (self.tenant_id, key)):
            return key
        rows = self._query(
            "SELECT DISTINCT entity_key FROM contracts WHERE tenant_id=?"
            " AND UPPER(entity_name)=? LIMIT 3", (self.tenant_id, key))
        return rows[0]["entity_key"] if len(rows) == 1 else key

    def contract_totals(self, column: str, value: str) -> dict:
        """COUNT and SUM over *every* matching row, not the page that was read.

        `contracts_where` returns the top 200 by amount. Summing that list and
        calling the result an entity's obligated total is wrong the moment a
        contractor has more than 200 awards, and wrong quietly — a dollar
        figure that looks authoritative and understates by however much the
        tail holds. The totals come from the database; the list stays capped.
        """
        if column not in self.FILTERABLE:
            raise ValueError(f"not a filterable column: {column}")
        row = self._one(
            f"SELECT COUNT(*) AS contract_count, COALESCE(SUM(amount), 0) AS obligated"
            f" FROM contracts WHERE tenant_id=? AND {column}=?",
            (self.tenant_id, value))
        return {"contract_count": int(row["contract_count"] or 0),
                "obligated": float(row["obligated"] or 0.0)}

    # ----------------------------------------------------------------- search
    # LOWER(col) LIKE ? rather than ILIKE: Postgres LIKE is case-sensitive and
    # SQLite has no ILIKE, so this is the one form that means the same thing in
    # both. At this row count the lost index is not worth two code paths.
    #
    # Every pattern goes through `_like`, and every clause carries {ESC}. The
    # query is parameterised, so a wildcard in the search box was never an
    # injection — it was a wrong answer: "SPACE_SYSTEMS" matched
    # "SPACEXSYSTEMS", and a search for "%" returned the whole table as though
    # everything in it matched.
    #
    # Every search orders by a unique column last. Ties on amount are common
    # (equal awards, agencies with zero-value rows), and without a tiebreak the
    # database may return them in a different order on each query — so paging
    # by offset would repeat some rows and skip others.
    def search_contracts(self, q: str, limit: int = 25, offset: int = 0) -> list[dict]:
        like = _like(q)
        rows = self._query(
            "SELECT * FROM contracts WHERE tenant_id=? AND ("
            f" LOWER(piid) LIKE ? {ESC} OR LOWER(award_id) LIKE ? {ESC}"
            f" OR LOWER(solicitation_id) LIKE ? {ESC} OR LOWER(description) LIKE ? {ESC}"
            f" OR LOWER(psc_description) LIKE ? {ESC}"
            f" OR LOWER(naics_description) LIKE ? {ESC})"
            " ORDER BY amount DESC, contract_key LIMIT ? OFFSET ?",
            (self.tenant_id, like, like, like, like, like, like, limit, offset))
        return [_decode_contract(r) for r in rows]

    def _all_tokens_clause(self, q: str, columns: tuple[str, ...]) -> tuple[str, list]:
        """SQL matching every word of `q` somewhere across `columns`.

        Word order stops mattering, which is the point: a contracting officer
        recorded as "Jane Doe" is spoken of as "Doe, Jane" half the time, and a
        single LIKE over the whole string finds neither from the other.
        """
        clauses: list[str] = []
        params: list = []
        for token in aliases.tokens(q):
            ors = " OR ".join(f"LOWER({c}) LIKE ? {ESC}" for c in columns)
            clauses.append(f"({ors})")
            params.extend([_like(token)] * len(columns))
        if not clauses and q.strip():
            # Something was typed that contains no word — "," or "  ". An
            # empty clause would drop the filter and return the whole table,
            # which is the failure mode that made a search for "%" look like
            # everything matched.
            return ("1=0", [])
        return (" AND ".join(clauses), params)

    def search_entities(self, q: str = "", limit: int = 25, offset: int = 0) -> list[dict]:
        """Contractors, with their latest severity attached."""
        params: list = [self.tenant_id]
        sql = ("SELECT entity_key, MAX(entity_name) AS entity_name,"
               " COUNT(*) AS contract_count, SUM(amount) AS obligated,"
               " MAX(recipient_uei) AS uei,"
               " MAX(country_of_incorporation) AS country_of_incorporation,"
               " MAX(foreign_owned) AS foreign_owned"
               " FROM contracts WHERE tenant_id=?")
        # "Acme Corporation" finds ACME CORP: the legal-form word is left out of
        # the match when anything else was typed (aliases.company_tokens).
        q = aliases.company_query(q) if q else q
        if q:
            clause, token_params = self._all_tokens_clause(
                q, ("entity_name", "entity_key"))
            if clause:
                sql += f" AND ({clause})"
                params += token_params
        sql += " GROUP BY entity_key"
        # A name that starts with what was typed comes first, then one with a
        # word that does: typing "lock" offers Lockheed before Sherlock
        # Holdings, and "martin" offers Lockheed Martin before Dartmartin.
        if q:
            sql += (f" ORDER BY (CASE WHEN LOWER(MAX(entity_name)) LIKE ? {ESC} THEN 0"
                    f" WHEN LOWER(MAX(entity_name)) LIKE ? {ESC} THEN 1 ELSE 2 END),"
                    " SUM(amount) DESC")
            params += [_prefix(q), "% " + _prefix(q)]
        else:
            sql += " ORDER BY SUM(amount) DESC"
        sql += ", entity_key LIMIT ? OFFSET ?"
        params += [limit, offset]

        rows = self._query(sql, tuple(params))
        latest = self.latest_severities([r["entity_key"] for r in rows])
        for r in rows:
            found = latest.get(r["entity_key"]) or {}
            r["severity"] = found.get("severity")
            r["score"] = found.get("score")
            r["last_screened"] = found.get("created_at")
        return rows

    def entity_names(self, limit: int = 5000) -> list[dict]:
        """Every contractor's key, name and award count, largest first — what a
        close match to a mistyped name is looked for among."""
        return self._query(
            "SELECT entity_key, MAX(entity_name) AS entity_name, COUNT(*) AS contract_count"
            " FROM contracts WHERE tenant_id=? GROUP BY entity_key ORDER BY SUM(amount) DESC,"
            " entity_key LIMIT ?", (self.tenant_id, limit))

    def search_entities_loosely(self, q: str, limit: int = 10) -> list[dict]:
        """Contractors a name means when `search_entities` finds none with its
        every word: written run together or apart, dotted, abbreviated, with a
        word such as "Holdings" more (aliases.loose_matches), or misspelt
        (aliases.close_matches). As `search_entities` gives them, best first,
        each marked `close`."""
        named = [(r["entity_key"], r["entity_name"] or "") for r in self.entity_names()]
        keys = [k for k, _, _ in aliases.loose_matches(q, named, limit=limit)]
        if len(keys) < limit:
            keys += [k for k, _, _ in aliases.close_matches(
                q, [n for n in named if n[0] not in keys], limit=limit - len(keys))]
        if not keys:
            return []
        marks = ",".join("?" * len(keys))
        rows = self._query(
            "SELECT entity_key, MAX(entity_name) AS entity_name,"
            " COUNT(*) AS contract_count, SUM(amount) AS obligated,"
            " MAX(recipient_uei) AS uei,"
            " MAX(country_of_incorporation) AS country_of_incorporation,"
            " MAX(foreign_owned) AS foreign_owned"
            f" FROM contracts WHERE tenant_id=? AND entity_key IN ({marks})"
            " GROUP BY entity_key", (self.tenant_id, *keys))
        order = {k: i for i, k in enumerate(keys)}
        rows.sort(key=lambda r: order.get(r["entity_key"], len(order)))
        latest = self.latest_severities([r["entity_key"] for r in rows])
        for r in rows:
            found = latest.get(r["entity_key"]) or {}
            r["severity"] = found.get("severity")
            r["score"] = found.get("score")
            r["last_screened"] = found.get("created_at")
            r["close"] = True
        return rows

    def latest_severity(self, entity_key: str) -> dict:
        """The latest finding's severity and date for one contractor, or {}."""
        return self._one("SELECT severity, created_at FROM findings WHERE tenant_id=? AND"
                         " entity_key=? AND superseded_at IS NULL ORDER BY id DESC LIMIT 1",
                         (self.tenant_id, entity_key)) or {}

    def search_officers(self, q: str = "", limit: int = 25, offset: int = 0) -> list[dict]:
        params: list = [self.tenant_id]
        sql = ("SELECT ko_email, MAX(ko_name) AS ko_name,"
               " MAX(ko_confidence) AS ko_confidence, MAX(ko_source) AS ko_source,"
               " COUNT(*) AS contract_count, SUM(amount) AS obligated,"
               " COUNT(DISTINCT entity_key) AS entity_count,"
               " MAX(agency) AS agency"
               " FROM contracts WHERE tenant_id=? AND ko_email IS NOT NULL"
               " AND ko_email != ''")
        if q:
            # Every word, in any order, across the name and the address. "Doe,
            # Jane", "jane doe" and "doe.jane@mail.mil" are one person typed
            # three ways, and a single LIKE over the whole string finds at most
            # one of them from the others.
            clause, token_params = self._all_tokens_clause(q, ("ko_name", "ko_email"))
            if clause:
                sql += f" AND ({clause})"
                params += token_params
        sql += " GROUP BY ko_email"
        if q:
            sql += f" ORDER BY (CASE WHEN LOWER(MAX(ko_name)) LIKE ? {ESC}" \
                   " THEN 0 ELSE 1 END), SUM(amount) DESC"
            params.append(_prefix(q))
        else:
            sql += " ORDER BY SUM(amount) DESC"
        sql += ", ko_email LIMIT ? OFFSET ?"
        params += [limit, offset]
        return self._query(sql, tuple(params))

    def search_agencies(self, q: str = "", limit: int = 25, offset: int = 0) -> list[dict]:
        params: list = [self.tenant_id]
        sql = ("SELECT agency, sub_agency, COUNT(*) AS contract_count,"
               " SUM(amount) AS obligated, COUNT(DISTINCT entity_key) AS entity_count,"
               " COUNT(DISTINCT ko_email) AS officer_count"
               " FROM contracts WHERE tenant_id=? AND agency IS NOT NULL AND agency != ''")
        if q:
            # Nobody types "Department of the Navy". They type NAVSEA, or DoD,
            # or Navy — and an award records the long spelling, so matching
            # only what is stored answers "nothing found" to the most natural
            # thing a reader can enter.
            spellings = aliases.expand_agency(q)
            ors = " OR ".join(
                f"(LOWER(agency) LIKE ? {ESC} OR LOWER(sub_agency) LIKE ? {ESC})"
                for _ in spellings)
            sql += f" AND ({ors})"
            for spelling in spellings:
                params += [_like(spelling), _like(spelling)]
        sql += (" GROUP BY agency, sub_agency"
                " ORDER BY SUM(amount) DESC, agency, sub_agency LIMIT ? OFFSET ?")
        params += [limit, offset]
        return self._query(sql, tuple(params))

    # An agency page is reached by either name, so both have to match. Doing
    # this in Python over `search_officers("", limit=200)` had two faults: it
    # saw only the 200 best-funded officers in the tenant, and it compared
    # against `MAX(agency)`, which for an officer working across two agencies
    # is whichever sorted higher. A sub-agency matched nothing at all.
    def officers_for_agency(self, name: str, limit: int = 200,
                            offset: int = 0) -> list[dict]:
        return self._query(
            "SELECT ko_email, MAX(ko_name) AS ko_name,"
            " MAX(ko_confidence) AS ko_confidence, MAX(ko_source) AS ko_source,"
            " COUNT(*) AS contract_count, SUM(amount) AS obligated,"
            " COUNT(DISTINCT entity_key) AS entity_count,"
            " MAX(agency) AS agency"
            " FROM contracts WHERE tenant_id=? AND (agency=? OR sub_agency=?)"
            " AND ko_email IS NOT NULL AND ko_email != ''"
            " GROUP BY ko_email ORDER BY SUM(amount) DESC, ko_email LIMIT ? OFFSET ?",
            (self.tenant_id, name, name, limit, offset))

    def entities_for_agency(self, name: str, limit: int = 200,
                            offset: int = 0) -> list[dict]:
        """Contractors under an agency, aggregated in SQL over every award."""
        rows = self._query(
            "SELECT entity_key, MAX(entity_name) AS entity_name,"
            " COUNT(*) AS contract_count, SUM(amount) AS obligated"
            " FROM contracts WHERE tenant_id=? AND (agency=? OR sub_agency=?)"
            " GROUP BY entity_key ORDER BY SUM(amount) DESC, entity_key LIMIT ? OFFSET ?",
            (self.tenant_id, name, name, limit, offset))
        latest = self.latest_severities([r["entity_key"] for r in rows])
        for r in rows:
            r["severity"] = (latest.get(r["entity_key"]) or {}).get("severity")
        return rows

    def agencies_named(self, spellings: list[str]) -> list[dict]:
        """(agency, sub_agency, contractors) of the awards whose agency or
        sub-agency is one of `spellings` exactly, ignoring case, most
        contractors first: what a name typed for a whole agency stands for."""
        wanted = list(dict.fromkeys(s.strip().lower() for s in spellings if s.strip()))
        if not wanted:
            return []
        marks = ",".join("?" * len(wanted))
        return self._query(
            f"SELECT agency, sub_agency, COUNT(DISTINCT entity_key) AS contractors"
            f" FROM contracts WHERE tenant_id=? AND (LOWER(agency) IN ({marks})"
            f" OR LOWER(sub_agency) IN ({marks})) GROUP BY agency, sub_agency"
            f" ORDER BY COUNT(DISTINCT entity_key) DESC, agency, sub_agency",
            (self.tenant_id, *wanted, *wanted))

    def entity_keys_for_agency(self, name: str) -> list[str]:
        """Every contractor under an agency, for watching them all at once."""
        return [r["entity_key"] for r in self._query(
            "SELECT DISTINCT entity_key FROM contracts WHERE tenant_id=?"
            " AND (agency=? OR sub_agency=?)", (self.tenant_id, name, name))]

    def agency_totals(self, name: str) -> dict:
        row = self._one(
            "SELECT COUNT(*) AS contract_count, COALESCE(SUM(amount), 0) AS obligated,"
            " COUNT(DISTINCT entity_key) AS entity_count,"
            # Counted here: the page used to report the length of its officer
            # list, which stops at one page, as the agency's officer count.
            " COUNT(DISTINCT NULLIF(ko_email, '')) AS officer_count"
            " FROM contracts WHERE tenant_id=? AND (agency=? OR sub_agency=?)",
            (self.tenant_id, name, name))
        return {"contract_count": int(row["contract_count"] or 0),
                "obligated": float(row["obligated"] or 0.0),
                "entity_count": int(row["entity_count"] or 0),
                "officer_count": int(row["officer_count"] or 0)}

    def search_all(self, q: str, limit: int = 10, offset: int = 0) -> dict:
        return {
            "entities": self.search_entities(q, limit, offset),
            "contracts": self.search_contracts(q, limit, offset),
            "officers": self.search_officers(q, limit, offset),
            "agencies": self.search_agencies(q, limit, offset),
        }

    # ------------------------------------------------------------- dashboards
    def severity_counts(self) -> dict[str, int]:
        """Latest severity per entity, counted. Not every finding ever recorded —
        an entity screened weekly for a year would otherwise dominate the chart."""
        rows = self._query(
            "SELECT entity_key, severity FROM findings WHERE tenant_id=?"
            " AND superseded_at IS NULL ORDER BY id DESC", (self.tenant_id,))
        seen: set[str] = set()
        counts: dict[str, int] = {}
        for r in rows:
            if r["entity_key"] in seen:
                continue
            seen.add(r["entity_key"])
            counts[r["severity"]] = counts.get(r["severity"], 0) + 1
        return counts

    def signal_category_counts(self, limit_findings: int = 200) -> dict[str, int]:
        rows = self._query("SELECT payload FROM findings WHERE tenant_id=? AND"
                           " superseded_at IS NULL ORDER BY id DESC LIMIT ?",
                           (self.tenant_id, limit_findings))
        counts: dict[str, int] = {}
        for r in rows:
            try:
                payload = json.loads(r["payload"])
            except (ValueError, TypeError):
                continue
            for s in payload.get("signals", []):
                cat = s.get("category") or "OTHER"
                counts[cat] = counts.get(cat, 0) + 1
        return counts

    def findings_by_day(self, limit: int = 60) -> list[dict]:
        rows = self._query(
            "SELECT SUBSTR(created_at, 1, 10) AS day, COUNT(*) AS n"
            " FROM findings WHERE tenant_id=? GROUP BY SUBSTR(created_at, 1, 10)"
            " ORDER BY day DESC LIMIT ?", (self.tenant_id, limit))
        return list(reversed(rows))

    def totals(self) -> dict:
        contracts = self._one(
            "SELECT COUNT(*) AS n, SUM(amount) AS obligated,"
            " COUNT(DISTINCT entity_key) AS entities,"
            " COUNT(DISTINCT ko_email) AS officers,"
            " COUNT(DISTINCT agency) AS agencies"
            " FROM contracts WHERE tenant_id=?", (self.tenant_id,)) or {}
        pending = self._one("SELECT COUNT(*) AS n FROM notices WHERE tenant_id=?"
                            " AND status='pending'", (self.tenant_id,)) or {}
        return {
            "contracts": contracts.get("n") or 0,
            "obligated": float(contracts.get("obligated") or 0),
            "entities": contracts.get("entities") or 0,
            "officers": contracts.get("officers") or 0,
            "agencies": contracts.get("agencies") or 0,
            "notices_pending": pending.get("n") or 0,
        }


def _decode_contract(row: dict) -> dict:
    row = dict(row)
    try:
        row["ip_clauses"] = json.loads(row.get("ip_clauses") or "[]")
    except (ValueError, TypeError):
        row["ip_clauses"] = []
    row["foreign_owned"] = bool(row.get("foreign_owned"))
    row["is_subaward"] = bool(row.get("is_subaward"))
    return row


class _Cursor:
    """Wraps a DB-API cursor so callers can write `?` regardless of dialect."""

    def __init__(self, cur, translate) -> None:
        self._cur = cur
        self._translate = translate

    def execute(self, sql: str, params: tuple = ()):
        return self._cur.execute(self._translate(sql), params)

    def rowcount(self) -> int:
        return int(getattr(self._cur, "rowcount", 0) or 0)

    def lastrowid(self) -> int:
        # Postgres has no lastrowid; nothing downstream uses the value, and
        # findings are addressed by run_id + entity elsewhere.
        return int(getattr(self._cur, "lastrowid", 0) or 0)


def _chunked(items: list, size: int = 500):
    """`items` a few hundred at a time: an IN list of more than 999 values is
    past SQLite's limit on parameters in older builds."""
    for i in range(0, len(items), size):
        yield items[i:i + size]


# What a contractor with no finding standing is called, on every page.
MINIMAL_RISK, NO_FINDINGS = "minimal risk", "no findings"
NOT_SCREENED_HERE = "not screened here"


def rating_word(severity: str | None, state: dict | None) -> str:
    """One word for how a contractor stands, the same on every page and in
    every count: its latest standing finding's severity; with none, "minimal
    risk" when it was screened and its last screen read every source; "no
    findings" where the information could not be gathered — a source unread,
    or a sole proprietor, whom the screen passes over; and "not screened
    here" when no screen of it is on record. `state` as `Store.screen_states`
    gives it."""
    if severity:
        return severity
    state = state or {}
    if state.get("sole_proprietor"):
        return NO_FINDINGS
    if not state.get("screened"):
        return NOT_SCREENED_HERE
    return NO_FINDINGS if state.get("unread") else MINIMAL_RISK


def decode_unread(text: str | None) -> list[str] | None:
    """`entity_screens.unread` back as a list: None when not recorded."""
    if text is None:
        return None
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return None
    return [str(v) for v in value] if isinstance(value, list) else None


def _decode_watch(row: dict) -> dict:
    """A vehicle_watches row as the code uses it."""
    row = dict(row)
    try:
        row["unrelated"] = [str(x) for x in json.loads(row["unrelated"] or "[]")]
    except (ValueError, TypeError):
        row["unrelated"] = []
    row["watching"] = bool(row["watching"])
    row["more_exist"] = bool(row["more_exist"])
    return row


def _with_id(row: dict) -> dict:
    """Merge the stored finding payload with its row id.

    Signals stored before `signal_id` existed get one computed here, from the
    same rule-and-evidence hash, so a verdict can be attached to a finding
    recorded by an older build.
    """
    try:
        payload = json.loads(row["payload"])
    except Exception:
        payload = {}
    payload["finding_id"] = row.get("id")
    if "rules_version" in row:
        # The rules it was made under, and whether those are the rules now.
        payload["rules_version"] = int(row.get("rules_version") or 0)
        payload["current_rules"] = payload["rules_version"] >= RULES_VERSION
    for signal in payload.get("signals", []):
        if not signal.get("signal_id"):
            signal["signal_id"] = signal_key(signal.get("rule_id", ""),
                                             signal.get("evidence", ""))
    return payload


def _unified(old: str, new: str, context: int = 3,
             max_lines: int = 4000) -> tuple[list[dict], int, int]:
    """Unified diff as structured lines the UI can render without parsing.

    Returning `{kind, text}` rather than a diff string keeps the presentation
    layer from re-parsing `+`/`-` prefixes, and means a line whose content
    genuinely starts with a minus cannot be misread as a deletion.
    """
    out: list[dict] = []
    added = removed = 0
    for line in difflib.unified_diff(old.splitlines(), new.splitlines(),
                                     lineterm="", n=context):
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("@@"):
            out.append({"kind": "hunk", "text": line})
        elif line.startswith("+"):
            added += 1
            out.append({"kind": "add", "text": line[1:]})
        elif line.startswith("-"):
            removed += 1
            out.append({"kind": "del", "text": line[1:]})
        else:
            out.append({"kind": "ctx", "text": line[1:] if line else ""})
        if len(out) >= max_lines:
            out.append({"kind": "hunk", "text": "… diff truncated"})
            break
    return out, added, removed


def _normalise_for_match(text: str) -> str:
    return " ".join((text or "").split()).lower()


# Shorter than this, a line is a heading or a fragment and will collide with
# unrelated evidence — "Contact us" appears inside half the snippets on a site.
MATCHABLE_LINE_CHARS = 25
# A shared run this long is distinctive enough to mean the two texts describe
# the same passage.
OVERLAP_WINDOW = 40


def _overlaps(line: str, evidence: str) -> bool:
    """Do a diff line and a signal's evidence describe the same passage?

    Neither contains the other reliably. Evidence is a fixed-width window around
    the term that matched, so on a long paragraph the evidence is the shorter of
    the two, while on a short line it is the longer. Testing containment in one
    direction silently marks nothing — which is exactly what it did. Look for a
    distinctive shared run instead.
    """
    if not line or not evidence:
        return False
    if line in evidence or evidence in line:
        return True
    if len(evidence) < OVERLAP_WINDOW:
        return False
    step = max(1, OVERLAP_WINDOW // 4)
    for i in range(0, len(evidence) - OVERLAP_WINDOW + 1, step):
        if evidence[i:i + OVERLAP_WINDOW] in line:
            return True
    return False


def annotate_diff(lines: list[dict], signals: list[dict]) -> list[dict]:
    """Mark the diff lines that a rule's evidence actually came from.

    The diff shows what changed and the signal shows what fired; without this a
    reviewer pairs them up by eye.

    Deliberately conservative: a short line matches too many snippets to mean
    anything, so it is left unmarked rather than marked wrongly. An unhighlighted
    line that should be highlighted costs a moment; the reverse points a
    reviewer at the wrong sentence.
    """
    prepared = [(s, _normalise_for_match(s.get("evidence", ""))) for s in signals]
    out = []
    for line in lines:
        marked = dict(line)
        needle = _normalise_for_match(line.get("text", ""))
        if len(needle) >= MATCHABLE_LINE_CHARS:
            rules = [s.get("rule_id") for s, evidence in prepared
                     if _overlaps(needle, evidence)]
            if rules:
                marked["rules"] = sorted(set(rules))
        out.append(marked)
    return out


def added_text(old: str, new: str) -> str:
    """Lines present in `new` but not `old`, joined back into prose.

    Rules run over this rather than the whole document so a screen reports
    "this company just disclosed X", not "this company's boilerplate mentions X".
    """
    old_lines = old.splitlines()
    new_lines = new.splitlines()
    diff = difflib.ndiff(old_lines, new_lines)
    return "\n".join(line[2:] for line in diff if line.startswith("+ "))
