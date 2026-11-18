"""FastAPI surface over the screening core.

Nothing here does screening work. Routes validate, enqueue, and read back —
the analysis lives in `pipeline` and `risk`, unchanged from the CLI. A screen
takes minutes, so `POST /v1/screens` returns a `run_id` and the caller polls.

The one route with teeth is notice approval. Everything else reports on public
records; `POST /v1/notices/{id}/approve` is the step that decides an email about
a named company reaches a federal official, so it is explicit, attributed to a
reviewer, and never implied by anything else.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from importlib import metadata
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from .. import accounts, aliases, consent, fund_managers, portfolio_mail, screen_times, syscheck
from .. import alerts as alerts_engine
from .. import jobs as jobs_module
from .. import people as people_mod
from .. import policy as screening
from .. import portfolio as portfolio_keys
from .. import scopes as scopes_mod
from .. import vehicles as vehicles_engine
from ..config import get_config
from ..connectors.adv import PDF_URL as ADV_PDF_URL
from ..connectors.adv import SUMMARY_URL as ADV_SUMMARY_URL
from ..connectors.adv import AdvConnector
from ..connectors.formd import COMPANY_URL as EDGAR_COMPANY_URL
from ..connectors.formd import READABLE_URL as FORMD_READABLE_URL
from ..connectors.formd import FormDConnector
from ..connectors.usaspending import USASpendingConnector
from ..connectors.vehicles import VehicleConnector, default_phrase, phrase_problem
from ..jobs import HOLD_SECONDS, JobQueue, _hold_open
from ..notify import bounces, names
from ..notify import notices as notice_sending
from ..notify import render as render_notice
from ..notify.gmail import GmailNotifier
from ..notify.mailer import LABEL as LABEL_OF_MAIL
from ..notify.mailer import Mailer
from ..risk import catalogue as rule_catalogue
from ..risk import rescore
from ..store import (
    DRIVER_MISSING,
    NOT_SCREENED_HERE,
    Store,
    annotate_diff,
    postgres_driver_available,
    rating_word,
)
from . import auth, limits
from .headers import SecurityHeaders
from .schemas import (
    MAX_ALERT_RECIPIENTS,
    AccountPortfolio,
    AlertSubscriptionRequest,
    Credentials,
    EmailOnly,
    IdentityDecision,
    InviteRequest,
    ManagerRequest,
    NameChange,
    NoticeDecision,
    NoticeSend,
    OrganisationRename,
    PasswordChange,
    PortfolioEdit,
    PortfolioEmailRequest,
    PortfolioKey,
    PortfolioRequest,
    RuleSetting,
    ScopeWatch,
    ScreenRequest,
    SignalDisposition,
    TokenPassword,
    VehicleRequest,
    WatchlistRequest,
)

log = logging.getLogger("foci.api")

cfg = get_config()
keymap = auth.parse_keys(cfg.api_keys)

_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def session_user(request: Request) -> dict | None:
    """The signed-in account behind this request's cookie, or None."""
    token = request.cookies.get(accounts.COOKIE, "")
    if not token:
        return None
    return store_for(auth.DEFAULT_TENANT).session_user(accounts.token_hash(token))


def _session_tenant(request: Request) -> str:
    """The signed-in account's tenant, for the auth dependencies; "" if none.

    A change made on the strength of a cookie must come from this site's own
    pages. A browser attaches the cookie whichever site starts the request;
    only this site's pages send the client header (accounts.CLIENT_HEADER).
    """
    user = session_user(request)
    if user is None:
        return ""
    if request.method not in _SAFE_METHODS \
            and request.headers.get(accounts.CLIENT_HEADER) != "web":
        raise HTTPException(403, "This change did not come from the site's own pages.")
    request.state.user = user
    return user["tenant_id"]


def _accounts_possible() -> bool:
    """Whether anyone could be signed in: an account exists or may be made."""
    return bool(_signup()) or store_for(auth.DEFAULT_TENANT).count_users() > 0


def _accounts_possible_quietly() -> bool:
    """The same, for warnings: a database that cannot be reached is reported
    by its own warning, and must not stop the others being worked out."""
    try:
        return _accounts_possible()
    except Exception:            # noqa: BLE001 - reported elsewhere
        return bool(_signup())


require_tenant = auth.make_dependency(keymap, public=cfg.public, session=_session_tenant,
                                      accounts_possible=_accounts_possible)
# Removing recorded work, changing how the site screens for everyone, and
# approving a notice to a federal official. The same as require_tenant unless
# the site is public, where these alone need a key — or a signed-in account,
# which is admin of its own workspace.
require_admin = auth.make_admin_dependency(keymap, public=cfg.public,
                                           session=_session_tenant,
                                           accounts_possible=_accounts_possible)
is_admin = auth.make_admin_flag(keymap, public=cfg.public, session=_session_tenant)


def signed_in(request: Request) -> str:
    """Who the request is signed in as, or "" — to record who decided or sent."""
    user = session_user(request)
    return user["email"] if user else ""


def _signup() -> str:
    """FOCI_SIGNUP as it applies here: unset, a public site takes anyone."""
    return accounts.signup_setting(cfg.signup, cfg.public)


def _key_presented(authorization: str, x_api_key: str) -> str:
    return x_api_key.strip() or (authorization[7:].strip()
                                 if authorization.lower().startswith("bearer ") else "")


def visitor_limit(bucket: str):
    """A dependency: on a public site, count `bucket` for a visitor who is
    neither signed in nor holding a key the site knows, and refuse them past
    their ration (api/limits.py). Accounts and key holders are not counted."""
    async def counted(request: Request, authorization: str = Header(default=""),
                      x_api_key: str = Header(default="")) -> None:
        if not cfg.public or session_user(request) is not None:
            return
        presented = _key_presented(authorization, x_api_key)
        if presented and auth.resolve_tenant(keymap, presented):
            return
        limits.check(store_for(auth.DEFAULT_TENANT), bucket, request)
    return counted


def _vouched_account(user: dict) -> bool:
    """Whether the people who run the site stand behind this account: it is
    in a workspace a key opens, or one they or an invitation made — not one
    someone made for themselves by signing up."""
    if user["tenant_id"] in set(keymap.values()):
        return True
    org = store_for(auth.DEFAULT_TENANT).organisation(user["tenant_id"]) or {}
    return not org.get("self_made")


async def vouched(request: Request, authorization: str = Header(default=""),
                  x_api_key: str = Header(default="")) -> bool:
    """Whether this request may have the site email people who have not asked
    to hear from it: add addresses to an alert list without their confirming,
    send a notice to a contracting officer, email a portfolio or a notice to
    anyone at all.

    Someone holding a key the site knows may, and an account it stands behind
    (`_vouched_account`). A visitor to a public site may not, and nor may an
    account someone made for themselves: the site does not know them, and
    its name is on every email. They have every feature for their own work;
    what they send goes to their own organisation's confirmed addresses, and
    to people who agree to it.
    """
    return _request_vouched(request, authorization, x_api_key)


def _request_vouched(request: Request, authorization: str | None = None,
                     x_api_key: str | None = None) -> bool:
    """`vouched`, for a request in hand: the site's admin key, or an account
    the site stands behind — what this site means by an admin."""
    if authorization is None:
        authorization = request.headers.get("authorization", "")
    if x_api_key is None:
        x_api_key = request.headers.get("x-api-key", "")
    presented = _key_presented(authorization, x_api_key)
    if presented and auth.resolve_tenant(keymap, presented):
        return True
    user = session_user(request)
    if user is not None:
        return _vouched_account(user)
    return not cfg.public


def _own_people(user: dict) -> set[str]:
    """Addresses an account not vouched for may have the site email: its
    organisation's members who have confirmed theirs, itself included."""
    return {m["email"].lower()
            for m in store_for(auth.DEFAULT_TENANT).organisation_members(user["tenant_id"])
            if m.get("email_verified_at")}


def _only_own_people(user: dict, addresses: list[str], what: str) -> None:
    """Refuse, saying why, to email anyone outside `_own_people`."""
    allowed = _own_people(user)
    if user["email"].lower() not in allowed:
        raise HTTPException(
            403, f"Confirm your email address first: an account made by signing up sends "
                 f"{what} only from a confirmed address. Use the link we emailed you when "
                 f"you made your account, or “Send the link again” under your account at "
                 f"the top right.")
    outside = [a for a in addresses if a.strip().lower() not in allowed]
    if outside:
        raise HTTPException(
            403, f"An account made by signing up can send {what} only to people in its "
                 f"own organisation who have confirmed their address: {', '.join(outside)} "
                 f"is not one. Invite them under Organisation and people, or send it "
                 f"yourself.")


def _today() -> str:
    """Midnight UTC, as the timestamps are stored."""
    now = datetime.now(timezone.utc)
    return now.replace(hour=0, minute=0, second=0, microsecond=0,
                       tzinfo=None).isoformat() + "Z"
queue = JobQueue(cfg)

app = FastAPI(
    title="foci-screen",
    version="0.2.0",
    description="Screens federal contract awards and contractor disclosures for "
                "Foreign Ownership, Control or Influence and intellectual-property risk.",
)

app.add_middleware(SecurityHeaders)       # api/headers.py: CSP, no framing, and the rest

if cfg.cors_origin_list:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

# One store per tenant, shared across requests. Store serialises its own access,
# and a connection per request would spend more time connecting than querying.
_stores: dict[str, Store] = {}
_stores_lock = threading.Lock()


def store_for(tenant: str) -> Store:
    """Each workspace's Store, all over one database connection a process
    (Store.for_tenant): a pooled database counts connections, and one per
    workspace per instance ran Supabase's pool of 15 out (November 2026)."""
    with _stores_lock:
        if tenant not in _stores:
            first = next(iter(_stores.values()), None)
            _stores[tenant] = (first.for_tenant(tenant) if first is not None
                               else Store(cfg.dsn, tenant_id=tenant))
        return _stores[tenant]


# Screens run in this process — inside a request, or on a thread — use these
# Stores too, rather than a connection each.
jobs_module.share_stores(store_for, cfg.dsn)


def tenant_store(tenant: str = Depends(require_tenant)) -> Store:
    return store_for(tenant)


def admin_store(tenant: str = Depends(require_admin)) -> Store:
    return store_for(tenant)


def _json(raw: str | None) -> dict:
    try:
        return json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        return {}


# ------------------------------------------------------------------- meta

try:
    VERSION = metadata.version("foci-screen")
except metadata.PackageNotFoundError:   # running from a source tree, not installed
    VERSION = "unknown"


def storage_is_ephemeral() -> bool:
    """True when what is written here does not survive a restart.

    A caller cannot tell an empty database from a discarded one, and the
    difference decides whether the answer is "run a screen" or "this will
    happen again every time".
    """
    return not cfg.dsn.startswith("postgres") and bool(cfg.managed_host)


def deployment_warnings() -> list[str]:
    """Configuration that will lose data or silently do nothing.

    None of these stop the service answering requests, which is exactly why
    they need saying: a deployment holding its data on a disk that is about to
    be discarded looks identical, from the outside, to one that is fine.
    """
    warnings: list[str] = []
    host = cfg.managed_host
    on_sqlite = not cfg.dsn.startswith("postgres")

    if not keymap and not cfg.public and not _accounts_possible_quietly():
        warnings.append(
            "FOCI_API_KEYS is not set and there are no accounts: every authenticated "
            "route returns 503 and the web interface will show nothing. Create an "
            "account with `foci-screen add-user`, set FOCI_SIGNUP to let people sign "
            "up, or set FOCI_PUBLIC=true to open the site to anyone with its address.")
    if storage_is_ephemeral():
        warnings.append(
            f"This database will not survive a restart. It is SQLite on {host}'s "
            f"own filesystem, which is replaced on every deploy — and on an idle "
            f"instance that spins down and back up. Anything screened into it is "
            f"gone, including the snapshots change detection compares against. "
            f"Two fixes: attach a persistent disk and point FOCI_DB at it "
            f"(simplest — one service, needs a paid instance type), or create a "
            f"Postgres instance and set DATABASE_URL (works on any plan). "
            f"DEPLOY.md has both.")
    # A queue with nothing listening is the failure worth shouting about: the
    # service looks healthier than the arrangement it replaced, and screens
    # are accepted and never run. It outranks having no queue at all.
    if queue.backend == "rq" and queue.worker_count() == 0:
        warnings.append(
            "REDIS_URL is set but no worker is listening on the queue. Screens "
            "will be accepted, queued, and never run. Start the worker service, "
            "or unset REDIS_URL to run them in this process instead.")
    elif queue.backend == "thread" and host and not cfg.inprocess_screens_ok:
        held = cfg.keep_awake is not False
        warnings.append(
            f"Screens run inside the web process on {host}, because no REDIS_URL "
            f"is set. "
            + (f"While one runs, the service keeps a request open to itself, so "
               f"{host} neither starves it of processor time nor shuts the "
               f"instance down as idle. " if held else
               "FOCI_KEEP_AWAKE is off, so a screen can be starved or cut short "
               "when the instance goes idle. ")
            + "Each one keeps whatever it has finished — contractors are saved as "
              "they are screened — but a screen still in progress ends if the "
              "instance is replaced, by a deploy for instance, and is marked "
              "interrupted. A worker service is the durable answer; where one is "
              "not available, keep screens small enough to finish, or run them "
              "from the command line against this database. Set "
              "FOCI_INPROCESS_SCREENS=true to record that as a decision and "
              "retire this notice.")
    if not on_sqlite and not postgres_driver_available():
        warnings.append(DRIVER_MISSING)
    if host and not cfg.public_url:
        warnings.append(
            f"FOCI_PUBLIC_URL is not set on {host}, so account emails (password resets, "
            f"confirmations, invitations) are not sent. Their links cannot be built "
            f"from the address a request claims to come from. Set FOCI_PUBLIC_URL to "
            f"the site's address.")
    # Half-connected mail is the state worth a banner: alerts are being
    # attempted and failing. No mail service at all is a choice, not a fault.
    mail = Mailer(cfg).status()
    if mail["mode"] == "misconfigured":
        warnings.append("Email alerts: " + mail["explanation"])
    if cfg.alerts_paused:
        warnings.append(ALERTS_PAUSED_NOTE)
    # The same for notices: Gmail switched on but never signed in means every
    # approval silently stops short of Gmail.
    if cfg.gmail_enabled and not Path(cfg.gmail_token).is_file():
        warnings.append(
            f"Notices: GMAIL_ENABLED is true but there is no Gmail sign-in at "
            f"{cfg.gmail_token}, so approved notices cannot reach Gmail. Run "
            f"`foci-screen gmail-auth` once and place token.json at GMAIL_TOKEN.")
    return warnings


ALERTS_PAUSED_NOTE = (
    "Alert checks are paused on this site (ALERTS_PAUSED is set). Nothing is checked "
    "and nothing is emailed until that setting is removed. This is the right state "
    "for a site being moved away from, or a new one still being tried out; it is the "
    "wrong one for the site people rely on.")


INTERRUPTED_NOTE = (
    "The process running this screen stopped before it finished — a deploy, a "
    "restart, or an instance spinning down while idle. Nothing was recorded "
    "beyond the point it reached. Start another screen.")


STALE_NOTE = (
    "This screen did not finish. It runs inside the request the page sends to start it, "
    "and that request ended — the page was closed or reloaded, or the host's time limit "
    "cut it off — so nothing is running it now. What it had finished is kept. Start "
    "another, and keep the page open until it ends.")


def _stale_cutoff() -> str:
    """Runs started before this, and not finished, can no longer be running:
    the longest a screen may take, and two minutes over."""
    limit = (cfg.screen_seconds or 300) + 120
    when = datetime.now(timezone.utc) - timedelta(seconds=limit)
    return when.replace(microsecond=0, tzinfo=None).isoformat() + "Z"


def close_stale_runs(store: Store) -> int:
    """Where screens run inside requests, close the ones whose request is gone.

    Several copies of the site may be running, so a run is only closed once
    it is older than any request could last; until then it may belong to a
    request still under way somewhere else. A run still queued that long was
    never started — its page was closed before it could ask.
    """
    if queue.backend != "request":
        return 0
    return store.close_stale_runs(STALE_NOTE, statuses=("queued", "running"),
                                  started_before=_stale_cutoff())


def reap_interrupted_runs() -> int:
    """Close out runs left `running` by a process that no longer exists.

    Only when screening happens in this process. With a queue, a run marked
    running may be owned by a worker that is alive and working, and closing it
    from here would report a screen as interrupted while it is still going.
    Where screens run inside requests, only runs too old to be running are
    closed (`close_stale_runs`).
    """
    tenants = sorted(set(keymap.values()) | {auth.DEFAULT_TENANT})
    if queue.backend == "request":
        return sum(close_stale_runs(store_for(t)) for t in tenants)
    if queue.backend != "thread":
        return 0
    reaped = 0
    for tenant in tenants:
        reaped += store_for(tenant).reap_interrupted_runs(INTERRUPTED_NOTE)
    return reaped


try:
    _reaped = reap_interrupted_runs()
    if _reaped:
        log.warning("Closed %d screen(s) left running by a previous process.", _reaped)
except Exception as exc:   # noqa: BLE001 - never let tidying up stop the boot
    # This is the first thing that touches the database, so a bad DATABASE_URL
    # or a missing driver surfaces here. Crashing would take down the health
    # endpoint and the banner that explain exactly that, leaving an operator
    # with a service that will not start and no page to read.
    log.error("Could not sweep interrupted screens: %s", exc)

for _warning in deployment_warnings():
    # logging may not be configured yet under some servers, so print as well.
    log.error(_warning)
    print(f"\n*** {_warning}\n", flush=True)
if not keymap and not cfg.public and not _accounts_possible_quietly():
    # The long form says how to set it; the health warning stays short enough
    # to read in a banner.
    print(f"*** {auth.STARTUP_WARNING}\n", flush=True)


@app.get("/health", tags=["meta"])
def health() -> dict:
    """Unauthenticated liveness probe. Says nothing about the data.

    Carries the version so a deploy can be confirmed as the build you meant to
    ship, and any configuration warnings, so a misconfigured deployment can be
    diagnosed from outside without a key.
    """
    mail = Mailer(cfg)
    schedule = schedule_status()
    return {"status": "ok", "version": VERSION, "queue": queue.backend,
            # Which platform answered, and which deploy of it. During a move
            # between hosts this is how to tell the old site from the new one
            # at a glance: Cloud Run's revision name, or on Render the commit.
            "host": cfg.managed_host or "self-hosted",
            "revision": syscheck.revision(os.environ),
            "database": "postgres" if cfg.dsn.startswith("postgres") else "sqlite",
            "authenticated": bool(keymap),
            # Open to anyone with the address; a key is then for admin only.
            "public": cfg.public,
            "ephemeral_storage": storage_is_ephemeral(),
            # Whether alert emails actually leave: send, redirect, draft or
            # misconfigured — and through which service. No addresses, no keys.
            "alerts": {"mode": mail.status()["mode"],
                       "provider": LABEL_OF_MAIL.get(mail.transport, ""),
                       "paused": cfg.alerts_paused,
                       # Whether bounces can be heard about at all.
                       "bounce_reports": _bounce_reports()},
            # What an approved notice turns into: render_only, draft, send or
            # redirected.
            "notices": {"mode": notice_sending.state(cfg)["mode"]},
            "schedule": schedule["calls"],
            "warnings": deployment_warnings() + schedule["warnings"]}


# How long a scheduled job may go without calling before the site says so. The
# screens schedule asks every half hour, but what matters is whether a
# screening time passed with no call (screen_times.missed); the hours are for
# a site that screens at any time. The alerts check runs once a day.
JOB_QUIET_HOURS = {"screens": 3, "alerts": 30}
JOB_NAMES = {"screens": "Vercel's “scheduled-screens” schedule",
             "alerts": "the daily alerts check (Vercel's “daily-alerts” schedule, and the "
                       "“Daily alerts” workflow on GitHub)"}
JOB_FIXES = {"screens": "Check it on the project's Schedules page in Vercel, where it can also "
                        "be run by hand. An admin can still run a watchlist from the site.",
             "alerts": "Check the schedule on the project's Schedules page in Vercel, and the "
                       "workflow's runs in the repository's Actions tab."}


def schedule_status() -> dict:
    """When each scheduled job last called the site and last did work, and a
    warning for each that has gone quiet while it has work to do.

    Only where screens run inside requests (Vercel): there the site has no
    scheduler of its own, and a job that stops calling stops everything it
    does without a sound. Seen in November 2026, when four days passed with no
    scheduled screen and nothing on the site said so."""
    if queue.backend != "request":
        return {"calls": {}, "warnings": []}
    site = store_for(auth.DEFAULT_TENANT)
    try:
        calls = site.job_calls()
        has = {"screens": bool(site.all_active_watchlists()),
               "alerts": bool(site.alert_workspaces_due("9999-12-31"))}
    except Exception as exc:            # noqa: BLE001 - /health must answer
        log.warning("could not read the job calls: %s", exc)
        return {"calls": {}, "warnings": []}
    warnings = []
    for job, hours in JOB_QUIET_HOURS.items():
        last = (calls.get(job) or {}).get("asked_at") or ""
        if not has[job]:
            continue
        missed = (screen_times.missed_setting(last, cfg.screen_times, cfg.timezone)
                  if job == "screens" else None)
        if missed is False or (missed is None and last and last >= _hours_ago(hours)):
            continue
        said = (f"last called this site at {last[:16].replace('T', ' ')} UTC"
                if last else "has not called this site yet")
        if missed and last:
            what = (f", before the {missed[0]} screening time, so watchlists were not "
                    f"re-screened then")
        elif missed:
            what = f", so watchlists were not re-screened at the {missed[0]} screening time"
        else:
            what = (", so watchlists are not being re-screened" if job == "screens"
                    else ", so alert lists are not being checked for news")
        warnings.append(f"Scheduled jobs: {JOB_NAMES[job]} {said}{what}. {JOB_FIXES[job]}")
    return {"calls": {job: {"asked_at": c.get("asked_at"), "status": c.get("status"),
                            "worked_at": c.get("worked_at")} for job, c in calls.items()},
            "warnings": warnings}


def _probe_client():
    from ..httpclient import HttpClient
    return HttpClient(cfg)


@app.get("/v1/system/check", tags=["meta"])
def system_check(request: Request, store: Store = Depends(admin_store)) -> dict:
    """Try, for real, each thing this deployment has to be able to do, and
    count what is stored.

    For moving between hosts: the checks say whether a new site can do the
    work, not merely answer; the counts, read on the old site and the new,
    say whether everything was copied. Takes a few seconds. Settings are
    named, never shown. On a public site it needs the admin key: each check
    writes to the database and asks six outside services.
    """
    return syscheck.run(cfg, store, _probe_client(), _base_url(request),
                        Mailer(cfg).status(), environ=os.environ,
                        queue_backend=queue.backend, version=VERSION)


# --------------------------------------------------------------- accounts

def _secure_cookie(request: Request) -> bool:
    """Mark the cookie Secure whenever the site is reached over HTTPS — directly,
    behind a proxy that says so, or as configured. Plain HTTP is left working
    for a laptop on localhost."""
    return (request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto", "").startswith("https")
            or cfg.public_url.startswith("https://"))


def _require_client_header(request: Request) -> None:
    # Signing in or out from another site's page would let it choose whose
    # account this browser uses.
    if request.headers.get(accounts.CLIENT_HEADER) != "web":
        raise HTTPException(403, "This request did not come from the site's own pages.")


def _start_session(request: Request, response: Response, user: dict) -> None:
    token, hashed = accounts.new_session_token()
    store_for(auth.DEFAULT_TENANT).create_session(hashed, user["user_id"],
                                                  accounts.SESSION_DAYS)
    response.set_cookie(accounts.COOKIE, token, max_age=accounts.SESSION_DAYS * 86400,
                        httponly=True, samesite="lax", secure=_secure_cookie(request),
                        path="/")


def _account(user: dict) -> dict:
    """What the page is told about the signed-in account. Never the hash."""
    org = store_for(auth.DEFAULT_TENANT).organisation(user["tenant_id"]) or {}
    return {"email": user["email"], "name": user.get("name") or "",
            "workspace": user["tenant_id"],
            "organisation": org.get("name") or user["tenant_id"],
            "role": user.get("role") or "owner",
            "email_verified": bool(user.get("email_verified_at")),
            "portfolio_key": user.get("portfolio_key") or "",
            "portfolio_id": user.get("portfolio_id") or "",
            # False for an account made by signing up: what it sends goes to its
            # own organisation's confirmed addresses, and to people who agree.
            "vouched": _vouched_account(user),
            "created_at": user["created_at"], "last_login_at": user.get("last_login_at")}


def _send_account_email(request: Request, to: str, subject: str, text: str,
                        link: str) -> dict:
    """Send one account email: to the person, never redirected.

    With no mail service connected nothing can leave, and the link is written
    to the server log instead — the only way to finish setting up a site that
    has not connected one yet. Once a service is connected, links never reach
    the log.
    """
    mailer = Mailer(cfg)
    text, _ = names.greet(text, None,
                          names.first_name_for(store_for(auth.DEFAULT_TENANT), to))
    delivery = mailer.send([to], subject, text, redirectable=False)
    if delivery.status != "sent":
        if not mailer.transport:
            log.warning("No mail service is connected, so this email was not sent. "
                        "To: %s. Subject: %s. Link: %s", to, subject, link)
        else:
            log.warning("account email to %s not sent: %s", to, delivery.detail)
    return {"sent": delivery.status == "sent", "status": delivery.status,
            "detail": "" if delivery.status == "sent" else (
                "This site has no mail service connected, so no email was sent."
                if not mailer.transport else
                "The email could not be sent. Try again in a few minutes.")}


NO_SITE_ADDRESS = (
    "This site does not know its own address, so it cannot email a link that "
    "signs someone in. Set FOCI_PUBLIC_URL to the site's address (for example "
    "https://contractscreener.com) and restart.")


def _account_link_base(request: Request) -> str:
    """Where links in account emails point, or "" when that cannot be trusted.

    A reset, confirmation or invitation link carries a token that signs
    someone in. Built from the address the request arrived on, it would
    follow the request's Host header, which the sender chooses. An attacker
    could then ask for a reset of someone else's password with
    `Host: evil.example`, and the email would send the token to their site.
    So these links use the configured address only (cfg.public_url, which
    Vercel and Render fill in themselves). The one exception is a request to
    this machine's own loopback address, for running locally.
    """
    if cfg.public_url:
        return cfg.public_url.rstrip("/")
    host = (request.url.hostname or "").lower().strip("[]")
    if host == "localhost" or host.startswith("127.") or host == "::1":
        return str(request.base_url).rstrip("/")
    return ""


def _link(request: Request, path: str) -> str:
    """An account-email link, or "" when the site's address is not known."""
    base = _account_link_base(request)
    return f"{base}{path}" if base else ""


def _no_address_result() -> dict:
    log.warning(NO_SITE_ADDRESS)
    return {"sent": False, "status": "no_site_address", "detail": NO_SITE_ADDRESS}


def _send_verification(request: Request, user: dict) -> dict:
    if not _account_link_base(request):
        return _no_address_result()
    token, hashed = accounts.new_session_token()
    store = store_for(auth.DEFAULT_TENANT)
    store.create_account_token(hashed, purpose="verify", email=user["email"],
                               user_id=user["user_id"], hours=accounts.VERIFY_HOURS)
    link = _link(request, f"/account/verify/{token}")
    org = (store.organisation(user["tenant_id"]) or {}).get("name", "")
    subject, text = accounts.verify_email(link, org)
    return _send_account_email(request, user["email"], subject, text, link)


@app.get("/v1/auth/status", tags=["accounts"])
def auth_status(request: Request) -> dict:
    """Whether this browser is signed in, and whether accounts can be made.

    No key needed: the sign-in page asks before anyone has signed in. A page
    holding the admin key sends it, and hears whether the site knows it.
    """
    user = session_user(request)
    presented = _key_presented(request.headers.get("authorization", ""),
                               request.headers.get("x-api-key", ""))
    return {"signed_in": user is not None,
            "account": _account(user) if user else None,
            "signup": accounts.signup_mode(_signup()),
            # Whether anyone has an account yet, so the sign-up form can say how
            # the first is made.
            "accounts": _accounts_exist(),
            "keys": bool(keymap), "public": cfg.public,
            # None when no key was sent.
            "key_accepted": (bool(auth.resolve_tenant(keymap, presented))
                             if presented else None),
            # Whether a screen asked for now starts now, and if not, when.
            "screening": {**{k: v for k, v in _screening_now().items()
                             if k in ("open", "next", "times")},
                          "instant": _run_later(request) is None,
                          # An admin can screen again at any time, and screen
                          # a whole office now, run after run.
                          "admin": _request_vouched(request)}}


def _accounts_exist() -> bool:
    try:
        return store_for(auth.DEFAULT_TENANT).count_users() > 0
    except Exception:            # noqa: BLE001 - the page asks; the database answers elsewhere
        return True


@app.post("/v1/auth/signup", status_code=201, tags=["accounts"])
def signup(body: Credentials, request: Request, response: Response,
           authorization: str = Header(default=""),
           x_api_key: str = Header(default="")) -> dict:
    """Create an account with its own empty workspace, and sign it in.

    On a public site anyone may (FOCI_SIGNUP, `accounts.signup_setting`), and
    the workspace has everything the site does, for that person's own work.
    What it emails is held to people who asked for it (`vouched`).

    Made by someone holding an API key, the account belongs to that key's
    workspace instead, as an owner, whatever FOCI_SIGNUP says. The key already
    does everything there; this gives it a name. It is how the people who look
    after a site with no command line — Vercel's — sign in to the data already
    on it ("default"), as `foci-screen add-user --workspace` does elsewhere.
    """
    _require_client_header(request)
    try:
        email = accounts.normalise_email(body.email)
        accounts.check_password(body.password)
    except accounts.AccountError as exc:
        raise HTTPException(422, str(exc)) from exc
    presented = _key_presented(authorization, x_api_key)
    key_tenant = auth.resolve_tenant(keymap, presented) if presented else ""
    if presented and not key_tenant:
        raise HTTPException(401, "That API key is not one this site knows.")
    setting = _signup()
    if not key_tenant and not accounts.signup_allowed(setting, email):
        raise HTTPException(
            403, "New accounts are not being taken here"
                 + ("" if accounts.signup_mode(setting) == "closed"
                    else " for that address") + ". Ask the site's owner to invite you"
                 + (" — or, if you look after the site, give its admin key in the form."
                    if keymap else "."))
    store = store_for(auth.DEFAULT_TENANT)
    if not key_tenant and store.users_created_since(_today()) >= accounts.SIGNUPS_PER_DAY:
        raise HTTPException(429, "This site has taken as many new accounts as it can today. "
                                 "Please try again tomorrow.")
    try:
        user = store.create_user(email=email,
                                 password_hash=accounts.hash_password(body.password),
                                 tenant_id=key_tenant or accounts.new_tenant_id(),
                                 role="owner", organisation=body.organisation,
                                 self_made=not key_tenant, name=body.name)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    store.record_login(user["user_id"], True, max_failures=accounts.MAX_FAILURES,
                       lock_minutes=accounts.LOCK_MINUTES)
    _start_session(request, response, user)
    email_result = _send_verification(request, user)
    return {"account": _account(store.user_by_id(user["user_id"])),
            "verification_email": email_result}


# ------------------------------------------------- links sent by email

@app.get("/account/verify/{token}", include_in_schema=False)
def verify_address(token: str) -> HTMLResponse:
    """Confirm an address from the link in its email.

    Acting on the GET is deliberate here, unlike unsubscribing: what is being
    proved is that the link reached this mailbox, and a mail scanner opening it
    proves the same thing.
    """
    store = store_for(auth.DEFAULT_TENANT)
    hashed = accounts.token_hash(token)
    row = store.account_token(hashed, "verify")
    if row is None or not row.get("user_id") or not store.use_account_token(hashed):
        return _link_page("Link not valid",
                          "<p>This confirmation link has expired or has already been "
                          "used. Sign in and choose “Send the link again” to get a new "
                          "one.</p><p><a href=\"/\">Go to Contract Screener</a></p>", 404)
    store.mark_email_verified(row["user_id"])
    return _link_page("Address confirmed",
                      "<p>Thank you — your email address is confirmed.</p>"
                      "<p><a href=\"/\">Continue to Contract Screener</a></p>")


@app.post("/v1/me/verify", tags=["accounts"])
def resend_verification(request: Request) -> dict:
    """Send the confirmation link again."""
    user = _signed_in(request)
    if user.get("email_verified_at"):
        return {"already": True}
    store = store_for(auth.DEFAULT_TENANT)
    if accounts.too_soon(store.last_account_token(user["email"], "verify")):
        raise HTTPException(429, "A link was sent a moment ago. Give it a couple of "
                                 "minutes to arrive, and check the spam folder.")
    if store.account_tokens_since("verify", _today(), email=user["email"]) \
            >= accounts.VERIFY_EMAILS_PER_DAY:
        raise HTTPException(429, "Several links have gone to this address today. Check the "
                                 "spam folder, or try again tomorrow.")
    return {"email": _send_verification(request, user)}


FORGOT_REPLY = ("If that address has an account here, an email with a link to choose a "
                "new password is on its way. The link works once, for an hour.")


@app.post("/v1/auth/forgot", tags=["accounts"])
def forgot_password(body: EmailOnly, request: Request) -> dict:
    """Email a reset link. The reply is the same whether or not the address
    has an account, so the form cannot be used to find out who does."""
    _require_client_header(request)
    reply = {"detail": FORGOT_REPLY,
             "mail_connected": bool(Mailer(cfg).transport) and not Mailer(cfg).switched_off}
    try:
        email = accounts.normalise_email(body.email)
    except accounts.AccountError:
        return reply
    store = store_for(auth.DEFAULT_TENANT)
    user = store.user_by_email(email)
    if user is None or accounts.too_soon(store.last_account_token(email, "reset")):
        return reply
    if not _account_link_base(request):
        # The same reply, so the form still says nothing about who has an
        # account. The operator learns why from the log.
        _no_address_result()
        return reply
    token, hashed = accounts.new_session_token()
    store.create_account_token(hashed, purpose="reset", email=email,
                               user_id=user["user_id"], hours=accounts.RESET_HOURS)
    link = _link(request, f"/#/reset/{token}")
    subject, text = accounts.reset_email(link)
    _send_account_email(request, email, subject, text, link)
    return reply


@app.post("/v1/auth/reset", tags=["accounts"])
def reset_password(body: TokenPassword, request: Request, response: Response) -> dict:
    """Choose a new password from a reset link, and sign in with it."""
    _require_client_header(request)
    store = store_for(auth.DEFAULT_TENANT)
    hashed = accounts.token_hash(body.token)
    row = store.account_token(hashed, "reset")
    if row is None:
        raise HTTPException(410, "This reset link has expired or has already been used. "
                                 "Ask for a new one from “Forgot password?”.")
    try:
        accounts.check_password(body.password)
    except accounts.AccountError as exc:
        raise HTTPException(422, str(exc)) from exc
    user = store.user_by_id(row["user_id"] or "")
    if user is None or not store.use_account_token(hashed):
        raise HTTPException(410, "This reset link is no longer valid.")
    store.set_password(user["user_id"], accounts.hash_password(body.password))
    # The link reached the mailbox, which is what confirming proves.
    store.mark_email_verified(user["user_id"])
    store.record_login(user["user_id"], True, max_failures=accounts.MAX_FAILURES,
                       lock_minutes=accounts.LOCK_MINUTES)
    _start_session(request, response, user)
    return {"account": _account(store.user_by_id(user["user_id"]))}


def _live_invite(token: str) -> tuple[str, dict]:
    store = store_for(auth.DEFAULT_TENANT)
    hashed = accounts.token_hash(token)
    row = store.account_token(hashed, "invite")
    if row is None:
        raise HTTPException(410, "This invitation has expired, has been withdrawn, or "
                                 "has already been used. Ask for a new one.")
    return hashed, row


@app.get("/v1/auth/invite/{token}", tags=["accounts"])
def read_invite(token: str) -> dict:
    """What an invitation link is for, so its page can say so before anyone
    commits to anything."""
    _, row = _live_invite(token)
    store = store_for(auth.DEFAULT_TENANT)
    org = store.organisation(row["tenant_id"] or "") or {}
    return {"email": row["email"], "organisation": org.get("name", ""),
            "invited_by": row.get("invited_by") or "", "role": row.get("role") or "member",
            "has_account": store.user_by_email(row["email"]) is not None}


@app.post("/v1/auth/join", tags=["accounts"])
def join_organisation(body: TokenPassword, request: Request, response: Response) -> dict:
    """Accept an invitation: create the account in that organisation, signed in."""
    _require_client_header(request)
    hashed, row = _live_invite(body.token)
    store = store_for(auth.DEFAULT_TENANT)
    if store.user_by_email(row["email"]):
        raise HTTPException(409, "That address already has an account, and an account "
                                 "belongs to one organisation. Sign in instead.")
    try:
        accounts.check_password(body.password)
    except accounts.AccountError as exc:
        raise HTTPException(422, str(exc)) from exc
    if not store.use_account_token(hashed):
        raise HTTPException(410, "This invitation has just been used.")
    user = store.create_user(email=row["email"],
                             password_hash=accounts.hash_password(body.password),
                             tenant_id=row["tenant_id"], role=row.get("role") or "member",
                             verified=True, name=body.name)
    store.record_login(user["user_id"], True, max_failures=accounts.MAX_FAILURES,
                       lock_minutes=accounts.LOCK_MINUTES)
    _start_session(request, response, user)
    return {"account": _account(store.user_by_id(user["user_id"]))}


WRONG_LOGIN = "That email address and password do not match an account."


@app.post("/v1/auth/login", tags=["accounts"])
def login(body: Credentials, request: Request, response: Response) -> dict:
    _require_client_header(request)
    store = store_for(auth.DEFAULT_TENANT)
    user = store.user_by_email((body.email or "").strip().lower())
    if user is None:
        accounts.burn_time(body.password)       # as slow as a wrong password
        raise HTTPException(401, WRONG_LOGIN)
    locked = str(user.get("locked_until") or "")
    if locked and locked > datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"):
        raise HTTPException(
            429, f"Too many wrong passwords. This account is locked for "
                 f"{accounts.LOCK_MINUTES} minutes from the last attempt.")
    ok = accounts.verify_password(body.password, user["password_hash"])
    store.record_login(user["user_id"], ok, max_failures=accounts.MAX_FAILURES,
                       lock_minutes=accounts.LOCK_MINUTES)
    if not ok:
        raise HTTPException(401, WRONG_LOGIN)
    if accounts.needs_rehash(user["password_hash"]):
        store.set_password(user["user_id"], accounts.hash_password(body.password))
    _start_session(request, response, user)
    return {"account": _account(store.user_by_id(user["user_id"]))}


@app.post("/v1/auth/logout", status_code=204, tags=["accounts"])
def logout(request: Request) -> Response:
    _require_client_header(request)
    token = request.cookies.get(accounts.COOKIE, "")
    if token:
        store_for(auth.DEFAULT_TENANT).end_session(accounts.token_hash(token))
    response = Response(status_code=204)
    response.delete_cookie(accounts.COOKIE, path="/")
    return response


def _signed_in(request: Request) -> dict:
    user = session_user(request)
    if user is None:
        raise HTTPException(401, "Sign in first.")
    if request.method not in _SAFE_METHODS:
        _require_client_header(request)
    return user


@app.get("/v1/me", tags=["accounts"])
def me(request: Request) -> dict:
    """The signed-in account: its address, workspace and saved portfolio."""
    return {"account": _account(_signed_in(request))}


@app.put("/v1/me/name", tags=["accounts"])
def set_my_name(body: NameChange, request: Request) -> dict:
    """What the site's emails call you ("Hello Jordan,"). Empty: no name."""
    user = _signed_in(request)
    store = store_for(auth.DEFAULT_TENANT)
    store.set_user_name(user["user_id"], body.name)
    return {"account": _account(store.user_by_id(user["user_id"]))}


# --------------------------------------------------- what you have been doing
# The signed-in dashboard: searches, contractors opened and screens started by
# this account — not everything its workspace has ever screened. Recorded as
# they happen, seen by the account alone, and cleared by it.

def _remember(request: Request, kind: str, target: str, label: str = "") -> None:
    user = session_user(request)
    if user is None:
        return
    try:
        store_for(auth.DEFAULT_TENANT).remember_activity(user["user_id"], kind, target,
                                                         label)
    except Exception as exc:          # noqa: BLE001 - never fail the search over it
        log.warning("could not note %s for the dashboard: %s", kind, exc)


@app.get("/v1/me/activity", tags=["accounts"])
def my_activity(request: Request) -> dict:
    """What this account has searched for, opened and screened, newest first,
    with where each contractor and screen stands now."""
    user = _signed_in(request)
    site = store_for(auth.DEFAULT_TENANT)
    store = store_for(user["tenant_id"])
    companies = []
    opened = site.activity(user["user_id"], "company", 10)
    severities = store.latest_severities([row["target"] for row in opened])
    for row in opened:
        latest = severities.get(row["target"]) or {}
        companies.append({"key": row["target"], "name": row["label"], "at": row["at"],
                          "severity": latest.get("severity"),
                          "last_screened": latest.get("created_at")})
    _with_ratings(store, companies, key="key")
    screens = []
    for row in site.activity(user["user_id"], "screen", 8):
        run = store.get_run(row["target"]) or {}
        screens.append({"run_id": row["target"], "subject": row["label"], "at": row["at"],
                        "status": run.get("status") or "removed"})
    return {"searches": [{"query": r["label"], "at": r["at"]}
                         for r in site.activity(user["user_id"], "search", 12)],
            "companies": companies, "screens": screens}


@app.delete("/v1/me/activity", status_code=204, tags=["accounts"])
def clear_my_activity(request: Request) -> Response:
    """Forget this account's searches and what it opened. Nothing screened goes."""
    user = _signed_in(request)
    store_for(auth.DEFAULT_TENANT).clear_activity(user["user_id"])
    return Response(status_code=204)


@app.put("/v1/me/portfolio", tags=["accounts"])
def save_my_portfolio(body: AccountPortfolio, request: Request) -> dict:
    """Keep the portfolio key on the account, so it follows the person to
    another browser. An empty key clears it.

    An alert list that was following the old key follows the new one, so a
    company added from any computer is watched — the browser that started the
    list may never hear of the change.
    """
    user = _signed_in(request)
    key = body.portfolio_key.strip()
    loaded = None
    if key:
        try:
            loaded = portfolio_keys.decode(key)
        except portfolio_keys.PortfolioKeyError as exc:
            raise HTTPException(400, str(exc)) from exc
    store = store_for(auth.DEFAULT_TENANT)
    old = (user.get("portfolio_key") or "").strip()
    if loaded is not None:
        # The open one in the account's list takes the newer key; with none
        # open, this is a new portfolio, and joins the list.
        open_id = user.get("portfolio_id") or ""
        if open_id and not store.account_portfolio(user["user_id"], open_id):
            open_id = ""
        store.keep_account_portfolio(user["user_id"], loaded.name, key, open_id)
    else:
        store.set_user_portfolio(user["user_id"], "")
    if old and key and old != key:
        _follow_portfolio(store_for(user["tenant_id"]), old, key)
    return {"account": _account(store.user_by_id(user["user_id"]))}


# ----------------------------------------------- an account's portfolios
# Several, so one person can watch one portfolio per client and switch
# between them on any computer. The open one is the account's portfolio as
# the rest of the site knows it (PUT /v1/me/portfolio); each one's alert list
# follows it, matched by its key.

def _listed(row: dict) -> dict:
    scope = None
    try:
        decoded = portfolio_keys.decode(row["portfolio_key"])
        scope = decoded.scope
        companies = None if scope else len(decoded.companies)
    except portfolio_keys.PortfolioKeyError:
        companies = None
    return {"portfolio_id": row["portfolio_id"], "name": row["name"],
            "portfolio_key": row["portfolio_key"], "companies": companies,
            "scope": (scope or {}).get("label") or None, "updated_at": row["updated_at"]}


@app.get("/v1/me/portfolios", tags=["accounts"])
def my_portfolios(request: Request) -> dict:
    """The account's portfolios, and which is open. An account that had a
    portfolio before the list existed finds it there."""
    user = _signed_in(request)
    store = store_for(auth.DEFAULT_TENANT)
    key = (user.get("portfolio_key") or "").strip()
    if key and not (user.get("portfolio_id")
                    and store.account_portfolio(user["user_id"], user["portfolio_id"])):
        try:
            name = portfolio_keys.decode(key).name
        except portfolio_keys.PortfolioKeyError:
            name = "Portfolio"
        store.keep_account_portfolio(user["user_id"], name, key)
        user = store.user_by_id(user["user_id"])
    return {"open": user.get("portfolio_id") or "",
            "portfolios": [_listed(r) for r in store.account_portfolios(user["user_id"])]}


@app.post("/v1/me/portfolios", status_code=201, tags=["accounts"])
def add_portfolio(body: AccountPortfolio, request: Request) -> dict:
    """Add a portfolio to the account — one sent by email, say — and open it.
    The one open before stays in the list. One already there is opened, not
    listed twice."""
    user = _signed_in(request)
    key = body.portfolio_key.strip()
    try:
        loaded = portfolio_keys.decode(key)
    except portfolio_keys.PortfolioKeyError as exc:
        raise HTTPException(400, str(exc)) from exc
    store = store_for(auth.DEFAULT_TENANT)
    same = next((r for r in store.account_portfolios(user["user_id"])
                 if r["portfolio_key"] == key), None)
    if same:
        store.open_account_portfolio(user["user_id"], same["portfolio_id"])
    else:
        store.keep_account_portfolio(user["user_id"], loaded.name, key)
    return {"account": _account(store.user_by_id(user["user_id"]))}


@app.post("/v1/me/portfolios/{portfolio_id}/open", tags=["accounts"])
def open_portfolio(portfolio_id: str, request: Request) -> dict:
    user = _signed_in(request)
    store = store_for(auth.DEFAULT_TENANT)
    if not store.open_account_portfolio(user["user_id"], portfolio_id):
        raise HTTPException(404, "That portfolio is not in your account.")
    return {"account": _account(store.user_by_id(user["user_id"]))}


@app.delete("/v1/me/portfolios/{portfolio_id}", status_code=204, tags=["accounts"])
def remove_portfolio(portfolio_id: str, request: Request) -> Response:
    """Take a portfolio out of the account. Its alert list, if it has one, goes
    on: the people on it chose to be, and may not be you."""
    user = _signed_in(request)
    if not store_for(auth.DEFAULT_TENANT).delete_account_portfolio(user["user_id"],
                                                                   portfolio_id):
        raise HTTPException(404, "That portfolio is not in your account.")
    return Response(status_code=204)


def _follow_portfolio(store: Store, old_key: str, new_key: str) -> int:
    """Move every alert list on `old_key` to `new_key`: its companies become the
    portfolio's, and those just added are baselined, so their history is not
    sent as news. Returns how many lists moved."""
    loaded = portfolio_keys.decode(new_key)
    companies = [c.key for c in loaded.companies]
    moved = 0
    for sub in store.alert_subscriptions():
        if (sub.get("portfolio_key") or "").strip() != old_key:
            continue
        store.save_alert_subscription(
            subscription_id=sub["subscription_id"], name=loaded.name, emails=sub["emails"],
            companies=companies, portfolio_key=new_key, active=sub["active"])
        alerts_engine.baseline(store, sub["subscription_id"],
                               [c for c in companies if c not in set(sub["companies"])])
        moved += 1
    return moved


# Addresses one person may email portfolios to in a day: plenty for sharing,
# not enough to make the site a way to send mail.
PORTFOLIO_EMAILS_PER_DAY = 25


@app.post("/v1/portfolio/email", tags=["accounts"])
def email_portfolio(body: PortfolioEmailRequest, request: Request) -> dict:
    """Email a portfolio — its companies, their latest severity, a link that
    opens it, and its key — to yourself, or to colleagues.

    Only for someone signed in, who is named in the email to anyone else and
    gets their replies. Copies to others go through the pilot redirect, as
    alerts do; a copy to yourself does not. An account made by signing up
    sends only to its own organisation's confirmed addresses (`vouched`).
    """
    user = _signed_in(request)
    who = user["email"]
    try:
        portfolio_keys.decode(body.key)
    except portfolio_keys.PortfolioKeyError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not _vouched_account(user):
        _only_own_people(user, body.to, "a portfolio by email")
    since = (datetime.now(timezone.utc) - timedelta(days=1)).replace(
        microsecond=0, tzinfo=None).isoformat() + "Z"
    log_store = store_for(auth.DEFAULT_TENANT)
    if log_store.portfolio_emails_since(who, since) + len(body.to) > PORTFOLIO_EMAILS_PER_DAY:
        raise HTTPException(429, f"That would pass {PORTFOLIO_EMAILS_PER_DAY} addresses in a "
                                 f"day, the most one person can email portfolios to. Try "
                                 f"again tomorrow.")
    view = load_portfolio(PortfolioKey(key=body.key), store_for(user["tenant_id"]))
    base = _base_url(request)
    mailer = Mailer(cfg)
    outcomes = []
    site = store_for(auth.DEFAULT_TENANT)
    if who in body.to:
        subject, text, html = portfolio_mail.compose(view, body.key, base, note=body.note)
        text, html = names.greet(text, html, names.first_name_for(site, who))
        outcomes.append(mailer.send([who], subject, text, html, redirectable=False))
    others = [a for a in body.to if a != who]
    if others:
        subject, text, html = portfolio_mail.compose(view, body.key, base, sent_by=who,
                                                     note=body.note)
        outcomes.append(mailer.send(
            others, subject, text, html, reply_to=who,
            personalize=lambda address: (
                *names.greet(text, html, names.first_name_for(site, address)), {})))
    statuses = {d.status for d in outcomes}
    status = statuses.pop() if len(statuses) == 1 else "partial"
    detail = " ".join(d.detail for d in outcomes if d.detail)
    log_store.log_portfolio_email(who, view["name"], body.to, status, detail)
    return {"status": status, "recipients": [a for d in outcomes for a in d.recipients],
            "detail": detail}


@app.post("/v1/me/password", status_code=204, tags=["accounts"])
def change_password(body: PasswordChange, request: Request) -> Response:
    """Change the password. Every session ends, this one included: a password
    is changed because someone else may know it."""
    user = _signed_in(request)
    if not accounts.verify_password(body.current_password, user["password_hash"]):
        raise HTTPException(403, "The current password is not right.")
    try:
        accounts.check_password(body.new_password)
    except accounts.AccountError as exc:
        raise HTTPException(422, str(exc)) from exc
    store_for(auth.DEFAULT_TENANT).set_password(
        user["user_id"], accounts.hash_password(body.new_password))
    response = Response(status_code=204)
    response.delete_cookie(accounts.COOKIE, path="/")
    return response


# ------------------------------------------------------------ organisation

def _owner(request: Request) -> dict:
    user = _signed_in(request)
    if (user.get("role") or "owner") != "owner":
        raise HTTPException(403, "Only an owner of the organisation can do that.")
    return user


@app.get("/v1/org", tags=["accounts"])
def my_organisation(request: Request) -> dict:
    """The signed-in account's organisation: its people and open invitations."""
    user = _signed_in(request)
    store = store_for(auth.DEFAULT_TENANT)
    org = store.organisation(user["tenant_id"]) or {"name": user["tenant_id"]}
    owner = (user.get("role") or "owner") == "owner"
    return {"name": org["name"], "you": user["user_id"], "owner": owner,
            "members": [{**m, "email_verified": bool(m.pop("email_verified_at"))}
                        for m in store.organisation_members(user["tenant_id"])],
            "invites": [{"email": i["email"], "role": i["role"],
                         "invited_by": i["invited_by"], "expires_at": i["expires_at"]}
                        for i in store.pending_invites(user["tenant_id"])] if owner else []}


@app.put("/v1/org", tags=["accounts"])
def rename_organisation(body: OrganisationRename, request: Request) -> dict:
    user = _owner(request)
    store_for(auth.DEFAULT_TENANT).rename_organisation(user["tenant_id"], body.name)
    return my_organisation(request)


@app.post("/v1/org/invites", status_code=201, tags=["accounts"])
def invite_member(body: InviteRequest, request: Request) -> dict:
    """Invite someone by email. An address that already has an account cannot
    be invited: every account belongs to exactly one organisation.

    When the email cannot be sent, the link comes back in the reply so the
    owner can pass it on themselves.
    """
    user = _owner(request)
    try:
        email = accounts.normalise_email(body.email)
    except accounts.AccountError as exc:
        raise HTTPException(422, str(exc)) from exc
    store = store_for(auth.DEFAULT_TENANT)
    if not _vouched_account(user):
        # The invitation carries the organisation's name, which its owner
        # chose, to an address they typed.
        if not user.get("email_verified_at"):
            raise HTTPException(403, "Confirm your own email address before inviting "
                                     "anyone: use the link we emailed you, or “Send the "
                                     "link again” under your account.")
        if store.account_tokens_since("invite", _today(), tenant_id=user["tenant_id"]) \
                >= accounts.INVITES_PER_DAY:
            raise HTTPException(429, f"{accounts.INVITES_PER_DAY} invitations have gone "
                                     f"out from this organisation today, the most it can "
                                     f"send in a day. Try again tomorrow.")
    if store.user_by_email(email):
        raise HTTPException(409, "That address already has an account. An account "
                                 "belongs to one organisation, so it cannot be invited.")
    if not _account_link_base(request):
        raise HTTPException(503, NO_SITE_ADDRESS)
    last = store.last_account_token(email, "invite")
    if last and last.get("tenant_id") == user["tenant_id"] and accounts.too_soon(last):
        raise HTTPException(429, "An invitation went to that address a moment ago.")
    store.revoke_invites(user["tenant_id"], email)      # one live invitation at a time
    token, hashed = accounts.new_session_token()
    store.create_account_token(hashed, purpose="invite", email=email,
                               tenant_id=user["tenant_id"], role=body.role,
                               invited_by=user["email"], hours=accounts.INVITE_HOURS)
    link = _link(request, f"/#/join/{token}")
    org = (store.organisation(user["tenant_id"]) or {}).get("name", "")
    subject, text = accounts.invite_email(link, org, user["email"])
    result = _send_account_email(request, email, subject, text, link)
    return {"email": email, "role": body.role, "delivery": result,
            "link": "" if result["sent"] else link}


@app.delete("/v1/org/invites/{email}", status_code=204, tags=["accounts"])
def withdraw_invite(email: str, request: Request) -> Response:
    user = _owner(request)
    if not store_for(auth.DEFAULT_TENANT).revoke_invites(user["tenant_id"],
                                                         email.strip().lower()):
        raise HTTPException(404, "No open invitation for that address.")
    return Response(status_code=204)


@app.delete("/v1/org/members/{user_id}", status_code=204, tags=["accounts"])
def remove_member(user_id: str, request: Request) -> Response:
    """Remove someone from the organisation, which deletes their account (an
    account has no existence outside its organisation). Their work stays."""
    user = _owner(request)
    store = store_for(auth.DEFAULT_TENANT)
    target = store.user_by_id(user_id)
    if target is None or target["tenant_id"] != user["tenant_id"]:
        raise HTTPException(404, "No such member.")
    if target["user_id"] == user["user_id"]:
        raise HTTPException(409, "You cannot remove yourself.")
    store.remove_user(user_id)
    return Response(status_code=204)


@app.get("/v1/config", tags=["meta"])
def configuration(tenant: str = Depends(require_tenant),
                  admin: bool = Depends(is_admin)) -> dict:
    """Which connectors this deployment can actually run."""
    redirect = cfg.email_redirect_to if admin else consent.mask_text(cfg.email_redirect_to)
    return {"tenant": tenant, "connectors": cfg.availability(),
            "queue": queue.backend,
            "gmail": {"enabled": cfg.gmail_enabled, "send": cfg.gmail_send,
                      "redirect_to": redirect or None}}


# ---------------------------------------------------------------- screens

def _run_later(request: Request, first: bool = False) -> dict | None:
    """None when a screen asked for now may start now; otherwise when it will
    start, for the reply.

    A first screen — a firm, an agency or a watchlist never screened here —
    starts now, whoever asks. Screening again is the routine's job, at the
    screening times (FOCI_SCREEN_TIMES), except that an admin
    (`_request_vouched`) can have it done at any time."""
    window = _screening_now()
    if first or window["open"] or _request_vouched(request):
        return None
    return {"status": "scheduled", "next": window["next"], "times": window["times"]}


def _first_screen(store: Store, body: ScreenRequest) -> bool:
    """Whether a screen is the first of its subject here: a contractor never
    screened, an agency or office with nothing read yet."""
    if body.recipient:
        return not store.screened_before(store.resolve_entity_key(body.recipient))
    if body.scope:
        return not store.scope_index_rows(body.scope)
    column, value = (("sub_agency", body.sub_agency) if body.sub_agency
                     else ("agency", body.agency))
    return not store.contracts_where(column, value, 1)


@app.post("/v1/screens", status_code=202, tags=["screens"],
          dependencies=[Depends(visitor_limit("screens"))])
def create_screen(body: ScreenRequest, request: Request,
                  tenant: str = Depends(require_tenant)) -> dict:
    """Start a screen. An admin's starts at once; anyone else's at once during
    a screening time, and otherwise waits for the next (`scheduled`)."""
    store = store_for(tenant)
    options = body.model_dump()
    # The run row's subject is what identifies it in the history and in the
    # page heading. A recipient screen has no agency, and labelling it with a
    # blank would leave a run nobody can tell apart from the next one.
    subject = body.recipient or body.agency
    later = _run_later(request, first=_first_screen(store, body))
    if later:
        run_id = store.start_run(subject, options, status="scheduled")
        _remember(request, "screen", run_id, subject)
        return {"run_id": run_id, **later}
    run_id = store.start_run(subject, options, status="queued")
    queue.enqueue(tenant, run_id, options, **_hold_for(run_id, request))
    _remember(request, "screen", run_id, subject)
    return {"run_id": run_id, "status": "queued", "backend": queue.backend,
            **_execute_link(run_id)}


def _execute_link(run_id: str) -> dict:
    """Where screens run inside requests, the request that runs this one."""
    if queue.backend != "request":
        return {}
    return {"execute": f"/v1/screens/{run_id}/execute",
            "time_limit_seconds": cfg.screen_seconds}


@app.post("/v1/screens/{run_id}/execute", tags=["screens"])
def execute_screen(run_id: str, tenant: str = Depends(require_tenant)) -> dict:
    """Run a queued screen inside this request, and answer when it ends.

    For a host that gives a function no time once its response has gone
    (Vercel), where a screen cannot carry on in the background. The page
    that started the screen sends this and leaves it open; the screen's own
    page shows its progress meanwhile. It stops at `FOCI_SCREEN_SECONDS` and
    keeps what it finished. A screen already started — by another tab, or a
    second click — is not started again.
    """
    store = store_for(tenant)
    run = store.get_run(run_id)
    if run is None:
        raise HTTPException(404, "No such run.")
    if not store.claim_run(run_id):
        return {"run_id": run_id, "status": run["status"], "started_here": False}
    from .. import jobs as jobs_mod
    result = jobs_mod.run_screen_job(tenant, run_id, _json(run["params"]),
                                     limit_seconds=cfg.screen_seconds)
    finished = store.get_run(run_id) or {}
    return {"run_id": run_id, "status": finished.get("status", result.get("status")),
            "started_here": True}


# ------------------------------------------------- staying awake for a screen
#
# See jobs._hold_open for why. The token is made fresh each time the process
# starts and never leaves it except in the service's requests to itself, so
# the endpoint is no use to anyone else: without the token it is a 404.

_hold_token = secrets.token_urlsafe(24)


def _hold_for(run_id: str, request: Request) -> dict:
    """The hold address for a run, or nothing where holding is not wanted."""
    wanted = cfg.keep_awake_wanted
    if not wanted or queue.backend != "thread":
        return {}
    return {"hold_url": f"{_base_url(request)}/internal/hold/{run_id}",
            "hold_token": _hold_token}


ALERTS_HOLD = "alerts"      # the hold address used while an alert check runs


@app.get("/internal/hold/{run_id}", include_in_schema=False)
def hold_for_screen(run_id: str, request: Request) -> dict:
    """Wait while this process is running the screen — or the alert check —
    then say whether it still is."""
    given = request.headers.get("x-hold-token", "")
    if not secrets.compare_digest(given, _hold_token):
        raise HTTPException(404, "Not Found")

    def running() -> bool:
        return _alerts_running.locked() if run_id == ALERTS_HOLD else queue.is_running(run_id)

    deadline = time.monotonic() + HOLD_SECONDS
    while running() and time.monotonic() < deadline:
        time.sleep(1)
    return {"running": running()}


@app.get("/v1/screens", tags=["screens"])
def list_screens(limit: int = Query(25, ge=1, le=200),
                 store: Store = Depends(tenant_store)) -> dict:
    close_stale_runs(store)
    return {"runs": store.recent_runs(limit=limit)}


@app.delete("/v1/screens/{run_id}", tags=["screens"])
def delete_screen(run_id: str, confirm: bool = Query(False),
                  store: Store = Depends(admin_store)) -> dict:
    """Remove a screen and everything it recorded.

    Without `confirm=true` this reports what would go and deletes nothing,
    because the counts are the only way to tell a stray screen from the run
    holding a quarter's work. Snapshots are not touched: a document's hash is
    shared between tenants, and dropping it would take the change-detection
    baseline away from everyone else watching that company.
    """
    run = store.get_run(run_id)
    if run is None:
        raise HTTPException(404, "No such run.")

    footprint = store.run_footprint(run_id)
    if not confirm:
        return {"run_id": run_id, "subject": run.get("agency"),
                "would_remove": footprint, "deleted": False,
                "detail": "Repeat with confirm=true to delete this run and the "
                          "rows listed in would_remove. It cannot be undone."}

    removed = store.delete_run(run_id)
    log.warning("run %s deleted for tenant %s: %s", run_id, store.tenant_id, removed)
    return {"run_id": run_id, "removed": removed, "deleted": True}


@app.get("/v1/screens/{run_id}", tags=["screens"])
def get_screen(run_id: str, store: Store = Depends(tenant_store)) -> dict:
    close_stale_runs(store)
    run = store.get_run(run_id)
    if run is None:
        raise HTTPException(404, "No such run.")
    payload = {
        "run_id": run["run_id"],
        "status": run["status"],
        "agency": run["agency"],
        "started_at": run["started_at"],
        "finished_at": run["finished_at"],
        "progress": run["progress"],
        "stats": _json(run["stats"]),
        "error": run["error"] or None,
    }
    if run["status"] == "scheduled":
        window = _screening_now()
        payload["screening"] = {"next": window.get("next"), "times": window["times"]}
    if run["status"] == "complete":
        payload["findings"] = store.findings_for_run(run_id)
    return payload


# --------------------------------------------------------------- findings

@app.get("/v1/findings", tags=["findings"])
def list_findings(severity: str = Query("", pattern="^(|info|low|medium|high|critical)$"),
                  since: str = "", entity_key: str = "",
                  limit: int = Query(50, ge=1, le=500),
                  store: Store = Depends(tenant_store)) -> dict:
    """The change feed. Filter by severity and date; newest first."""
    return {"findings": store.search_findings(
        severity=severity, since=since, entity_key=entity_key, limit=limit)}


PAGE_ROWS = 200


def _paged(fetch, limit: int, offset: int) -> tuple[list[dict], bool]:
    """One page of rows, and whether another follows.

    Asked for one row beyond the page; that row says there is more without a
    second query to count.
    """
    rows = fetch(limit + 1, offset)
    return rows[:limit], len(rows) > limit


@app.get("/v1/entities/{entity_key}", tags=["findings"])
def get_entity(entity_key: str, request: Request,
               offset: int = Query(0, ge=0, le=1_000_000),
               limit: int = Query(PAGE_ROWS, ge=1, le=500),
               store: Store = Depends(tenant_store)) -> dict:
    # A company's name, as typed into a portfolio, finds the contractor it was
    # screened as. `entity_key` in the reply says which record answered.
    key = store.resolve_entity_key(entity_key)
    contracts, more = _paged(
        lambda n, off: store.contracts_where("entity_key", key, n, off), limit, offset)
    findings = store.search_findings(entity_key=key, limit=1)
    changes = store.contract_change_events(key, limit=50)
    # A contractor whose every award has been novated away has no awards and
    # may have no finding, but it is the side of the move a reviewer most
    # needs to see. Its page shows where the work went.
    departed = [ch for ch in changes if ch["direction"] == "departed"]
    if not contracts and not findings and not departed:
        raise HTTPException(404, "Nothing recorded for that entity.")

    latest = findings[0] if findings else None
    totals = store.contract_totals("entity_key", key)
    if latest:
        entity = latest.get("entity") or {}
    elif contracts:
        entity = {"name": contracts[0]["entity_name"], "uei": contracts[0]["recipient_uei"]}
    else:
        entity = {"name": store.departed_entity_name(key, departed) or key, "uei": key}
    if offset == 0:
        _remember(request, "company", key, entity.get("name") or key)
    return {
        "entity_key": key,
        "entity": entity,
        # From the contracts table, not the finding payload: an entity screened
        # again with no new signal still has its awards.
        "contracts": contracts,
        # Over every award, not over the page above — see `contract_totals`.
        "obligated": totals["obligated"],
        "contract_count": totals["contract_count"],
        "contracts_shown": len(contracts),
        "contracts_offset": offset,
        "contracts_more": more,
        "latest_finding": latest,
        # With no finding standing, what to call it: minimal risk, or no
        # findings and why (`_rating_state`).
        "rating": None if latest else _rating_state(store.screen_states([key]).get(key)),
        "history": store.entity_history(key),
        # What moved in the award record, one row per event, including awards
        # that have since moved to another contractor. The contracts rows
        # above hold only the present state.
        "record_changes": changes,
    }


@app.get("/v1/entities/{entity_key}/timeline", tags=["findings"])
def entity_timeline(entity_key: str, limit: int = Query(50, ge=1, le=200),
                    store: Store = Depends(tenant_store)) -> dict:
    """Severity over time — what changed, and when."""
    return {"entity_key": entity_key.upper(),
            "timeline": store.entity_history(entity_key, limit=limit)}


# -------------------------------------------------------------- portfolios
#
# A portfolio key carries its own company list, so these routes hold no state
# between calls: minting is pure encoding, and loading is the key plus whatever
# this database happens to know about the companies in it. Nothing here is
# stored, which is why a key still works after the database has been rebuilt.

def _names_on_awards(store: Store, keys: list[str]) -> dict[str, str]:
    """{key: the name its awards carry} for the keys that are contractors
    here, upper-cased; in one query however many."""
    wanted = [k for k in dict.fromkeys((k or "").strip().upper() for k in keys) if k]
    return {k: t["entity_name"] for k, t in store.contract_totals_by_entity(wanted).items()
            if t["entity_name"]}


@app.post("/v1/portfolio/key", tags=["portfolio"])
def mint_portfolio_key(req: PortfolioRequest,
                       store: Store = Depends(tenant_store)) -> dict:
    """Turn a list of companies into one line of text to keep in a file."""
    # Carry the display name into the key so a portfolio still reads as
    # company names on a deployment that has never screened them.
    names = _names_on_awards(store, req.companies)

    built = portfolio_keys.from_entity_keys(req.name, req.companies, names)
    try:
        key = portfolio_keys.encode(built)
    except portfolio_keys.PortfolioKeyError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"key": key, "portfolio": built.to_dict(), "companies": len(built.companies)}


@app.post("/v1/portfolio/edit", tags=["portfolio"])
def edit_portfolio(req: PortfolioEdit, store: Store = Depends(tenant_store)) -> dict:
    """Add or drop companies and get the new key back.

    The key is the portfolio, so every edit mints a new one and the old one
    still opens the old list. That is a property worth keeping rather than an
    inconvenience: a key you saved last month shows the portfolio you had last
    month.
    """
    if req.key.strip():
        try:
            current = portfolio_keys.decode(req.key)
        except portfolio_keys.PortfolioKeyError as exc:
            raise HTTPException(400, str(exc)) from exc
    else:
        current = portfolio_keys.Portfolio(name=req.name or "Portfolio")
    if current.scope:
        raise HTTPException(
            400, "This portfolio is every contractor at "
                 f"{current.scope.get('label') or 'an office'}: it follows the office's "
                 "awards, so companies are not added to it or taken off by hand. Build a "
                 "portfolio of your own for a list you choose.")

    dropping = {k.strip().upper() for k in req.remove if k.strip()}
    keys = [c.key for c in current.companies if c.key.upper() not in dropping]
    names = {c.key: c.name for c in current.companies}

    given_names = {(k or "").strip().upper(): v for k, v in req.names.items()}
    added = []
    for raw in req.add:
        key = (raw or "").strip().upper()
        if not key or key in {k.upper() for k in keys}:
            continue
        keys.append(key)
        if given_names.get(key):
            names[key] = given_names[key].strip()[:200]
        else:
            added.append(key)
    names.update(_names_on_awards(store, added))

    if not keys:
        return {"key": "", "companies": 0,
                "detail": "That leaves no companies, so there is no key."}

    built = portfolio_keys.from_entity_keys(
        req.name or current.name or "Portfolio", keys,
        {k.upper(): v for k, v in names.items()})
    return {"key": portfolio_keys.encode(built), "companies": len(built.companies),
            "name": built.name}


@app.post("/v1/portfolio", tags=["portfolio"])
def load_portfolio(req: PortfolioKey, store: Store = Depends(tenant_store)) -> dict:
    """Resolve a key into a dashboard of what is known about those companies.

    A company the key names but this database has never screened is reported
    as such rather than left out. That is the useful half of the answer: it is
    the list of what to screen next, and dropping it silently would make a
    portfolio look complete when it is not.
    """
    try:
        loaded = portfolio_keys.decode(req.key)
    except portfolio_keys.PortfolioKeyError as exc:
        raise HTTPException(400, str(exc)) from exc
    if loaded.scope:
        return _scope_portfolio(loaded, store, req.offset)

    # What every contractor needs, read for all of them at once: one company
    # at a time was ten statements each — 400 for a portfolio of 40.
    contractors = [c.key for c in loaded.companies if not c.key.upper().startswith("CRD:")]
    page_of = store.resolve_entity_keys(contractors)
    pages = list(dict.fromkeys(page_of.values()))
    totals_of = store.contract_totals_by_entity(pages)
    latest_of = store.latest_findings(pages)
    state_of = store.screen_states(pages)
    cik_of = store.confirmed_cik_by_key([*page_of, *pages])
    watches = store.vehicle_watches_by_key() if contractors else {}
    # A watch kept under a name typed before the company was screened, not an
    # award key: only then is the slower lookup by name needed (watch_key).
    by_name = set(watches) - set(store.contract_totals_by_entity(list(watches)))

    rows: list[dict] = []
    for company in loaded.companies:
        if company.key.upper().startswith("CRD:"):
            # An investment firm: what matters is its Form ADV, not awards.
            crd = company.key.split(":", 1)[1]
            snap = store.adv_snapshot(crd) or {}
            funds = snap.get("funds") or []
            rows.append({
                "entity_key": company.key, "kind": "adviser", "crd": crd,
                "entity_name": snap.get("name") or company.name or company.key,
                "severity": None, "score": None, "last_screened": snap.get("checked_at"),
                "obligated": 0.0, "contract_count": 0,
                "screened_here": bool(snap),
                "adv_filing_date": snap.get("filing_date"),
                "fund_count": len(funds),
                "fund_assets": sum(f.get("gross_asset_value") or 0 for f in funds),
                # Owners the form marks as companies based outside the U.S.
                # None until the ownership schedules have been read.
                "foreign_owners": (sum(1 for o in snap.get("owners") or []
                                       if o.get("kind") == "FE")
                                   if snap.get("owners_read") else None),
            })
            continue
        # A name typed into the portfolio is looked up under the key its
        # awards were filed as; `page_key` is where its page lives.
        typed = company.key.strip().upper()
        page_key = page_of.get(typed, typed)
        totals = totals_of.get(page_key) or {"contract_count": 0, "obligated": 0.0}
        latest = latest_of.get(page_key)
        rating = _rating_state(state_of.get(page_key))
        # Screened here: a finding stands, or a screen of it is on record.
        # Awards on file used to count, from when only a screen put them
        # there; a whole office's awards are read before anyone is screened.
        screened = bool(latest) or rating["rating"] != NOT_SCREENED_HERE
        state = state_of.get(page_key) or {}
        # Funds named after it, as last looked up on its page. The page is at
        # `page_key`, so that is where a look was recorded — unless it was
        # looked up by name before it was ever screened.
        fund_key = (page_key if page_key in watches else
                    vehicles_engine.watch_key(store, page_key) if by_name else "")
        rows.append({
            **_raise_on_record(store, cik_of.get(typed) or cik_of.get(page_key)),
            "funds": (vehicles_engine.summary(store, fund_key)
                      if fund_key in watches else None),
            "entity_key": company.key,
            "page_key": page_key,
            # The database's name wins when it has one: it is the name the
            # awards were made under, and the key may carry an older one.
            "entity_name": (latest or {}).get("entity", {}).get("name")
                           or company.name or company.key,
            "severity": (latest or {}).get("severity"),
            "score": (latest or {}).get("total_score"),
            "last_screened": state.get("screened_at") or (latest or {}).get("generated_at"),
            "obligated": totals["obligated"],
            "contract_count": totals["contract_count"],
            "screened_here": screened,
            **rating,
            "kind": "contractor",
        })

    by_severity: dict[str, int] = {}
    # Every contractor counted by what its row is called, so the chart adds
    # up to the list under it; investment firms are not rated.
    ratings: dict[str, int] = {}
    for r in rows:
        if r["severity"]:
            by_severity[r["severity"]] = by_severity.get(r["severity"], 0) + 1
        if r["kind"] != "contractor":
            continue
        word = r["severity"] or r["rating"]
        ratings[word] = ratings.get(word, 0) + 1

    return {
        "name": loaded.name,
        "created_at": loaded.created_at,
        "companies": rows,
        "totals": {
            "companies": len(rows),
            "screened_here": sum(1 for r in rows if r["screened_here"]),
            "obligated": sum(r["obligated"] for r in rows),
            "contracts": sum(r["contract_count"] for r in rows),
        },
        "severity": by_severity,
        "ratings": ratings,
    }


# ------------------------------------------------------- whole offices
# Every contractor an office or agency's awards name (scopes.py), watched with
# one search: a watchlist that reads its awards and screens its contractors a
# few at a time, a portfolio that is the office, and an alert list on it.

SCOPE_PAGE = 100            # contractors a page, on a portfolio of a whole office
SCOPE_PER_RUN = 100         # at most, per run of its watch; its time decides


def _scope_or_400(text: str):
    try:
        return scopes_mod.parse(text)
    except scopes_mod.ScopeError as exc:
        raise HTTPException(400, str(exc)) from exc


def _agency_scope(store: Store, text: str):
    """The agency, or sub-agency within its department, that the awards on
    file name `text` exactly — or a nickname for (aliases.expand_agency) —
    as a scope; None if none does. A sub-agency's name wins over a
    department's, as the agency page has it."""
    spellings = aliases.expand_agency(text)
    rows = store.agencies_named(spellings)
    wanted = set(spellings)
    for row in rows:                          # most contractors first
        if (row.get("sub_agency") or "").lower() in wanted:
            sub = row["sub_agency"] if row["sub_agency"] != row["agency"] else ""
            return scopes_mod.Scope("agency", (row["agency"], sub))
    for row in rows:
        if (row.get("agency") or "").lower() in wanted:
            return scopes_mod.Scope("agency", (row["agency"], ""))
    return None


def _scope_watch(store: Store, scope) -> dict | None:
    """This workspace's watch on a scope, if it has one."""
    for row in store.list_watchlists():
        if _json(row.get("params")).get("scope") == scope.id:
            return row
    return None


def _scope_progress(store: Store, scope) -> dict:
    """What has been done for a scope here: its contractors, how many are
    screened, and its watch's state."""
    summary = store.scope_summary(scope)
    watch = _scope_watch(store, scope)
    index = store.scope_index_rows(scope.id)
    window = _screening_now()
    return {**summary,
            # Never screened, or screened before the rules last changed or a
            # month ago: what "Screen all" would screen.
            "due": store.scope_due(scope, scopes_mod.rescreen_before()),
            "screening": {"times": window["times"], "next": window.get("next")},
            "months_read": sorted({r["month"] for r in index if r["done"]}),
            "watch": {"watchlist_id": watch["watchlist_id"], "active": bool(watch["active"]),
                      "last_run_at": watch.get("last_run_at"),
                      "last_run_id": watch.get("last_run_id"),
                      "catching_up": bool(watch.get("backlog"))} if watch else None}


# Why a contractor with no finding standing has none, where it was not screened.
NOT_SCREENED = ("Not screened yet: its awards are on file, but its filings and the lists "
                "have not been checked.")
SOLE_PROPRIETOR = ("Not screened: its registration says it is a sole proprietor, a person, "
                   "and this tool does not screen people.")


def _rating_state(state: dict | None) -> dict:
    """What a contractor with no finding standing is called (web/app.js
    ratingTag; the user's words, 15 November 2026): MINIMAL RISK when it was
    screened and its last screen read every source — one before November 2026
    did not say, and is taken to have; NO FINDINGS where the information
    could not be gathered. `unread` names the sources a screen could not read;
    `not_screened` says why there was no screen (Store.screen_states)."""
    state = state or {}
    why = (SOLE_PROPRIETOR if state.get("sole_proprietor")
           else NOT_SCREENED if not state.get("screened") else "")
    # `rating`: the one word for it (store.rating_word), which every page and
    # every count uses, so a chart agrees with the list under it.
    return {"unread": [] if why else list(state.get("unread") or []), "not_screened": why,
            "rating": rating_word(None, state)}


def _with_ratings(store: Store, rows: list[dict], key: str = "entity_key") -> list[dict]:
    """`_rating_state` on each row with no severity, for all of them in one
    statement."""
    bare = [r for r in rows if not r.get("severity") and r.get(key)]
    states = store.screen_states([r[key] for r in bare]) if bare else {}
    for r in bare:
        r.update(_rating_state(states.get(r[key])))
    return rows


def _scope_portfolio(loaded, store: Store, offset: int) -> dict:
    """A portfolio that is a whole office: its contractors a page at a time,
    the most serious latest finding first, with the totals for all of them."""
    scope = _scope_or_400(loaded.scope["id"])
    progress = _scope_progress(store, scope)
    rows = store.scope_rows(scope, SCOPE_PAGE + 1, offset)
    states = store.screen_states([r["entity_key"] for r in rows[:SCOPE_PAGE]])
    ratings = store.rating_counts(scope)
    companies = [{
        "entity_key": r["entity_key"], "page_key": r["entity_key"],
        "entity_name": r["entity_name"] or r["entity_key"],
        "severity": r["severity"], "score": r["score"],
        "last_screened": r["screened_at"] or r["finding_at"],
        "obligated": float(r["obligated"] or 0),
        "contract_count": int(r["contract_count"] or 0),
        "kind": "contractor", **_rating_state(states.get(r["entity_key"])),
        # As everywhere: a finding stands, or a screen of it is on record.
        "screened_here": bool(r["severity"]) or rating_word(
            None, states.get(r["entity_key"])) != NOT_SCREENED_HERE,
        "cik": None, "latest_raise": None, "funds": None,
    } for r in rows[:SCOPE_PAGE]]
    return {
        "name": loaded.name, "created_at": loaded.created_at, "companies": companies,
        "totals": {"companies": progress["contractors"],
                   # What the chart and the rows call screened, so the three agree.
                   "screened_here": progress["contractors"] - ratings.get(NOT_SCREENED_HERE, 0),
                   "obligated": progress["obligated"], "contracts": progress["awards"]},
        "severity": progress["severity"],
        "ratings": ratings,
        "scope": {**scope.to_dict(),
                  **{k: progress[k] for k in ("months_read", "watch", "screening", "due")},
                  "offset": offset, "page": SCOPE_PAGE, "more": len(rows) > SCOPE_PAGE},
    }


@app.get("/v1/scopes/lookup", tags=["portfolio"],
          dependencies=[Depends(visitor_limit("lookups"))])
def lookup_scope(q: str = Query(..., min_length=2, max_length=300),
                 store: Store = Depends(tenant_store)) -> dict:
    """An office or agency, by name or code, and how far this workspace has got
    with it — what the page shows before anyone starts watching it."""
    try:
        scope = scopes_mod.parse(q)
    except scopes_mod.ScopeError as exc:
        # An agency by the name its awards give it, or a nickname for one
        # ("Army", "Department of the Navy"): until November 2026 only the
        # Air Force's two offices had names here, and "Department of the
        # Army" — on the site's own agency list — was "not a scope".
        scope = _agency_scope(store, q)
        if scope is None:
            raise HTTPException(400, str(exc)) from exc
    key = portfolio_keys.encode(portfolio_keys.from_scope(scope))
    return {"scope": scope.to_dict(), "progress": _scope_progress(store, scope),
            "portfolio_key": key}


@app.post("/v1/scopes/watch", status_code=201, tags=["portfolio"],
          dependencies=[Depends(visitor_limit("screens"))])
def watch_scope(body: ScopeWatch, request: Request,
                tenant: str = Depends(require_tenant),
                admin: bool = Depends(is_admin),
                trusted: bool = Depends(vouched)) -> dict:
    """Watch every contractor in an office or agency, in one step.

    A watchlist reads its awards and screens its contractors, dozens each run,
    every day — several times a day until it has caught up — and its first run
    starts now. Its portfolio is the office: whoever its awards name. Given
    addresses, an alert list on that portfolio emails them when any of those
    contractors changes, under the usual rules: an address that has not agreed
    to alerts is asked first. Signed in, the portfolio is kept on the account
    and opened.
    """
    store = store_for(tenant)
    scope = _scope_or_400(body.scope)
    watch = _scope_watch(store, scope)
    if watch is None:
        screen = ScreenRequest(scope=scope.id, agency=scope.title(),
                               months_back=body.months_back, max_entities=SCOPE_PER_RUN,
                               skip_web=True, fetch_filing_bodies=False)
        watchlist_id = store.create_watchlist(f"{scope.title()}: every contractor",
                                              screen.model_dump())
    else:
        watchlist_id = watch["watchlist_id"]
        if not watch["active"]:
            store.set_watchlist_active(watchlist_id, True)
    store.set_watchlist_backlog(watchlist_id, True)
    # A new watch's first run starts now. Asked for again, it runs now at a
    # screening time or for an admin; otherwise its backlog brings it round.
    later = _run_later(request, first=watch is None)
    started = (run_watchlist(watchlist_id, request, tenant) if later is None
               else {"status": "waiting", "next": later["next"]})

    key = portfolio_keys.encode(portfolio_keys.from_scope(scope))
    user = session_user(request)
    account_view = None
    if user is not None:
        account_view = add_portfolio(AccountPortfolio(portfolio_key=key), request)["account"]

    alerts = None
    if body.emails:
        existing = next((s for s in store.alert_subscriptions()
                         if s.get("portfolio_key") == key), None)
        alerts = save_subscription(
            AlertSubscriptionRequest(
                subscription_id=existing["subscription_id"] if existing else "",
                name=f"{scope.title()}: every contractor", emails=body.emails,
                portfolio_key=key),
            request, store, admin, trusted)
    return {"scope": scope.to_dict(), "watchlist_id": watchlist_id, "run": started,
            "portfolio_key": key, "account": account_view, "alerts": alerts}


def _latest_raise(store: Store, entity_keys: list[str]) -> dict:
    """The newest Form D on record for a contractor, for the portfolio table.

    Read from what is stored; loading a dashboard never reaches out to EDGAR.
    """
    ciks = store.confirmed_ciks(entity_keys)
    return _raise_on_record(store, next(iter(ciks)) if ciks else None)


def _raise_on_record(store: Store, cik: str | None) -> dict:
    """`_latest_raise` for a contractor whose confirmed CIK is already known."""
    if not cik:
        return {"cik": None, "latest_raise": None}
    snap = store.formd_snapshot(cik) or {}
    filings = [f for f in snap.get("filings") or [] if f.get("read_ok", True)]
    newest = filings[0] if filings else None
    return {"cik": cik, "latest_raise": {
        "filed": newest.get("filed"), "form": newest.get("form"),
        "amount_sold": newest.get("amount_sold"), "investors": newest.get("investors"),
    } if newest else None, "formd_checked": snap.get("checked_at")}


# -------------------------------------------------- investment firms (ADV)

def _adv() -> AdvConnector:
    from ..httpclient import HttpClient
    return AdvConnector(HttpClient(cfg))


def _formd() -> FormDConnector:
    from ..httpclient import HttpClient
    return FormDConnector(HttpClient(cfg))


def _base_url(request: Request) -> str:
    """Where links in an alert should point: the configured public address,
    or failing that the address this request arrived on."""
    return (cfg.public_url or str(request.base_url)).rstrip("/")


@app.get("/v1/advisers/search", tags=["advisers"])
def search_advisers(q: str = Query("", max_length=120),
                    tenant: str = Depends(require_tenant)) -> dict:
    """Investment firms by name, from the SEC's adviser database (IAPD)."""
    try:
        return {"query": q, "firms": _adv().search(q)}
    except Exception as exc:        # noqa: BLE001 - say so rather than 500
        log.warning("adviser search failed: %s", exc)
        return {"query": q, "firms": [], "detail": "The SEC's adviser database did not "
                                                   "answer. Try again in a moment."}


@app.get("/v1/advisers/{crd}", tags=["advisers"])
def get_adviser(crd: str, refresh: bool = Query(False),
                store: Store = Depends(tenant_store)) -> dict:
    """One firm's Form ADV as last read, reading it first if never read before.

    Reading goes through the same path the alerts use, so a change discovered
    by opening the page is recorded and still reaches the people watching.
    """
    crd = crd.strip()
    if not crd.isdigit():
        raise HTTPException(400, "A CRD number is digits only.")
    result = {}
    if refresh or not store.adv_snapshot(crd):
        result = alerts_engine.refresh_advisers(store, _adv(), [crd]).get(crd, {})
        if not result.get("ok"):
            raise HTTPException(502, result.get("detail") or
                                "The SEC's adviser database did not answer.")
    snapshot = store.adv_snapshot(crd)
    # Which of its funds carry the name of a contractor whose funds someone
    # here has looked up: the same link the contractor's page shows.
    named_after = fund_managers.funds_named_after(
        (snapshot or {}).get("funds") or [], store.vehicle_watches(watching_only=False))
    return {"crd": crd, "snapshot": snapshot, "named_after": named_after,
            "changes": store.adv_changes([crd], limit=50),
            "links": {"summary": ADV_SUMMARY_URL.format(crd=crd),
                      "form": ADV_PDF_URL.format(crd=crd)},
            "refreshed": bool(result)}


# ---------------------------------------------- a contractor's own Form D

@app.get("/v1/edgar/companies", tags=["fundraising"])
def search_edgar_companies(q: str = Query("", max_length=120),
                           tenant: str = Depends(require_tenant)) -> dict:
    """Companies, people and investment vehicles on EDGAR by name — for a person
    to pick which one a contractor is. Each carries a label, not a verdict."""
    try:
        return {"query": q, "results": _formd().search(q)}
    except Exception as exc:        # noqa: BLE001 - say so rather than 500
        log.warning("EDGAR company search failed: %s", exc)
        return {"query": q, "results": [], "detail": "EDGAR did not answer. Try again "
                                                     "in a moment."}


def _picked_under_name(store: Store, key: str) -> dict | None:
    """An SEC record someone picked for this company before it was screened.

    Then the company was known only by the name typed into a portfolio; now
    its awards are filed under a UEI. The earlier choice is offered, not
    applied: two contractors can share a name, and whether this is the same
    company is for a person to say.
    """
    rows = store.contracts_where("entity_key", key, limit=1)
    name = (rows[0].get("entity_name") or "").strip().upper() if rows else ""
    if not name or name == key:
        return None
    link = store.get_entity_link(name)
    if link and link.get("status") == "confirmed" and (link.get("cik") or "").strip():
        return {"cik": link["cik"], "matched_title": link.get("matched_title") or "",
                "picked_under": name}
    return None


@app.get("/v1/entities/{entity_key}/formd", tags=["fundraising"],
          dependencies=[Depends(visitor_limit("lookups"))])
def entity_formd(entity_key: str, request: Request, refresh: bool = Query(False),
                 authorization: str = Header(default=""), x_api_key: str = Header(default=""),
                 store: Store = Depends(tenant_store)) -> dict:
    """A contractor's Form D fundraising notices, once its SEC record is picked.

    Nothing is attributed on a name match: until a person has confirmed which
    SEC filer the contractor is, this says so and returns no filings. The
    people the filings name are for signed-in accounts (people.without_names).
    """
    key = entity_key.upper()
    link = store.get_entity_link(key)
    ciks = store.confirmed_ciks([key])
    if not ciks:
        return {"entity_key": key, "linked": False, "link": link,
                "suggested": _picked_under_name(store, key)}
    cik = next(iter(ciks))

    result = {}
    if refresh or not store.formd_snapshot(cik):
        result = alerts_engine.refresh_issuers(store, _formd(), [cik]).get(cik, {})
        if not result.get("ok") and not store.formd_snapshot(cik):
            raise HTTPException(502, result.get("detail") or "EDGAR did not answer.")
    snapshot = store.formd_snapshot(cik) or {}
    for f in snapshot.get("filings") or []:
        f["url"] = FORMD_READABLE_URL.format(cik=int(cik),
                                             acc=f["accession"].replace("-", ""))
    changes = store.formd_changes([cik], limit=50)
    if not _may_see_people(request, authorization, x_api_key):
        snapshot, changes = people_mod.without_names(snapshot, changes)
    return {"entity_key": key, "linked": True, "cik": cik, "link": link,
            "snapshot": snapshot, "changes": changes,
            "links": {"company": EDGAR_COMPANY_URL.format(cik=cik)},
            "refreshed": bool(result), "refresh_detail": result.get("detail")}


# ------------------------------------------------- the company's people

PEOPLE_SIGN_IN = ("The people named in a company's filings, and what they are tied to, are "
                  "shown to signed-in accounts. Sign in, or create an account, to see them.")


def _may_see_people(request: Request, authorization: str, x_api_key: str) -> bool:
    """Signed in, or holding a key the site knows (its owner's): the site's
    owner asked that only accounts see person-level detail (November 2026)."""
    if session_user(request) is not None:
        return True
    presented = _key_presented(authorization, x_api_key)
    return bool(presented and auth.resolve_tenant(keymap, presented))


@app.get("/v1/entities/{entity_key}/people", tags=["people"])
def entity_people(entity_key: str, request: Request, authorization: str = Header(default=""),
                  x_api_key: str = Header(default=""),
                  store: Store = Depends(tenant_store)) -> dict:
    """The people the contractor's Form D names — directors, executive officers,
    promoters — each with their address's tier and what the last screen found:
    on the U.S. lists, FARA's register, ICIJ's Offshore Leaks and OpenSanctions,
    a record with the same name and a second detail that agrees, or the same
    name only. For signed-in accounts only (people.py says why)."""
    if not _may_see_people(request, authorization, x_api_key):
        raise HTTPException(401, PEOPLE_SIGN_IN)
    key = entity_key.upper()
    ciks = store.confirmed_ciks([key])
    if not ciks:
        return {"entity_key": key, "linked": False, "people": []}
    cik = next(iter(ciks))
    snapshot = store.formd_snapshot(cik)
    matches = store.person_matches(key)
    found = []
    for p in people_mod.key_people(snapshot or {}):
        m = matches.get(p["person_id"]) or {}
        found.append({**p, "city": people_mod.city_of(p),
                      "url": (FORMD_READABLE_URL.format(cik=int(cik),
                                                        acc=p["accession"].replace("-", ""))
                              if p["accession"] else ""),
                      "listed": m.get("listed") or [],
                      # FARA, ICIJ's Offshore Leaks, OpenSanctions (people_sources.py)
                      "fara": m.get("fara") or [],
                      "offshore": m.get("offshore") or [],
                      "opensanctions": m.get("opensanctions") or [],
                      "same_name_only": m.get("same_name_only") or [],
                      "lists_checked_at": m.get("screened_at")})
    return {"entity_key": key, "linked": True, "cik": cik,
            "form_d_on_record": bool(snapshot and snapshot.get("filings")),
            "people": found,
            "tiers": {"statutory": people_mod.TIER_SAID["statutory"],
                      "lower": people_mod.TIER_SAID["lower"]}}


# ------------------------------------------------- the company's finances

@app.get("/v1/entities/{entity_key}/financials", tags=["financials"])
def entity_financials(entity_key: str, store: Store = Depends(tenant_store)) -> dict:
    """The last screen's reading of the contractor's finances (financials.py):
    figures and ratios from its published statements, or its Form D record,
    and what they suggest about a need for money. Public figures; an outlook,
    not a finding; on the site only."""
    key = entity_key.upper()
    found = store.financials(key)
    return {"entity_key": key, "read": bool(found), **(found or {})}


# ------------------------------ investment funds named after a contractor

def _vehicles() -> VehicleConnector:
    """A connector that asks EDGAR a little faster than a screen does.

    Looking one company up is sixty-odd small requests with a person waiting.
    The SEC's stated limit is ten a second for everything from one address; a
    screen running at the same time uses up to FOCI_QPS (three by default),
    so six here stays under it.
    """
    import dataclasses

    from ..httpclient import HttpClient

    quicker = dataclasses.replace(cfg, rate_limit_qps=max(cfg.rate_limit_qps, 6.0))
    return VehicleConnector(HttpClient(quicker))


@app.get("/v1/entities/{entity_key}/vehicles", tags=["fundraising"],
          dependencies=[Depends(visitor_limit("lookups"))])
def entity_vehicles(entity_key: str, store: Store = Depends(tenant_store)) -> dict:
    """Investment funds named after a contractor, as last looked up.

    Reads the database only. `suggested_phrase` is the contractor's name
    without its legal ending — the words a first look would match on.
    """
    key = vehicles_engine.watch_key(store, entity_key)
    name = vehicles_engine.contractor_name(store, key)
    return {"entity_key": entity_key.upper(), "suggested_phrase": default_phrase(name),
            **vehicles_engine.view(store, key)}


@app.post("/v1/entities/{entity_key}/vehicles", tags=["fundraising"],
          dependencies=[Depends(visitor_limit("lookups"))])
def change_entity_vehicles(entity_key: str, body: VehicleRequest,
                           store: Store = Depends(tenant_store)) -> dict:
    """Look a name up on EDGAR, switch alerts on or off, or mark a fund unrelated.

    The words to match are a person's choice, never worked out silently: a
    fund is tied to a contractor by its name alone, and which words make that
    tie is a judgement.

    `look` finds the names and `more` reads what the next few funds filed.
    They are separate requests, each short, so that whoever is asking can
    show what has arrived and ask again while `pending_names` or `unread`
    say there is more.
    """
    key = vehicles_engine.watch_key(store, entity_key)
    watch = store.vehicle_watch(key)

    try:
        if body.look:
            phrase = body.phrase.strip() or (watch or {}).get("phrase", "")
            problem = phrase_problem(phrase)
            if problem:
                raise HTTPException(422, problem)
            vehicles_engine.find(store, _vehicles(), key, phrase)
            watch = store.vehicle_watch(key)
        if watch is None:
            raise HTTPException(409, "Look this company up first, so there are words to "
                                     "match on.")
        if body.more:
            vehicles_engine.read_more(store, _vehicles(), key)
    except HTTPException:
        raise
    except Exception as exc:            # noqa: BLE001 - say so rather than 500
        log.warning("fund lookup for %s failed: %s", key, exc)
        raise HTTPException(502, "EDGAR did not answer. Try again in a moment.") from exc

    unrelated = set(watch["unrelated"])
    if body.unrelated:
        unrelated.add(str(int(body.unrelated)))
    if body.related:
        unrelated.discard(str(int(body.related)))
    store.save_vehicle_watch(key, watching=body.watching, unrelated=sorted(unrelated))
    return entity_vehicles(key, store)


@app.post("/v1/entities/{entity_key}/vehicles/managers", tags=["fundraising"],
          dependencies=[Depends(visitor_limit("lookups"))])
def find_fund_managers(entity_key: str, body: ManagerRequest,
                       store: Store = Depends(tenant_store)) -> dict:
    """Find the investment firms that manage a contractor's funds.

    A firm is the manager when its own Form ADV lists the fund by name, and
    for no other reason. `find` returns `candidates` — firms worth reading,
    found by name or through a fund's officers, and nothing more than that.
    `check` reads one firm's Form ADV and answers with the page again, in
    which any fund that firm lists now carries what the firm reports about
    it; `checked.lists` says how many it did.
    """
    key = vehicles_engine.watch_key(store, entity_key)
    watch = store.vehicle_watch(key)
    if watch is None:
        raise HTTPException(409, "Look this company's funds up first.")

    checked = None
    if body.check:
        crd = str(int(body.check))
        stored = store.adv_snapshot(crd)
        if fund_managers.worth_reading(stored):
            # The same path the alerts use, so a change found by looking is
            # recorded and still reaches whoever watches that firm.
            alerts_engine.refresh_advisers(store, _adv(), [crd])
            stored = store.adv_snapshot(crd)
        checked = {"crd": crd, "name": (stored or {}).get("name", ""),
                   "funds_read": bool((stored or {}).get("funds_read"))}

    page = entity_vehicles(key, store)
    if checked:
        firm = next((m for m in page["managers"] if m["crd"] == checked["crd"]), None)
        checked["lists"] = (firm["funds"] + firm["series"] + firm["only"]) if firm else 0
        page["checked"] = checked
    if body.find:
        try:
            page["candidates"] = fund_managers.find_candidates(
                _adv(), page["vehicles"], watch["phrase"])
        except Exception as exc:        # noqa: BLE001 - say so rather than 500
            log.warning("manager lookup for %s failed: %s", key, exc)
            raise HTTPException(502, "The SEC's adviser database did not answer. "
                                     "Try again in a moment.") from exc
    return page


# ------------------------------------------------------------ email alerts

def _shown_list(store: Store, sub: dict, admin: bool) -> dict:
    """A list as the page shows it: each address and whether it has agreed.

    On a public site a visitor sees addresses masked — a list holds people at
    other organisations, and the page is open to anyone. Holding the admin
    key, or being signed in to the workspace, shows them in full.
    """
    recipients = consent.statuses(store, sub)
    # Who took themselves off, so the list's owner can see why an address
    # they added is gone — and not type it back in.
    opted_out = [{"email": email, "at": at} for email, at
                 in sorted(store.opted_out(sub["subscription_id"]).items())]
    # Addresses still on the list that the mail service says are dead or
    # complained. They stay listed so the owner can see and correct them.
    bounced = [{"email": r["email"], "kind": r["kind"], "at": r["last_at"],
                "reason": r.get("reason") or "", "description": bounces.describe(r)}
               for r in sorted(store.suppressed(sub["emails"]).values(),
                               key=lambda r: r["email"])]
    if not admin:
        recipients = [{**r, "email": consent.mask(r["email"])} for r in recipients]
        opted_out = [{**o, "email": consent.mask(o["email"])} for o in opted_out]
        bounced = [{**b, "email": consent.mask(b["email"]),
                    "reason": consent.mask_text(b["reason"]),
                    "description": consent.mask_text(b["description"])} for b in bounced]
    return {**sub, "emails": [r["email"] for r in recipients],
            "recipients": recipients, "opted_out": opted_out, "bounced": bounced,
            "can_edit_addresses": admin}


def _shown_delivery(d: dict, admin: bool) -> dict:
    if admin:
        return d
    return {**d, "recipients": [consent.mask(a) for a in d["recipients"]],
            **{k: consent.mask_text(d.get(k) or "") for k in ("subject", "detail",
                                                              "body_text")}}


@app.get("/v1/alerts", tags=["alerts"])
def get_alerts(store: Store = Depends(tenant_store),
               admin: bool = Depends(is_admin)) -> dict:
    """Subscriptions, what sending will do, and what was sent recently."""
    sending = Mailer(cfg).status()
    if not admin:
        sending = {**sending, "explanation": consent.mask_text(sending["explanation"])}
    return {"sending": sending, "public": cfg.public, "can_edit_addresses": admin,
            "subscriptions": [_shown_list(store, s, admin)
                              for s in store.alert_subscriptions()],
            "deliveries": [_shown_delivery(d, admin)
                           for d in store.alert_deliveries(limit=30)],
            "bounce_reports": _bounce_reports()}


def _bounce_reports() -> str:
    """Which mail service can tell this site about bounces: brevo, resend or ""."""
    return ("resend" if cfg.resend_webhook_secret else
            "brevo" if cfg.mail_webhook_secret else "")


@app.delete("/v1/alerts/bounces/{email}", status_code=204, tags=["alerts"])
def clear_bounce(email: str, store: Store = Depends(admin_store)) -> Response:
    """Mail an address again: it was mistyped and has been fixed, or the
    mailbox works again.

    Only an address on one of this tenant's lists. A spam complaint cannot be
    cleared here: it is the reader saying no, and overruling them is not the
    list owner's call. On a public site it needs the admin key, like taking
    an address off a list: visitors see addresses masked.
    """
    email = email.strip().lower()
    if not any(email in (e.lower() for e in s["emails"])
               for s in store.alert_subscriptions()):
        raise HTTPException(404, "That address is not on any of your alert lists.")
    outcome = store.clear_suppression(email)
    if outcome == "not_found":
        raise HTTPException(404, "That address has no bounce on record.")
    if outcome == "complaint":
        raise HTTPException(
            409, "This person marked an alert as spam, so it will not be sent to them "
                 "again from here. If they ask to be mailed again, an operator can "
                 "clear it with `foci-screen mail-suppressions --clear`.")
    return Response(status_code=204)


# ------------------------------------------------------------ bounce reports
# Called by the mail service, not by a person, so no API key; each provider's
# own proof of origin is checked instead (notify/bounces.py).

async def _mail_report(request: Request, parse, verify) -> Response:
    body = await request.body()
    try:
        verify(body)
    except bounces.NotAuthentic as exc:
        log.warning("refused a mail report from %s: %s", request.url.path, exc)
        raise HTTPException(401, str(exc)) from exc
    try:
        payload = json.loads(body or b"null")
    except ValueError as exc:
        raise HTTPException(400, "The report is not JSON.") from exc
    store = store_for(auth.DEFAULT_TENANT)      # the table is not tenant-scoped
    events = parse(payload)
    for e in events:
        store.suppress_address(e.email, e.kind, e.reason, e.provider)
        log.info("mail service reported %s for an alert address", e.kind)
    return Response(status_code=204)


@app.post("/hooks/mail/brevo", include_in_schema=False)
async def brevo_report(request: Request, token: str = Query("")) -> Response:
    def verify(_body: bytes) -> None:
        presented = token
        header = request.headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            presented = header[7:].strip()
        bounces.check_shared_secret(cfg.mail_webhook_secret, presented)
    return await _mail_report(request, bounces.parse_brevo, verify)


@app.post("/hooks/mail/resend", include_in_schema=False)
async def resend_report(request: Request) -> Response:
    def verify(body: bytes) -> None:
        bounces.check_svix_signature(cfg.resend_webhook_secret,
                                     dict(request.headers), body)
    return await _mail_report(request, bounces.parse_resend, verify)


@app.post("/v1/alerts/subscriptions", tags=["alerts"])
def save_subscription(body: AlertSubscriptionRequest, request: Request,
                      store: Store = Depends(tenant_store),
                      admin: bool = Depends(is_admin),
                      trusted: bool = Depends(vouched)) -> dict:
    """Create or update who is emailed about a portfolio.

    Whatever is already known about the portfolio's companies is marked as
    sent, so the first email is about something that happens next — not the
    firm's history presented as news.

    An address added here by a visitor to a public site is sent a request to
    confirm and nothing else until it does (`consent`). Such a visitor adds
    to a list; taking an address off is for the address itself, through the
    link in every email, or for someone holding the admin key or signed in.
    The same request to confirm goes to an address added from an account made
    by signing up — except the account's own, once it has confirmed it.
    """
    try:
        loaded = portfolio_keys.decode(body.portfolio_key)
    except portfolio_keys.PortfolioKeyError as exc:
        raise HTTPException(400, str(exc)) from exc

    scope = _scope_or_400(loaded.scope["id"]) if loaded.scope else None
    companies = (store.scope_entity_keys(scope) if scope
                 else [c.key for c in loaded.companies])
    existing = store.alert_subscription(body.subscription_id) \
        if body.subscription_id else None
    before = set(existing["companies"]) if existing else set()
    had = existing["emails"] if existing else []

    # Someone who unsubscribed stays unsubscribed. Typing their address back in
    # is refused by name, so the owner knows rather than wonders; they can
    # rejoin from the link in their last email. A visitor to a public site
    # adds to a list rather than restating it.
    gone = store.opted_out(existing["subscription_id"]) if existing else {}
    wanted = body.emails if admin else list(dict.fromkeys(had + body.emails))
    declined = [e for e in wanted if e in gone]
    emails = [e for e in wanted if e not in gone]
    shown = declined if admin else [consent.mask(e) for e in declined]
    if not emails:
        if declined:
            raise HTTPException(
                422, "Everyone on this list has unsubscribed themselves: "
                     f"{', '.join(shown)}. They can rejoin from the link in their last "
                     "alert email.")
        raise HTTPException(400, "Add at least one email address.")
    if len(emails) > MAX_ALERT_RECIPIENTS:
        raise HTTPException(400, f"A list holds at most {MAX_ALERT_RECIPIENTS} addresses.")
    sub_id = store.save_alert_subscription(
        subscription_id=body.subscription_id if existing else "",
        name=(body.name or loaded.name).strip() or loaded.name,
        emails=emails, companies=companies, portfolio_key=body.portfolio_key,
        active=body.active if admin or not existing else existing["active"])
    sub = store.alert_subscription(sub_id)
    user = session_user(request)
    asked = consent.add(store, Mailer(cfg), sub, [e for e in emails if e not in had],
                        _base_url(request), trusted=trusted,
                        own=user["email"] if user and user.get("email_verified_at") else "")
    if not admin:
        asked = {k: [consent.mask(a) if isinstance(a, str)
                     else {**a, "email": consent.mask(a["email"])} for a in v]
                 for k, v in asked.items()}
    baselined = alerts_engine.baseline(store, sub_id,
                                       [c for c in companies if c not in before],
                                       award_keys=scope is not None)
    return {"subscription": _shown_list(store, sub, admin), "baselined": baselined,
            "declined": shown, "consent": asked}


@app.delete("/v1/alerts/subscriptions/{subscription_id}", status_code=204,
            tags=["alerts"])
def delete_subscription(subscription_id: str,
                        store: Store = Depends(admin_store)) -> Response:
    if not store.delete_alert_subscription(subscription_id):
        raise HTTPException(404, "No such alert list.")
    return Response(status_code=204)


# One check at a time. Two running together — the daily schedule and someone
# pressing "Check now" — would each find the same new items before either had
# recorded sending them, and every recipient would get the email twice.
_alerts_running = threading.Lock()


def _keep_awake_for_alerts(request: Request) -> None:
    """Hold a request open against this service for as long as the check runs.

    The check runs inside the request that asked for it, which is enough only
    while whoever asked is still waiting. The portfolio page asks and moves
    on; the daily schedule gives up after ten minutes; Cloud Run ends any
    request at its timeout. After that a managed host sees no work in
    progress — Cloud Run withdraws the processor, and it or Render's free
    plan may shut the instance down — with a check half done. In the weeks
    investment firms refile, reading dozens of new forms takes longer than
    any of those limits. So, as for a screen (`jobs._hold_open`), the service
    keeps a request open to itself until the check has finished.
    """
    wanted = cfg.keep_awake_wanted
    if wanted:
        threading.Thread(
            target=_hold_open, name="hold-alerts", daemon=True,
            args=(f"{_base_url(request)}/internal/hold/{ALERTS_HOLD}", _hold_token,
                  _alerts_running.locked)).start()


# On a public site, how soon "Check now" may run again, and a test email be
# sent to the same list again. Each check reads every watched firm from the
# SEC, and each test lands in every inbox on a list.
CHECK_AGAIN_MINUTES = 10
TEST_AGAIN_MINUTES = 10


def _minutes_ago(stamp: str) -> float:
    try:
        when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return float("inf")
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - when).total_seconds() / 60


@app.post("/v1/alerts/run", tags=["alerts"])
def run_alerts(request: Request, only_if_due: bool = Query(False),
               store: Store = Depends(tenant_store),
               admin: bool = Depends(is_admin),
               trusted: bool = Depends(vouched)) -> dict:
    """Check every watched firm and company now and email what is new.

    A free instance has no scheduler, so something has to ask. Two things do:
    the scheduled GitHub workflow in this repository, once a day, and the
    portfolio page, which asks with `only_if_due` each time it is opened — a
    check then runs only if a list has gone most of a day without one. Either
    alone keeps alerts flowing; together, a day nobody opens the site is
    still covered.
    """
    busy = {"status": "already running", "emails": [],
            "detail": "A check is already under way. Its results will appear "
                      "under Recent alerts when it finishes."}
    if cfg.alerts_paused:
        return {"status": "paused", "emails": [], "detail": ALERTS_PAUSED_NOTE}
    if only_if_due and not alerts_engine.is_due(store):
        return {"status": "not due", "emails": []}
    if not trusted and not alerts_engine.is_due(store, hours=CHECK_AGAIN_MINUTES / 60):
        return {"status": "recently checked", "emails": [],
                "detail": f"Every list was checked within the last {CHECK_AGAIN_MINUTES} "
                          f"minutes. Try again in a few minutes."}
    if not _alerts_running.acquire(blocking=False):
        return busy
    try:
        # The lock above covers this process. A host that scales out runs
        # several, and each has its own copy of it; the database lock is the
        # one they share.
        if not store.try_lock("alerts"):
            return busy
        try:
            _keep_awake_for_alerts(request)
            result = alerts_engine.run_alerts(store, _adv(), Mailer(cfg),
                                              _base_url(request), formd=_formd(),
                                              vehicles=_vehicles())
        finally:
            store.unlock("alerts")
    finally:
        _alerts_running.release()
    if not admin:
        # What went to whom names addresses; visitors see them masked.
        result["emails"] = [{**e, "detail": consent.mask_text(e.get("detail") or "")}
                            for e in result["emails"]]
    return {"status": "checked", **result}


# ------------------------------------------------------------- the daily runs
# For the site's scheduler — Vercel's Schedules (vercel.json "schedules"),
# and the GitHub workflows (.github/workflows) when run: every workspace's
# alert lists and watchlists, not only the site's own. Each call does the next
# piece of work that is due and says how many are left, so no one request runs
# for long. Calling early only does due work sooner — each list at most every
# few hours, each watchlist once a day — so a public site needs no key for them.
#
# The screens schedule is Vercel's, every half hour: GitHub's hourly one ran
# late and then stopped (November 2026), and in a private repository costs
# Actions minutes. The daily alerts check has both, Vercel's and GitHub's.
# Neither sends anything twice: a workspace checked in the last
# SWEEP_ALERTS_HOURS is skipped, whoever checked it, and an alert never
# repeats an item it has sent — a second check finds nothing new.

SWEEP_ALERTS_HOURS = 12           # a workspace checked more recently is skipped
SWEEP_WATCHLISTS_HOURS = 20
CATCH_UP_MINUTES = 3              # a watch catching up runs again after this


def _hours_ago(hours: float) -> str:
    when = datetime.now(timezone.utc) - timedelta(hours=hours)
    return when.replace(microsecond=0, tzinfo=None).isoformat() + "Z"


SCHEDULER_ONLY = ("This is the site's scheduled job: it answers Vercel's schedules, which "
                  "send CRON_SECRET, and the admin key.")


async def scheduler_tenant(request: Request, authorization: str = Header(default=""),
                           x_api_key: str = Header(default="")) -> str:
    """Who may ask for the scheduled work.

    With CRON_SECRET set: Vercel's schedules, which send it, and the admin
    key (or CRON_SECRET itself, as FOCI_ALERTS_KEY) for the GitHub workflows
    — nobody else, on a public site too. Each call starts a screen or an
    alerts check, which reads from the SEC and the other sources and runs for
    minutes; anyone at all could ask for that over and over.

    Without it, whoever require_tenant lets in, as before: on a public site
    anyone, since all it does is work that is due."""
    if not cfg.cron_secret:
        return await require_tenant(request, authorization, x_api_key)
    if secrets.compare_digest(authorization.encode(), f"Bearer {cfg.cron_secret}".encode()):
        return auth.DEFAULT_TENANT
    presented = _key_presented(authorization, x_api_key)
    tenant = auth.resolve_tenant(keymap, presented) if presented else ""
    if not tenant:
        raise HTTPException(401, SCHEDULER_ONLY, headers={"WWW-Authenticate": "Bearer"})
    return tenant


@app.post("/v1/schedule/alerts", tags=["alerts"])
def scheduled_alerts(request: Request, _tenant: str = Depends(scheduler_tenant)) -> dict:
    """Check the next workspace whose alert lists are due, and email what is
    new. `left` is how many more are due; ask again until it is 0. `emails` is
    how many lists had something new and were emailed."""
    result = _check_next_workspace(request)
    store_for(auth.DEFAULT_TENANT).note_job("alerts", result["status"],
                                            worked=result["status"] == "checked")
    return result


def _check_next_workspace(request: Request) -> dict:
    if cfg.alerts_paused:
        return {"status": "paused", "left": 0, "detail": ALERTS_PAUSED_NOTE}
    due = store_for(auth.DEFAULT_TENANT).alert_workspaces_due(
        _hours_ago(SWEEP_ALERTS_HOURS))
    if not due:
        return {"status": "nothing due", "left": 0}
    store = store_for(due[0])
    busy = {"status": "already running", "left": len(due)}
    if not _alerts_running.acquire(blocking=False):
        return busy
    try:
        if not store.try_lock("alerts"):
            return busy
        try:
            _keep_awake_for_alerts(request)
            result = alerts_engine.run_alerts(store, _adv(), Mailer(cfg),
                                              _base_url(request), formd=_formd(),
                                              vehicles=_vehicles())
        finally:
            store.unlock("alerts")
    finally:
        _alerts_running.release()
    # Counts only: the caller may be anyone, and the workspace is not theirs.
    emailed = sum(1 for e in result["emails"] if e.get("status") in ("sent", "partial"))
    return {"status": "checked", "left": len(due) - 1, "emails": emailed}


# How long the daily job starts new checks for. Vercel stops a function at
# maxDuration (vercel.json: 300 seconds); a check begun near the end is left
# room to finish, and what is not reached is due again tomorrow.
DAILY_BUDGET_SECONDS = 200


@app.get("/v1/schedule/daily", tags=["alerts"])
def daily_check(request: Request, authorization: str = Header(default=""),
                x_api_key: str = Header(default="")) -> dict:
    """The daily check for new updates, for Vercel's own scheduler (a GET, as
    it sends). Every workspace whose alert lists are due, one after another,
    for as long as one request may run; each emails only what is new.

    With CRON_SECRET set, only a request bearing it — Vercel's — is let in.
    Without it, a public site lets anyone ask, as for the routes above: all it
    does is work that is due. A site that needs a key needs one here, or
    CRON_SECRET.
    """
    if cfg.cron_secret:
        if not secrets.compare_digest(authorization.encode(),
                                      f"Bearer {cfg.cron_secret}".encode()):
            raise HTTPException(401, "This is the site's daily job.")
    elif not cfg.public:
        presented = _key_presented(authorization, x_api_key)
        if not (presented and auth.resolve_tenant(keymap, presented)):
            raise HTTPException(401, "Set CRON_SECRET on the site for its daily job, or "
                                     "send an API key.")
    started = time.monotonic()
    checked = emails = 0
    last: dict = {"status": "nothing due", "left": 0}
    while time.monotonic() - started < DAILY_BUDGET_SECONDS:
        last = _check_next_workspace(request)
        if last["status"] != "checked":
            break
        checked += 1
        emails += last["emails"]
        if not last["left"]:
            break
    log.info("daily check: %d workspace(s) checked, %d list(s) emailed, %s left",
             checked, emails, last.get("left", 0))
    store_for(auth.DEFAULT_TENANT).note_job(
        "alerts", "checked" if checked else last["status"], worked=bool(checked))
    return {"status": last["status"] if not checked else "checked",
            "workspaces": checked, "emails": emails, "left": last.get("left", 0)}


def _screening_now(late: bool = False) -> dict:
    """Whether scheduled screens may run now (FOCI_SCREEN_TIMES), and how many
    runs a whole office's watch may have had by now today.

    `late`: for the scheduler's sweep, which still screens for a few hours
    after a time (screen_times.LATE_MINUTES) in case its call came late. A
    screen a person asks for keeps to the hour. `began_at`, when open only
    because the sweep is late, is when that time began, in UTC: screens asked
    for since then wait for the next time."""
    times = screen_times.parse_times(cfg.screen_times)
    if times is None:
        return {"open": True, "runs_allowed": cfg.scope_runs_per_day, "times": "any time",
                "began_at": ""}
    now = screen_times.local_now(cfg.timezone)
    now_utc = datetime.now(timezone.utc)
    i = in_hour = screen_times.slot(now, times)
    if i is None and late:
        i = screen_times.slot(now, times, screen_times.LATE_MINUTES)
    return {"open": i is not None,
            "began_at": (screen_times.began_at(now, now_utc, times[i])
                         if i is not None and in_hour is None else ""),
            "runs_allowed": screen_times.runs_allowed(now, times, cfg.scope_runs_per_day),
            "next": screen_times.next_time(now, times),
            "times": screen_times.describe(times, cfg.timezone)}


@app.post("/v1/schedule/watchlists", tags=["watchlists"])
def scheduled_watchlist(request: Request, _tenant: str = Depends(scheduler_tenant)) -> dict:
    """Re-screen the next active watchlist, in any workspace, not run for most
    of a day. Where screens run inside requests (Vercel) it runs in this one,
    up to FOCI_SCREEN_SECONDS. `left` is how many more are due.

    Only after each of the day's screening times (FOCI_SCREEN_TIMES): in its
    hour, or later the same morning or afternoon if the call comes late
    (screen_times.LATE_MINUTES). Asked at any other time, it says when the
    next is. Every call is recorded (`job_calls`), so the site can say when
    its scheduler stopped calling."""
    site = store_for(auth.DEFAULT_TENANT)
    site.note_job("screens", "asked")
    result = _scheduled_watchlist(request, site)
    idle = result["status"] in ("not a screening time", "nothing due")
    site.note_job("screens", result["status"], worked=not idle)
    if idle:
        _rescore_old_findings(site)
        _withdraw_notices_left_behind(site)
        _refresh_people_data(site)
    return result


def _withdraw_notices_left_behind(site: Store) -> None:
    """Undecided notices whose finding no longer stands, set aside with the
    reason (Store.notices_left_behind): after the check above, which may
    retire findings, and for those left pending before a clean screen
    withdrew its contractor's notices itself. Each call then finds none."""
    from ..pipeline import CLEAN_SCREEN_NOTE
    try:
        withdrawn = sum(site.withdraw_notice(n["tenant_id"], n["notice_id"], CLEAN_SCREEN_NOTE)
                        for n in site.notices_left_behind())
    except Exception as exc:            # noqa: BLE001 - housekeeping; the call still answers
        log.warning("could not withdraw notices whose findings no longer stand: %s", exc)
        return
    if withdrawn:
        log.info("undecided notices whose findings no longer stand, withdrawn: %s", withdrawn)


def _refresh_people_data(site: Store) -> None:
    """OpenSanctions' people, rebuilt from its bulk files about once a day
    (people_sources.py), on a scheduler call with no screen to run: reading
    them takes a minute or two, too long for a screen to wait on."""
    from .. import people_sources
    from ..config import opensanctions_on
    if not opensanctions_on():
        return
    try:
        status = people_sources.OpenSanctionsData(_probe_client()).refresh(site)
    except Exception as exc:            # noqa: BLE001 - housekeeping; the call still answers
        log.warning("could not refresh OpenSanctions' data: %s", exc)
        return
    if status != "not due":
        log.info("OpenSanctions' people: %s", status)


def _rescore_old_findings(site: Store) -> None:
    """Findings made under earlier rules, checked against the rules now, a
    batch at a time (risk/rescore.py): on the scheduler's calls that have no
    screen to run, so a few hundred take an hour or two, and then each call
    finds nothing to do."""
    try:
        counts = rescore.run(site)
    except Exception as exc:            # noqa: BLE001 - housekeeping; the call still answers
        log.warning("could not check findings made under earlier rules: %s", exc)
        return
    if counts["checked"]:
        log.info("findings made under earlier rules, checked against the rules now: %s",
                 counts)


def _scheduled_watchlist(request: Request, site: Store) -> dict:
    window = _screening_now(late=True)
    if not window["open"]:
        return {"status": "not a screening time", "left": 0, "next": window["next"],
                "times": window["times"]}

    def waiting() -> list[dict]:
        # Screens people asked for before this time began. One asked for
        # since — after its hour, while a late sweep is still screening —
        # waits for the next time, as it was told it would.
        began = window["began_at"]
        return [r for r in site.runs_scheduled()
                if not began or (r["started_at"] or "") < began]

    def due_now() -> tuple[str, dict]:
        # A watch on a whole office still catching up is due again a few
        # minutes after its last run, up to its share of FOCI_SCOPE_RUNS_PER_DAY
        # for the screening times begun so far today.
        return _hours_ago(SWEEP_WATCHLISTS_HOURS), {
            "catch_up_before": _hours_ago(CATCH_UP_MINUTES / 60), "today": _today()[:10],
            "runs_per_day": _screening_now()["runs_allowed"]}

    def left() -> int:
        before, catch_up = due_now()
        return len(waiting()) + len(site.watchlists_due(before, **catch_up))

    # Screens people asked for since the last screening time go first.
    for row in waiting():
        if not site.claim_scheduled_run(row["run_id"]):
            continue
        store = store_for(row["tenant_id"])
        status = _start_queued(store, row["tenant_id"], row["run_id"],
                               _json(row["params"]), request)
        return {"status": status, "left": left()}

    before, catch_up = due_now()
    for row in site.watchlists_due(before, **catch_up):
        if not site.claim_watchlist_run(row["watchlist_id"], before, **catch_up):
            continue                    # another sweep took it
        tenant = row["tenant_id"]
        store = store_for(tenant)
        options = {**_json(row["params"]), "watchlist_id": row["watchlist_id"]}
        run_id = store.start_run(options.get("agency", ""), options, status="queued")
        store.mark_watchlist_run(row["watchlist_id"], run_id)
        status = _start_queued(store, tenant, run_id, options, request)
        # Counted after the run: one still catching up may be due again.
        return {"status": status, "left": left()}
    return {"status": "nothing due", "left": 0}


def _start_queued(store: Store, tenant: str, run_id: str, options: dict,
                  request: Request) -> str:
    """Start a queued run from the sweep: in this request where screens run
    inside requests (Vercel), on the queue elsewhere."""
    if queue.backend != "request":
        queue.enqueue(tenant, run_id, options, **_hold_for(run_id, request))
        return "queued"
    if not store.claim_run(run_id):
        return "already running"
    from .. import jobs as jobs_mod
    jobs_mod.run_screen_job(tenant, run_id, options, limit_seconds=cfg.screen_seconds)
    return (store.get_run(run_id) or {}).get("status", "")


@app.post("/v1/alerts/subscriptions/{subscription_id}/test", tags=["alerts"])
def test_subscription(subscription_id: str, request: Request,
                      store: Store = Depends(tenant_store),
                      admin: bool = Depends(is_admin),
                      trusted: bool = Depends(vouched)) -> dict:
    """Send one short test email to a list, to prove delivery works.

    To the addresses that have confirmed, each with its own unsubscribe link.
    """
    sub = store.alert_subscription(subscription_id)
    if not sub:
        raise HTTPException(404, "No such alert list.")
    subject = f"Contract Screener: test alert for \"{sub['name']}\""
    if not trusted:
        last = next((d for d in store.alert_deliveries(subscription_id, limit=10)
                     if d["subject"] == subject), None)
        if last and _minutes_ago(last["created_at"]) < TEST_AGAIN_MINUTES:
            raise HTTPException(429, f"A test was sent to this list in the last "
                                     f"{TEST_AGAIN_MINUTES} minutes. It can take a minute "
                                     f"to arrive; check spam folders too.")
    to = alerts_engine.recipients(store, sub)
    if not to:
        return {"status": "waiting", "recipients": [], "detail": (
            "Nobody on this list has confirmed yet. Each address was sent a link to "
            "confirm; alerts, and tests, go to those that have."
            if consent.waiting(store, sub) else
            "Nobody on this list can be emailed: everyone on it has unsubscribed.")}
    intro = (f"This is a test from Contract Screener. You are on the \"{sub['name']}\" alert "
             f"list, which watches {len(sub['companies'])} compan"
             f"{'y' if len(sub['companies']) == 1 else 'ies'}. When one of them changes, "
             f"an email like this will say what changed and where to look.\n\n")
    text = intro + alerts_engine.footer(sub["name"])
    delivery = Mailer(cfg).send(
        to, subject, text,
        personalize=alerts_engine.personalizer(
            store, sub, _base_url(request),
            lambda url: (intro + alerts_engine.footer(sub["name"], url), None)))
    store.log_alert_delivery(subscription_id=subscription_id,
                             recipients=delivery.recipients, subject=subject,
                             body_text=text, item_count=0, status=delivery.status,
                             detail=delivery.detail)
    shown = _shown_delivery({"recipients": delivery.recipients, "detail": delivery.detail},
                            admin)
    return {"status": delivery.status, "recipients": shown["recipients"],
            "detail": shown["detail"]}


# ------------------------------------------------------------ unsubscribing
# The link in every alert email. No API key: the person clicking is not a user
# of this site, and the token in the link is what proves the address is theirs.
#
# Opening the link does not unsubscribe. Mail scanners and link previewers
# fetch every URL in a message, and a GET that acted would take people off
# lists they never asked to leave. The page asks; its button POSTs. A mail
# client's own "Unsubscribe" button POSTs directly (RFC 8058), and that is
# honoured without a page.

def _link_page(title: str, body: str, status: int = 200) -> HTMLResponse:
    """A page of its own for the links in an email — to unsubscribe, or to
    confirm. It arrives in a mail program, often on a phone, and needs
    nothing from the rest of the site."""
    import html as html_lib

    page = (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<meta name=\"robots\" content=\"noindex\">"
        f"<title>{html_lib.escape(title)}</title><style>"
        "body{font-family:Arial,Helvetica,sans-serif;font-size:16px;line-height:1.5;"
        "color:#1c1c1c;background:#fafaf7;margin:0;padding:48px 16px}"
        "main{max-width:520px;margin:0 auto;background:#fff;border:1px solid #e3e0d6;"
        "border-radius:8px;padding:28px}h1{font-size:20px;margin:0 0 12px}"
        "button{font:inherit;padding:8px 16px;border-radius:6px;border:1px solid #8a6d1f;"
        "background:#c8a24a;color:#1c1c1c;cursor:pointer}"
        ".muted{color:#666;font-size:14px}.mono{font-family:Consolas,monospace}"
        "</style></head><body><main>"
        f"<h1>{html_lib.escape(title)}</h1>{body}</main></body></html>")
    return HTMLResponse(page, status_code=status,
                        headers={"Cache-Control": "no-store",
                                 "Referrer-Policy": "no-referrer"})


def _optout_context(token: str) -> tuple[Store, dict, dict | None] | None:
    row = store_for(auth.DEFAULT_TENANT).optout_by_token(token) if token else None
    if row is None:
        return None
    store = store_for(row["tenant_id"])
    return store, row, store.alert_subscription(row["subscription_id"])


_UNKNOWN_LINK = ("This link is not recognised. The alert list it belonged to may have "
                 "been deleted, in which case no more emails will come from it.")


@app.get("/u/{token}", include_in_schema=False)
# The first unsubscribe links, sent before this one, went to /alerts/stop/.
@app.get("/alerts/stop/{token}", include_in_schema=False)
def unsubscribe_page(token: str) -> HTMLResponse:
    import html as html_lib

    found = _optout_context(token)
    if found is None:
        return _link_page("Link not recognised",
                                 f"<p>{_UNKNOWN_LINK}</p>", 404)
    _, row, sub = found
    e = html_lib.escape
    name = e(sub["name"]) if sub else "this list"
    who = f'<span class="mono">{e(row["email"])}</span>'
    if row["opted_out_at"]:
        return _link_page(
            "You are unsubscribed",
            f"<p>{who} no longer receives alerts from “{name}”.</p>"
            f'<form method="post" action="/u/{e(token)}/undo">'
            f'<p class="muted">Changed your mind?</p>'
            f"<button type=\"submit\">Subscribe again</button></form>")
    return _link_page(
        "Stop these alerts?",
        f"<p>Stop sending Contract Screener alerts for “{name}” to {who}?</p>"
        f'<form method="post" action="/u/{e(token)}">'
        f'<input type="hidden" name="List-Unsubscribe" value="One-Click">'
        f'<button type="submit">Unsubscribe</button></form>'
        f'<p class="muted" style="margin-top:16px">Only this address is taken off, and '
        f"only this list. Whoever runs the list will see that you left.</p>")


@app.post("/u/{token}", include_in_schema=False)
@app.post("/alerts/stop/{token}", include_in_schema=False)
def unsubscribe(token: str) -> HTMLResponse:
    import html as html_lib

    found = _optout_context(token)
    if found is None:
        return _link_page("Link not recognised", f"<p>{_UNKNOWN_LINK}</p>", 404)
    store, row, sub = found
    store.set_opted_out(token, True)
    e = html_lib.escape
    name = e(sub["name"]) if sub else "this list"
    return _link_page(
        "You are unsubscribed",
        f'<p><span class="mono">{e(row["email"])}</span> will get no more alerts from '
        f"“{name}”.</p>"
        f'<form method="post" action="/u/{e(token)}/undo">'
        f'<p class="muted">Did that by mistake?</p>'
        f'<button type="submit">Undo</button></form>')


@app.post("/u/{token}/undo", include_in_schema=False)
def resubscribe(token: str) -> HTMLResponse:
    import html as html_lib

    found = _optout_context(token)
    if found is None or found[2] is None:
        return _link_page("Link not recognised", f"<p>{_UNKNOWN_LINK}</p>", 404)
    store, row, sub = found
    e = html_lib.escape
    who = f'<span class="mono">{e(row["email"])}</span>'
    restored = bool(row["opted_out_at"]) and bool(row["restorable"])
    store.set_opted_out(token, False)
    if restored:
        return _link_page(
            "Subscribed again",
            f"<p>{who} is back on “{e(sub['name'])}”. The next alert will reach you "
            f"as before.</p>")
    return _link_page(
        "Not on the list",
        f"<p>{who} was not on “{e(sub['name'])}” when it unsubscribed, so it has not "
        f"been added. To be added, ask whoever runs the list.</p>")


# ------------------------------------------------------------- confirming
# The link in the one email a visitor's address is sent before any alert
# (`consent`). The same token as the unsubscribe link. As there, opening it
# only asks; the button acts.

def _confirm_page(token: str, row: dict, sub: dict | None, done: bool) -> HTMLResponse:
    import html as html_lib

    e = html_lib.escape
    name = e(sub["name"]) if sub else "this list"
    who = f'<span class="mono">{e(row["email"])}</span>'
    if row["opted_out_at"]:
        return _link_page(
            "You are unsubscribed",
            f"<p>{who} took itself off “{name}”.</p>"
            f'<form method="post" action="/u/{e(token)}/undo">'
            f'<p class="muted">Changed your mind?</p>'
            f"<button type=\"submit\">Subscribe again</button></form>")
    if row["status"] == consent.CONFIRMED:
        return _link_page(
            "Confirmed" if done else "Already confirmed",
            f"<p>{who} receives alerts for “{name}”. The first is sent when something "
            f"next changes.</p><p class=\"muted\">Every alert ends with a link to "
            f"unsubscribe.</p>")
    return _link_page(
        "Confirm email alerts",
        f"<p>Start sending Contract Screener alerts for “{name}” to {who}? An email arrives "
        f"when something changes for the companies it watches.</p>"
        f'<form method="post" action="/alerts/confirm/{e(token)}">'
        f'<button type="submit">Confirm alerts</button></form>'
        f'<p class="muted" style="margin-top:16px">If you did not ask for this, close '
        f"this page. Nothing will be sent to you.</p>")


@app.get("/alerts/confirm/{token}", include_in_schema=False)
def confirm_page(token: str) -> HTMLResponse:
    found = _optout_context(token)
    if found is None:
        return _link_page("Link not recognised", f"<p>{_UNKNOWN_LINK}</p>", 404)
    _, row, sub = found
    return _confirm_page(token, row, sub, done=False)


@app.post("/alerts/confirm/{token}", include_in_schema=False)
def confirm_recipient(token: str) -> HTMLResponse:
    found = _optout_context(token)
    if found is None:
        return _link_page("Link not recognised", f"<p>{_UNKNOWN_LINK}</p>", 404)
    store, row, sub = found
    if not row["opted_out_at"]:
        store.confirm_alert_recipient(token)
        row = store.optout_by_token(token) or row
    return _confirm_page(token, row, sub, done=True)


# -------------------------------------------------------------- type-ahead

USASPENDING_SUGGEST_MIN = USASpendingConnector.SUGGEST_MIN_CHARS

_suggest_cache: dict[str, list[str]] = {}
_suggest_lock = threading.Lock()


def _remote_suggestions(q: str) -> list[str]:
    """Contractor names from USAspending, cached and best effort.

    Cached per prefix because backspacing over a word would otherwise re-ask
    for something just answered, and because the slow prefixes are the short
    ones everybody types through on the way to a longer one.
    """
    key = q.lower()
    with _suggest_lock:
        if key in _suggest_cache:
            return _suggest_cache[key]

    from ..httpclient import HttpClient

    try:
        names = USASpendingConnector(HttpClient(cfg)).suggest_recipients(q)
    except Exception as exc:          # noqa: BLE001 - a suggestion is optional
        log.debug("suggestion lookup failed for %r: %s", q, exc)
        names = []

    with _suggest_lock:
        if len(_suggest_cache) > 500:
            _suggest_cache.clear()
        _suggest_cache[key] = names
    return names


def _awards(n) -> str:
    n = int(n or 0)
    return f"{n} award{'' if n == 1 else 's'}"


@app.get("/v1/suggest", tags=["search"],
          dependencies=[Depends(visitor_limit("lookups"))])
def suggest(q: str = Query("", max_length=120),
            store: Store = Depends(tenant_store)) -> dict:
    """What the search box offers while somebody is typing.

    Two kinds, kept apart because they mean different things. `local` is what
    this database has screened and can answer about now. `remote` is a
    contractor that exists in federal contracting but has never been screened
    here — offering it is the difference between a search box that only knows
    what you have already looked at and one you can start from.

    Nothing here screens anything. A screen takes minutes and hits half a
    dozen government APIs; it stays an explicit action.
    """
    q = q.strip()
    if len(q) < 2:
        return {"query": q, "local": [], "remote": [], "remote_checked": False}

    local: list[dict] = []
    for scope in scopes_mod.suggest(q):
        local.append({"kind": "scope", "label": scope.title(), "key": scope.id,
                      "detail": "every contractor — watch them all at once"})
    for row in store.search_entities(q, limit=6):
        local.append({"kind": "entity", "label": row["entity_name"],
                      "key": row["entity_key"], "severity": row.get("severity"),
                      "detail": _awards(row.get("contract_count"))})
    if len(local) < 6:
        # A name typed another way — "NanoNuclear", "Virtuix Holdings" — or
        # with a slip — "lockhed", "raythoen" — finds nothing word for word.
        # The nearest screened names are offered instead, and say that they
        # are a guess (Store.search_entities_loosely).
        seen = {item["key"] for item in local}
        for row in store.search_entities_loosely(q, limit=6 + len(seen)):
            if row["entity_key"] in seen or len(local) >= 6:
                continue
            local.append({"kind": "entity", "label": row["entity_name"],
                          "key": row["entity_key"], "close": True,
                          "severity": row.get("severity"),
                          "detail": "close match · " + _awards(row.get("contract_count"))})
    for row in store.search_officers(q, limit=3):
        local.append({"kind": "officer", "label": row.get("ko_name") or row["ko_email"],
                      "key": row["ko_email"], "detail": row.get("agency") or ""})
    for row in store.search_agencies(q, limit=3):
        label = row.get("sub_agency") or row.get("agency") or ""
        local.append({"kind": "agency", "label": label, "key": label,
                      "detail": f"{row.get('entity_count') or 0} contractor(s)"})

    known = {(item["label"] or "").upper() for item in local}
    remote = [{"kind": "unscreened", "label": name, "key": name,
               "detail": "not screened here yet"}
              for name in _remote_suggestions(q.strip(".,;: "))
              if name.upper() not in known]

    return {"query": q, "local": local, "remote": remote[:6],
            "remote_checked": len(q) >= USASPENDING_SUGGEST_MIN}


# ----------------------------------------------------------------- search

SEARCH_KINDS = {"entity": "entities", "contract": "contracts",
                "officer": "officers", "agency": "agencies"}


@app.get("/v1/search", tags=["search"],
          dependencies=[Depends(visitor_limit("lookups"))])
def search(request: Request, q: str = Query("", max_length=200),
           kind: str = Query("all", pattern="^(all|entity|contract|officer|agency)$"),
           limit: int = Query(10, ge=1, le=100),
           offset: int = Query(0, ge=0, le=100_000),
           store: Store = Depends(tenant_store)) -> dict:
    """One box over contractors, awards, contracting officers and agencies.

    An empty `q` is a browse rather than an error: it returns the largest of
    each kind, which is what an analyst opening the page for the first time
    wants to see.

    Paged by `offset`. Each list comes with `more`, true when rows exist past
    this page, rather than a total: a total would run every search twice, and
    what a page needs to know is whether there is a next one. Each list is
    asked for one row beyond `limit`, and that row is how `more` is known.
    """
    q = q.strip()
    if q and offset == 0:
        _remember(request, "search", q.lower(), q)
    searches = {
        "entities": store.search_entities,
        "contracts": store.search_contracts,
        "officers": store.search_officers,
        "agencies": store.search_agencies,
    }
    if kind == "all":
        wanted = list(searches)
        if not q:
            # A browse lists no awards: "the largest awards" is not a useful
            # first screen, and every contractor row already leads to its own.
            wanted.remove("contracts")
    else:
        wanted = [SEARCH_KINDS[kind]]

    body: dict = {"query": q, "offset": offset, "limit": limit}
    more: dict[str, bool] = {}
    for name in wanted:
        rows = searches[name](q, limit + 1, offset)
        more[name] = len(rows) > limit
        body[name] = rows[:limit]
    if "entities" in body:
        _with_ratings(store, body["entities"])
        if q and not offset and not body["entities"]:
            # No contractor has every word as typed. Those the name may mean
            # all the same ("NanoNuclear", "Virtuix Holdings", "lockhed") are
            # offered apart, as close matches, so a search is never answered
            # "nothing here" about a contractor that is here.
            body["close_entities"] = _with_ratings(
                store, store.search_entities_loosely(q, limit=min(limit, 10)))
    if kind == "all" and not q:
        body["contracts"] = []
        more["contracts"] = False
    body["more"] = more
    return body


@app.get("/v1/overview", tags=["search"])
def overview(store: Store = Depends(tenant_store),
             admin: bool = Depends(is_admin)) -> dict:
    """Everything the dashboard charts, in one call."""
    totals = store.totals()
    if _visitor(admin):
        totals["notices_pending"] = 0        # a visitor is shown no notices, nor their count
    return {
        "totals": totals,
        "severity": store.severity_counts(),
        # Every contractor, by what its row is called anywhere on the site.
        "ratings": store.rating_counts(),
        "categories": store.signal_category_counts(),
        "findings_by_day": store.findings_by_day(),
        "top_entities": store.search_entities("", limit=8),
        "recent_findings": store.search_findings(limit=8),
    }


@app.get("/v1/contracts/{contract_key:path}", tags=["search"])
def get_contract(contract_key: str, store: Store = Depends(tenant_store)) -> dict:
    contract = store.get_contract(contract_key)
    if contract is None:
        raise HTTPException(404, "No such contract.")
    findings = store.search_findings(entity_key=contract["entity_key"], limit=1)
    return {"contract": contract,
            "entity_finding": findings[0] if findings else None}


@app.get("/v1/officers", tags=["search"])
def list_officers(q: str = "", limit: int = Query(50, ge=1, le=200),
                  store: Store = Depends(tenant_store)) -> dict:
    return {"officers": store.search_officers(q, limit)}


@app.get("/v1/officers/{email}", tags=["search"])
def officer_profile(email: str,
                    offset: int = Query(0, ge=0, le=1_000_000),
                    limit: int = Query(PAGE_ROWS, ge=1, le=500),
                    store: Store = Depends(tenant_store)) -> dict:
    """What one contracting officer holds — the view that decides who to notify."""
    contracts, more = _paged(
        lambda n, off: store.contracts_where("ko_email", email, n, off), limit, offset)
    if not contracts:
        if offset:
            raise HTTPException(404, "No more awards for that officer.")
        raise HTTPException(404, "No contracts recorded for that officer.")
    # Over every award the officer holds, not the page shown: which of their
    # contractors have findings does not depend on which page is open.
    entity_keys = set(store.entity_keys_where("ko_email", email))
    findings = list(store.latest_findings(sorted(entity_keys)).values())
    return {
        "officer": {
            "email": email,
            "name": contracts[0].get("ko_name"),
            "confidence": contracts[0].get("ko_confidence"),
            "source": contracts[0].get("ko_source"),
            "agency": contracts[0].get("agency"),
        },
        **store.contract_totals("ko_email", email),
        "contracts": contracts,
        "contracts_shown": len(contracts),
        "contracts_offset": offset,
        "contracts_more": more,
        "entity_keys": sorted(entity_keys),
        "findings": sorted(findings, key=lambda f: -(f.get("total_score") or 0)),
    }


@app.get("/v1/agencies", tags=["search"])
def list_agencies(q: str = "", limit: int = Query(50, ge=1, le=200),
                  store: Store = Depends(tenant_store)) -> dict:
    return {"agencies": store.search_agencies(q, limit)}


@app.get("/v1/agencies/{name:path}", tags=["search"])
def agency_profile(name: str,
                   entities_offset: int = Query(0, ge=0, le=1_000_000),
                   officers_offset: int = Query(0, ge=0, le=1_000_000),
                   limit: int = Query(PAGE_ROWS, ge=1, le=500),
                   store: Store = Depends(tenant_store)) -> dict:
    # Two lists on one page, each paged on its own: turning through an
    # agency's contractors should not reset where its officer list was.
    contracts = store.contracts_where("agency", name, 1)
    # Every contractor at it, watched at once (scopes.py): a department, or a
    # sub-agency inside its department.
    scope = f"agency:{name}"
    if not contracts:
        contracts = store.contracts_where("sub_agency", name, 1)
        if contracts:
            scope = f"agency:{contracts[0]['agency']}|{name}"
    if not contracts:
        raise HTTPException(404, "No contracts recorded for that agency.")
    entities, entities_more = _paged(
        lambda n, off: store.entities_for_agency(name, n, off), limit, entities_offset)
    officers, officers_more = _paged(
        lambda n, off: store.officers_for_agency(name, n, off), limit, officers_offset)

    # Totals, contractors and officers all come from SQL over the whole agency.
    # Aggregating the 200-row page above understated every figure on the page,
    # and the officer list was filtered from the tenant's 200 best-funded
    # officers on a column that holds only one of an officer's agencies.
    return {
        "agency": name,
        **store.agency_totals(name),
        "entities": _with_ratings(store, entities),
        "entities_offset": entities_offset,
        "entities_more": entities_more,
        "officers": officers,
        "officers_offset": officers_offset,
        "officers_more": officers_more,
        # Every contractor, for "watch them all" — not the page shown.
        "entity_keys": store.entity_keys_for_agency(name),
        "scope": scope,
    }


# --------------------------------------------------------------- identity

@app.get("/v1/identity", tags=["identity"])
def list_identities(status: str = Query("", pattern="^(|auto|confirmed|rejected)$"),
                    limit: int = Query(200, ge=1, le=500),
                    store: Store = Depends(tenant_store)) -> dict:
    """Resolved identities, least confident first — the review queue."""
    return {"links": store.entity_links(status=status, limit=limit)}


@app.get("/v1/entities/{entity_key}/identity", tags=["identity"])
def get_identity(entity_key: str, store: Store = Depends(tenant_store)) -> dict:
    link = store.get_entity_link(entity_key)
    if link is None:
        raise HTTPException(404, "No identity resolution recorded for that entity.")
    return link


@app.post("/v1/entities/{entity_key}/identity", tags=["identity"])
def set_identity(entity_key: str, body: IdentityDecision,
                 tenant: str = Depends(require_tenant)) -> dict:
    """Confirm, correct or reject which SEC registrant a contractor is.

    This is the highest-leverage correction in the tool. EDGAR full-text search
    is constrained by CIK, so a wrong mapping does not return nothing — it
    returns another registrant's exhibits under this contractor's name. A
    decision here is remembered and outranks the name matcher permanently.
    """
    store = store_for(tenant)
    known_cik = (store.get_entity_link(entity_key) or {}).get("cik")
    if body.status == "confirmed" and not (body.cik or known_cik):
        raise HTTPException(
            422, "Confirming an identity needs a CIK — either already resolved for "
                 "this entity or supplied here.")
    link = store.set_entity_link(
        entity_key, status=body.status, cik=body.cik, note=body.note,
        matched_title=body.matched_title,
        decided_by=body.decided_by.strip() or f"api-key:{tenant}")
    # Its fundraising history is not news to lists already watching it.
    alerts_engine.baseline_entity(store, entity_key)
    return link


# ------------------------------------------------------------ dispositions

@app.post("/v1/dispositions", tags=["dispositions"], status_code=201)
def record_disposition(body: SignalDisposition,
                       tenant: str = Depends(require_tenant)) -> dict:
    """Record whether a signal was right.

    Rule weights were set by judgement and have never been measured against
    anything. This is the measurement: every verdict here is one labelled
    example, and `GET /v1/rules/precision` is what they add up to.
    """
    store = store_for(tenant)
    store.record_disposition(
        signal_id=body.signal_id, entity_key=body.entity_key, rule_id=body.rule_id,
        verdict=body.verdict, category=body.category, severity=body.severity,
        note=body.note, decided_by=body.decided_by.strip() or f"api-key:{tenant}",
        run_id=body.run_id)
    return {"signal_id": body.signal_id, "verdict": body.verdict}


@app.get("/v1/rules", tags=["rules"])
def list_rules(store: Store = Depends(tenant_store)) -> dict:
    """Every rule seen here, with its precision and its tenant settings.

    One view rather than two, because the decision is one decision: a rule's
    measured precision is the reason to change its weight or switch it off.
    """
    precision = {r["rule_id"]: r for r in store.rule_precision()}
    settings = store.rule_settings()
    catalogue = store.rules_seen()

    rows = []
    for rule_id in sorted(set(catalogue) | set(precision) | set(settings)):
        measured = precision.get(rule_id, {})
        override = settings.get(rule_id)
        rows.append({
            "rule_id": rule_id,
            # What makes it fire and the regulation it bears on: what a
            # notice's Basis line cites for the same rule.
            **rule_catalogue.describe(rule_id),
            "category": measured.get("category") or catalogue.get(rule_id, ""),
            "enabled": override["enabled"] if override else True,
            "weight": override["weight"] if override else 1.0,
            "overridden": override is not None,
            "note": (override or {}).get("note", ""),
            "true_positive": measured.get("true_positive", 0),
            "false_positive": measured.get("false_positive", 0),
            "unclear": measured.get("unclear", 0),
            "precision": measured.get("precision"),
        })
    return {"rules": rows}


@app.put("/v1/rules/{rule_id}", tags=["rules"])
def set_rule(rule_id: str, body: RuleSetting,
             tenant: str = Depends(require_admin)) -> dict:
    """Override a rule for this tenant. Takes effect on the next screen."""
    store = store_for(tenant)
    store.set_rule_setting(
        rule_id, enabled=body.enabled, weight=body.weight, note=body.note,
        decided_by=body.decided_by.strip() or f"api-key:{tenant}")
    return {"rule_id": rule_id, **store.rule_settings().get(rule_id, {})}


@app.delete("/v1/rules/{rule_id}", status_code=204, tags=["rules"])
def clear_rule(rule_id: str, tenant: str = Depends(require_admin)) -> Response:
    """Drop the override and go back to the engine default."""
    store_for(tenant).clear_rule_setting(rule_id)
    return Response(status_code=204)


# ------------------------------------------------------------------ policy

def _policy_catalogue() -> dict:
    """Everything the settings page needs to label its controls. Served, not
    hard-coded in the page, so the two cannot drift apart."""
    return {
        "categories": screening.CATEGORIES,
        "release_kinds": screening.RELEASE_KINDS,
        "notice_severities": list(screening.NOTICE_SEVERITIES),
        "notice_modes": screening.NOTICE_MODES,
        "events": {name: {"rule_id": e.rule_id, "label": e.label,
                          "requires_new": e.requires_new}
                   for name, e in screening.EVENTS.items()},
    }


@app.get("/v1/policy", tags=["policy"])
def get_policy(store: Store = Depends(tenant_store)) -> dict:
    """What this tenant screens for and what raises a notice."""
    stored = store.screening_policy()
    policy, notes = screening.ScreeningPolicy.from_dict(stored)
    return {"policy": policy.to_dict(), "is_default": not stored,
            "notes": notes, "catalogue": _policy_catalogue()}


@app.put("/v1/policy", tags=["policy"])
def set_policy(body: dict, tenant: str = Depends(require_admin)) -> dict:
    """Save a policy. Takes effect on the next screen.

    Anything inconsistent is corrected rather than refused — a notice for a
    category that is not screened, an "always notify" whose source is switched
    off — and each correction is returned, so the person saving it is told
    what changed instead of being handed an error to decode.
    """
    store = store_for(tenant)
    policy, notes = screening.ScreeningPolicy.from_dict(body)
    store.set_screening_policy(policy.to_dict(),
                               updated_by=str(body.get("updated_by") or "")
                               or f"api-key:{tenant}")
    log.info("screening policy updated for %s", tenant)
    return {"policy": policy.to_dict(), "is_default": False, "notes": notes,
            "catalogue": _policy_catalogue()}


@app.delete("/v1/policy", status_code=204, tags=["policy"])
def reset_policy(tenant: str = Depends(require_admin)) -> Response:
    """Back to the defaults, and to any later change in what they are."""
    store_for(tenant).clear_screening_policy()
    return Response(status_code=204)


@app.post("/v1/policy/preview", tags=["policy"])
def preview_policy(body: dict, store: Store = Depends(tenant_store)) -> dict:
    """What a policy would have done, run over each contractor's latest finding.

    Nothing is saved and nothing is queued. The same decision function the
    screen uses runs over history, with the same memory of what has already
    been notified — so "0 would raise" after a policy change usually means
    "you have already been told", and the reasons say which.

    It previews the notice half only. Which categories a finding would contain
    under a different screening selection is a question about evidence that
    was never gathered, and pretending to answer it would be worse than not.
    """
    policy, notes = screening.ScreeningPolicy.from_dict(body)
    latest: dict[str, dict] = {}
    for row in store.search_findings(limit=500):
        key = ((row.get("entity") or {}).get("uei")
               or (row.get("entity") or {}).get("name") or "").upper()
        if key and key not in latest:
            latest[key] = row

    would_raise: list[dict] = []
    held: dict[str, int] = {}
    for key, finding in latest.items():
        signals = [s for s in (finding.get("signals") or [])
                   if s.get("category") in policy.categories]
        decision = screening.decide_notice(
            finding.get("severity") or "info", signals, policy,
            already_notified=store.notified_signal_ids(key))
        if decision.raise_notice:
            would_raise.append({"entity_key": key,
                                "entity_name": (finding.get("entity") or {}).get("name"),
                                "severity": finding.get("severity"),
                                "reason": decision.reason})
        else:
            held[decision.reason] = held.get(decision.reason, 0) + 1

    return {"contractors": len(latest), "would_raise": len(would_raise),
            "examples": would_raise[:10],
            "held": [{"reason": r, "count": n}
                     for r, n in sorted(held.items(), key=lambda kv: -kv[1])],
            "notes": notes}


@app.get("/v1/rules/precision", tags=["dispositions"])
def rule_precision(store: Store = Depends(tenant_store)) -> dict:
    """Per-rule precision from reviewer verdicts, worst first.

    A rule with no verdicts has `precision: null` — unmeasured, which is not
    the same as perfect, and the UI says so rather than showing a hopeful 100%.
    """
    rules = store.rule_precision()
    judged = sum(r["true_positive"] + r["false_positive"] for r in rules)
    return {
        "rules": rules,
        "totals": {
            "rules_with_verdicts": len(rules),
            "verdicts": sum(r["reviewed"] for r in rules),
            "judged": judged,
            "overall_precision": (
                round(sum(r["true_positive"] for r in rules) / judged, 3)
                if judged else None),
        },
    }


@app.get("/v1/entities/{entity_key}/dispositions", tags=["dispositions"])
def entity_dispositions(entity_key: str,
                        store: Store = Depends(tenant_store)) -> dict:
    return {"entity_key": entity_key.upper(),
            "dispositions": store.dispositions_for_entity(entity_key)}


# -------------------------------------------------------------- documents

@app.get("/v1/documents", tags=["documents"])
def entity_documents(entity_key: str = Query(..., min_length=1),
                     store: Store = Depends(tenant_store)) -> dict:
    """Source documents gathered while screening one contractor."""
    return {"entity_key": entity_key.upper(),
            "documents": store.documents_for_entity(entity_key)}


# source and key are query parameters, not path segments: a document key is
# `web:lockheedmartin.com/news`, which contains both a colon and slashes.
@app.get("/v1/documents/history", tags=["documents"])
def document_history(source: str, key: str, limit: int = Query(50, ge=1, le=200),
                     store: Store = Depends(tenant_store)) -> dict:
    revisions = store.document_timeline(source, key, limit=limit)
    if not revisions:
        raise HTTPException(404, "No revisions recorded for that document.")
    return {"source": source, "document_key": key, "revisions": revisions}


@app.get("/v1/documents/diff", tags=["documents"])
def document_diff(source: str, key: str, from_sha: str = "", to_sha: str = "",
                  entity_key: str = "",
                  store: Store = Depends(tenant_store)) -> dict:
    """What changed between two revisions. Defaults to the two most recent.

    This is the screen a CLI cannot do well, and the one the change-detection
    design exists to serve: not "this company mentions the Cayman Islands" but
    "this paragraph appeared on their site last Tuesday".

    Pass `entity_key` to have the lines a rule actually fired on marked, so the
    diff and the finding are joined up rather than left side by side.
    """
    result = store.document_diff(source, key, from_sha=from_sha, to_sha=to_sha)
    if "error" in result:
        raise HTTPException(404, result["error"])

    if entity_key:
        signals = store.signals_for_document(entity_key, key)
        result["lines"] = annotate_diff(result["lines"], signals)
        result["signals"] = signals
    return result


# -------------------------------------------------------------- watchlists

@app.post("/v1/watchlists", status_code=201, tags=["watchlists"])
def create_watchlist(body: WatchlistRequest,
                     store: Store = Depends(tenant_store)) -> dict:
    override, policy, notes = screening.clean_override(store.screening_policy(),
                                                       body.policy)
    watchlist_id = store.create_watchlist(body.name, body.screen.model_dump(),
                                          policy=override or None)
    return {"watchlist_id": watchlist_id, "name": body.name, "active": True,
            "policy_override": override, "policy": policy.to_dict(), "notes": notes}


def _visitor(admin: bool) -> bool:
    """Someone on a public site with no account and no key the site knows.
    They share the site's own workspace, so what its owner keeps there — its
    watchlists, the notices drafted for its reviewers — is not theirs to be
    shown: a first visit found the owner's AFWERX watch and its notices on
    pages that read as the visitor's own (November 2026)."""
    return cfg.public and not admin


_WATCHLIST_ID = re.compile(r"^[0-9a-f]{6,32}$")


@app.get("/v1/watchlists", tags=["watchlists"])
def list_watchlists(mine: str = Query("", max_length=2000),
                    store: Store = Depends(tenant_store),
                    admin: bool = Depends(is_admin)) -> dict:
    """The workspace's watchlists. A visitor (`_visitor`) is shown only those
    whose ids they name in `mine` — the ones their own browser made and kept
    the ids of, comma-separated — so someone who has never been here sees none.
    Accounts and key holders see their workspace's, as before."""
    tenant_policy = store.screening_policy()
    rows = store.list_watchlists()
    visitor = _visitor(admin)
    if visitor:
        own = {i for i in (x.strip().lower() for x in mine.split(",")[:50])
               if _WATCHLIST_ID.match(i)}
        rows = [r for r in rows if r["watchlist_id"] in own]
    for r in rows:
        r["params"] = _json(r.get("params"))
        override = _json(r.pop("policy", None)) or {}
        r["policy_override"] = override
        r["policy"] = screening.merge(tenant_policy, override)[0].to_dict()
    return {"watchlists": rows, "visitor": visitor}


@app.put("/v1/watchlists/{watchlist_id}/policy", tags=["watchlists"])
def set_watchlist_policy(watchlist_id: str, body: dict,
                         store: Store = Depends(tenant_store)) -> dict:
    """Replace the settings this watchlist overrides. Takes effect on its next run.

    Name only what differs from the tenant policy — `{"notice_min_severity":
    "low"}` for a portfolio of high-priority primes. Unnamed settings keep
    following the tenant, including later changes to it. Inconsistencies are
    corrected and reported, as for the tenant policy.
    """
    override, policy, notes = screening.clean_override(store.screening_policy(), body)
    if not store.set_watchlist_policy(watchlist_id, override or None):
        raise HTTPException(404, "No such watchlist.")
    return {"watchlist_id": watchlist_id, "policy_override": override,
            "policy": policy.to_dict(), "notes": notes}


@app.delete("/v1/watchlists/{watchlist_id}/policy", tags=["watchlists"])
def clear_watchlist_policy(watchlist_id: str,
                           store: Store = Depends(tenant_store)) -> dict:
    """Back to the tenant policy for everything."""
    if not store.set_watchlist_policy(watchlist_id, None):
        raise HTTPException(404, "No such watchlist.")
    policy, _ = screening.merge(store.screening_policy(), None)
    return {"watchlist_id": watchlist_id, "policy_override": {},
            "policy": policy.to_dict()}


@app.post("/v1/watchlists/{watchlist_id}/run", status_code=202, tags=["watchlists"],
          dependencies=[Depends(visitor_limit("screens"))])
def run_watchlist(watchlist_id: str, request: Request,
                  tenant: str = Depends(require_tenant)) -> dict:
    store = store_for(tenant)
    rows = [w for w in store.list_watchlists() if w["watchlist_id"] == watchlist_id]
    if not rows:
        raise HTTPException(404, "No such watchlist.")
    # Asked for by a person: over a whole office, screen again those screened
    # longest ago even when none is due (ScreenOptions.rescreen_now).
    options = {**_json(rows[0]["params"]), "watchlist_id": watchlist_id,
               "rescreen_now": True}
    later = _run_later(request, first=not rows[0].get("last_run_at"))
    run_id = store.start_run(options.get("agency", ""), options,
                             status="scheduled" if later else "queued")
    store.mark_watchlist_run(watchlist_id, run_id)
    if later:
        return {"run_id": run_id, **later}
    queue.enqueue(tenant, run_id, options, **_hold_for(run_id, request))
    return {"run_id": run_id, "status": "queued", **_execute_link(run_id)}


@app.post("/v1/watchlists/{watchlist_id}/resume", tags=["watchlists"])
def resume_watchlist(watchlist_id: str, store: Store = Depends(tenant_store)) -> dict:
    """Put a paused watchlist back on the nightly sweep."""
    if not store.set_watchlist_active(watchlist_id, True):
        raise HTTPException(404, "No such watchlist.")
    return {"watchlist_id": watchlist_id, "active": True}


@app.delete("/v1/watchlists/{watchlist_id}", tags=["watchlists"])
def deactivate_watchlist(watchlist_id: str,
                         store: Store = Depends(tenant_store)) -> dict:
    """Pause a watchlist. Nothing is removed, and resuming is open to all, so
    pausing is too."""
    if not store.set_watchlist_active(watchlist_id, False):
        raise HTTPException(404, "No such watchlist.")
    return {"watchlist_id": watchlist_id, "active": False}


# ----------------------------------------------------------------- notices

# `superseded` and `withdrawn` are housekeeping, not decisions: an undecided
# draft replaced by a newer one for the same contractor, or one drawn from a
# flag the rules no longer raise (risk/rescore.py). They must be filterable, or
# the history of a contractor's notices would have holes a reviewer could not
# account for.
NOTICE_STATUS = ("^(|pending|approved|rejected|drafted|sent|suppressed|superseded"
                 "|withdrawn)$")


@app.get("/v1/notices", tags=["notices"])
def list_notices(status: str = Query("", pattern=NOTICE_STATUS),
                 limit: int = Query(50, ge=1, le=200),
                 store: Store = Depends(tenant_store),
                 admin: bool = Depends(is_admin),
                 trusted: bool = Depends(vouched)) -> dict:
    """The workspace's notices, for the people who review them. A visitor
    (`_visitor`) is shown none: they are drafts to federal officials about
    named companies, waiting on the site's own reviewers."""
    visitor = _visitor(admin)
    notices = [] if visitor else store.list_notices(status=status, limit=limit)
    sends = store.notice_sends([n["notice_id"] for n in notices])
    return {"notices": [_shown_notice(store, n, sends.get(n["notice_id"], []), admin)
                        for n in notices],
            "sending": {k: v for k, v in _notice_state(trusted or not admin).items()
                        if admin or k != "detail"},
            "reply_to": bool(Mailer(cfg).reply_to), "can_decide": admin,
            "visitor": visitor}


def _shown_notice(store: Store, notice: dict, sends: list[dict], admin: bool) -> dict:
    """A notice as the page shows it. The officer's address is public record
    (it comes from the award); where a copy went, and who sent it, may be a
    private address, and visitors to a public site see those masked."""
    out = {**notice, "edits": store.notice_edits(notice), "sends": [
        {k: r[k] for k in ("role", "recipient", "via", "status", "detail", "sent_by",
                           "sent_at")} for r in sends]}
    if not admin:
        for key in ("delivered_to", "delivery_detail", "decided_by"):
            out[key] = consent.mask_text(out.get(key) or "") or None
        out["sends"] = [{**r, "recipient": consent.mask_text(r["recipient"]),
                         "detail": consent.mask_text(r["detail"] or ""),
                         "sent_by": consent.mask_text(r["sent_by"] or "")}
                        for r in out["sends"]]
    return out


# Declared before /v1/notices/{notice_id}: routes match in definition order, and
# the bare parameter would otherwise capture "abc123.eml" as an id and 404.
@app.get("/v1/notices/{notice_id}.eml", tags=["notices"])
def download_notice(notice_id: str, store: Store = Depends(tenant_store),
                    admin: bool = Depends(is_admin)) -> Response:
    notice = None if _visitor(admin) else store.get_notice(notice_id)
    if notice is None:
        raise HTTPException(404, "No such notice.")
    msg = render_notice.message_from_notice(notice, sender=cfg.gmail_sender)
    return Response(
        content=bytes(msg), media_type="message/rfc822",
        headers={"Content-Disposition":
                 f'attachment; filename="notice_{notice_id}.eml"'})


@app.get("/v1/notices/{notice_id}", tags=["notices"])
def get_notice(notice_id: str, store: Store = Depends(tenant_store),
               admin: bool = Depends(is_admin)) -> dict:
    # As the list has it: a visitor is shown no notice, by its id either.
    notice = None if _visitor(admin) else store.get_notice(notice_id)
    if notice is None:
        raise HTTPException(404, "No such notice.")
    return _shown_notice(store, notice, store.notice_sends([notice_id]).get(notice_id, []),
                         admin)


def _decider(body: NoticeDecision, tenant: str, who: str = "") -> str:
    """Who to record as having decided.

    Someone signed in is recorded by their address, whatever the request
    says. Keys are shared per tenant, so without a name in the request the
    honest attribution is the key, labelled as one. The bare tenant id was used
    before, and a tenant called "default" produced "decided by default" — which
    reads as an automatic approval on exactly the record meant to prove a person
    looked.
    """
    return who or body.decided_by.strip() or f"api-key:{tenant}"


def _decision_error(outcome: str) -> None:
    if outcome == "not_found":
        raise HTTPException(404, "No such notice.")
    if outcome == "already_decided":
        raise HTTPException(
            409, "This notice has already been decided. Decisions are final so a "
                 "rejection cannot be silently overturned.")


@app.post("/v1/notices/{notice_id}/approve", tags=["notices"])
def approve_notice(notice_id: str, body: NoticeDecision, request: Request,
                   tenant: str = Depends(require_admin),
                   who: str = Depends(signed_in),
                   trusted: bool = Depends(vouched)) -> dict:
    """Approve a notice, optionally with an edited body, then send it.

    Approval is the decision; sending follows it, to whoever `send_to` names:
    the contracting officer on the notice (as approving always has), an
    address the reviewer chooses (`copy_to`), both, or nobody yet. Where it
    can go and how is `notify.notices`: Gmail, or the site's mail service
    once NOTICES_SEND allows officers, and FOCI_EMAIL_REDIRECT_TO over both.
    From a workspace someone made by signing up, the site sends nothing to an
    officer — a notice from them goes from their own mailbox — and copies go
    only to their organisation's confirmed addresses (`vouched`).
    If sending does not happen — switched off, refused — the approval still
    stands and `POST /v1/notices/{id}/deliver` tries again.

    An edit may change anything except the limitations statement. That paragraph
    is what makes the notice a screening result rather than an assertion about a
    named company, so a body without it is refused rather than sent.
    """
    store = store_for(tenant)
    notice = store.get_notice(notice_id)
    if notice is None:
        raise HTTPException(404, "No such notice.")
    if body.to_officer and not (notice.get("recipient") or "").strip():
        raise HTTPException(
            409, "This notice has no resolved contracting officer, so it cannot be sent "
                 "to one. Approve it with a copy to an address you choose, or download "
                 "the .eml and route it yourself.")
    _check_copy(request, body, trusted)
    if body.body_text and not render_notice.has_disclaimer(body.body_text):
        raise HTTPException(
            422, "The edited notice no longer contains the limitations statement. "
                 "It can be reworded around, but not removed: without it the notice "
                 "reads as a finding against the contractor rather than a screen.")

    decider = _decider(body, tenant, who)
    _decision_error(store.decide_notice(
        notice_id, "approved", decided_by=decider, note=body.note,
        body_text=body.body_text))
    edited = bool((store.get_notice(notice_id) or {}).get("original_body_text"))
    sent = _send(store, notice_id, body, sent_by=decider, officers=trusted)
    return {"notice_id": notice_id, "edited": edited, **sent}


@app.post("/v1/notices/{notice_id}/deliver", tags=["notices"])
def deliver_notice(notice_id: str, request: Request, body: NoticeSend | None = None,
                   tenant: str = Depends(require_admin),
                   who: str = Depends(signed_in),
                   trusted: bool = Depends(vouched)) -> dict:
    """Send an approved notice: to the officer, an address you choose, or both.

    To the officer only once: for a notice approved while sending was off,
    or whose sending failed. A copy to a chosen address can go from any
    approved notice, delivered or not, and as often as asked. A notice not
    yet approved, or rejected, goes nowhere.
    """
    store = store_for(tenant)
    body = body or NoticeSend()
    notice = store.get_notice(notice_id)
    if notice is None:
        raise HTTPException(404, "No such notice.")
    if body.to_officer and notice["status"] != "approved":
        raise HTTPException(
            409, f"Only an approved notice that has not reached the officer can be sent "
                 f"to them; this one is {notice['status']}."
                 + (" A copy to an address you choose can still go."
                    if notice["status"] in ("drafted", "sent") else ""))
    if notice["status"] not in ("approved", "drafted", "sent"):
        raise HTTPException(409, f"Only an approved notice can be sent; this one is "
                                 f"{notice['status']}.")
    if body.to_officer and not (notice.get("recipient") or "").strip():
        raise HTTPException(409, "This notice has no resolved contracting officer. Send a "
                                 "copy to an address you choose instead.")
    if body.send_to == "none":
        raise HTTPException(400, "Say who to send it to.")
    _check_copy(request, body, trusted)
    return {"notice_id": notice_id,
            **_send(store, notice_id, body, sent_by=_decider(NoticeDecision(), tenant, who),
                    officers=trusted)}


# One notifier for the process, so a Gmail connection is made once rather than
# on every approval.
_gmail = GmailNotifier(cfg)


OWN_MAILBOX = (
    "This site does not email contracting officers for a workspace made by signing up, "
    "because its name would be on the email. Send yourself a copy and forward it from "
    "your own mailbox, or download the .eml.")


def _notice_state(officers: bool) -> dict:
    """What sending does, for this workspace: the site's own state, or — where
    the site sends nothing to officers for it — how a notice goes instead."""
    state = notice_sending.state(cfg)
    if officers:
        return state
    return {"mode": "own_mailbox", "detail": OWN_MAILBOX, "copies": state["copies"],
            "via": state["via"]}


def _check_copy(request: Request, body: NoticeSend, trusted: bool) -> None:
    """A copy from a workspace not vouched for goes to its own people only.
    Checked before a decision is recorded, so a refusal changes nothing."""
    if trusted or not body.copy_to:
        return
    user = session_user(request)
    if user is None:
        raise HTTPException(403, "Sign in to send a copy of a notice.")
    _only_own_people(user, [body.copy_to], "a copy of a notice")


def _send(store: Store, notice_id: str, body: NoticeSend, *, sent_by: str,
          officers: bool = True) -> dict:
    """Send an approved notice where `body` says, recording each attempt.

    `delivery` is the officer's copy, as it always was — `outcome` says what
    happened, "not_requested" when it was not asked for — and `copy` the copy
    to a chosen address, if any. Without `officers`, the officer's copy is
    not sent, and says why (OWN_MAILBOX).
    """
    notice = store.get_notice(notice_id) or {}
    state = _notice_state(officers)
    delivery = {**state, "outcome": "not_requested", "to": "",
                "detail": "Not sent to the contracting officer."}
    copy = None
    targets = []
    if body.to_officer:
        targets.append((notice_sending.OFFICER, notice.get("recipient") or ""))
    if body.copy_to:
        targets.append((notice_sending.COPY, body.copy_to))
    for role, address in targets:
        if role == notice_sending.OFFICER and not officers:
            out = notice_sending.Outcome(role, address, "rendered",
                                         "Nothing was sent to the contracting officer. "
                                         + OWN_MAILBOX)
        else:
            out = notice_sending.send(cfg, _gmail, notice, role=role, address=address)
        store.log_notice_send(notice_id, role=role, recipient=out.to, via=out.via,
                              status=out.status, detail=out.detail, sent_by=sent_by)
        if role == notice_sending.OFFICER:
            if store.record_notice_delivery(notice_id, out.status, delivered_to=out.to,
                                            detail=out.detail) != "ok":
                # Decided by someone else between the read and the write; what
                # happened is still worth saying, but the row is theirs.
                log.warning("notice %s changed state during delivery", notice_id)
            delivery = {**state, "outcome": out.status, "to": out.to, "detail": out.detail}
        else:
            copy = {"outcome": out.status, "to": out.to, "detail": out.detail}
    current = store.get_notice(notice_id) or {}
    return {"status": current.get("status", ""), "delivery": delivery, "copy": copy}


@app.post("/v1/notices/{notice_id}/reject", tags=["notices"])
def reject_notice(notice_id: str, body: NoticeDecision,
                  tenant: str = Depends(require_admin),
                  who: str = Depends(signed_in)) -> dict:
    """Reject a notice.

    Worth capturing the reason: rejections are the only labelled false-positive
    data this tool ever gets, and rule weights cannot be tuned without them.
    """
    store = store_for(tenant)
    _decision_error(store.decide_notice(
        notice_id, "rejected", decided_by=_decider(body, tenant, who), note=body.note))
    return {"notice_id": notice_id, "status": "rejected"}


# ---------------------------------------------------------------------- web
# Mounted last: FastAPI matches routes in declaration order, so every /v1 route
# above wins before this catch-all sees the request.
_WEB_DIR = Path(__file__).resolve().parent.parent / "web"


def _asset_fingerprint(*names: str) -> str:
    """A short hash of the web assets as they are on disk right now.

    Appended to the script and stylesheet URLs so that a deploy changes the
    URLs and a browser cannot keep serving the previous build. The version
    number will not do: two deploys usually share one, and the failure is
    silent — a page that looks like it is up to date while missing whatever
    was just shipped.
    """
    digest = hashlib.sha256()
    for name in names:
        path = _WEB_DIR / name
        if path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


if _WEB_DIR.is_dir():
    ASSET_VERSION = _asset_fingerprint("app.js", "styles.css", "intro.js")

    @app.get("/", include_in_schema=False)
    @app.get("/index.html", include_in_schema=False)
    def web_index() -> Response:
        """The shell, always revalidated, with fingerprinted asset URLs.

        Serving this through StaticFiles let a browser hold a cached copy
        indefinitely, so a deploy could land and a returning visitor would go
        on running the previous build — missing a whole feature with nothing
        on the page to say why. The shell is tiny; revalidating it is cheap,
        and it is what makes the fingerprints below reachable.
        """
        html = (_WEB_DIR / "index.html").read_text(encoding="utf-8")
        html = (html.replace("./app.js", f"./app.js?v={ASSET_VERSION}")
                    .replace("./styles.css", f"./styles.css?v={ASSET_VERSION}")
                    .replace("./intro.js", f"./intro.js?v={ASSET_VERSION}"))
        return HTMLResponse(html, headers={
            "Cache-Control": "no-cache, must-revalidate",
        })

    app.mount("/", StaticFiles(directory=str(_WEB_DIR), html=True), name="web")
else:  # pragma: no cover - only if the package was built without web assets
    ASSET_VERSION = ""
    log.warning("web assets missing at %s; API only", _WEB_DIR)
