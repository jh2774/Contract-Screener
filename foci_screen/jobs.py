"""Screening as a background job.

A screen takes minutes — it walks USAspending, FPDS, EDGAR, OFAC and a handful
of contractor websites, all of them rate-limited on purpose. Holding an HTTP
connection open for that is the single thing that stops the CLI design from
being a service, so the API creates a run row, hands the work to a queue, and
returns a `run_id` immediately.

Three backends, chosen by configuration:

  * **RQ.** The real one. Work survives a web-process restart, and the worker
    scales independently of the API — which matters because the worker is the
    process carrying a headless browser.
  * **Thread.** Local development and the CLI. No Redis, no worker to run, and
    a job dies with the process. Fine when the process is a terminal someone
    is watching; not fine in production, which is why a deployment sets Redis.
  * **Request.** For a host that stops a function once its response is sent
    (Vercel). Nothing is started here: the page that asked for the screen
    then calls `POST /v1/screens/{id}/execute`, and the screen runs inside
    that request, up to the time limit (`FOCI_SCREEN_SECONDS`).

The job function is module-level and takes only JSON-serialisable arguments so
RQ can address it by import path.
"""
from __future__ import annotations

import dataclasses
import logging
import threading
import traceback

from .config import Config, get_config
from .connectors.browser import BrowserRenderer
from .httpclient import HttpClient
from .notify import render as render_notice
from .pipeline import Screener, ScreenOptions
from .policy import decide_notice, policy_for, setting_note, site_only
from .risk import engine
from .store import Store

log = logging.getLogger("foci.jobs")

# The default notice threshold. A tenant's screening policy may move it; see
# policy.py. Findings below it remain queryable — the point of the change feed
# is that most nights are quiet — but nobody is asked to review them.
NOTICE_THRESHOLD = "medium"
SEVERITY_ORDER = ["info", "low", "medium", "high", "critical"]


def severity_at_least(severity: str, floor: str) -> bool:
    try:
        return SEVERITY_ORDER.index(severity) >= SEVERITY_ORDER.index(floor)
    except ValueError:
        return False


def build_screener(cfg: Config, store: Store) -> tuple[Screener, BrowserRenderer]:
    """Assemble a screener with a headless browser attached."""
    http = HttpClient(cfg)
    browser = BrowserRenderer(timeout=cfg.browser_timeout, enabled=cfg.browser_enabled,
                              identity=cfg.user_agent)
    return Screener(cfg, http, store, browser=browser), browser


# --------------------------------------------------------------------- the job

class OutOfTime(BaseException):
    """The screen reached its time limit.

    A BaseException, so that nothing between the progress callback and the
    job — a connector's own `except Exception` — swallows it and carries on.
    """


def time_limit_note(seconds: int) -> str:
    return (f"Stopped at this site's time limit for one screen ({seconds // 60} min "
            f"{seconds % 60:02d} s). The contractors screened before then are saved, with "
            f"their findings on their pages; no notices were drafted for this run. Screen "
            f"fewer contractors at a time to finish within the limit.")


# Where a screen run in this process gets its Store. The web app shares its
# own (api.app.store_for), so a screen run inside a request or a thread takes
# no database connection of its own; a worker on its own opens one.
_store_provider = None
_shared_dsn = ""


def share_stores(provider, dsn: str) -> None:
    """Have screens in this process against the database `dsn` use
    `provider(tenant_id)` for their Store."""
    global _store_provider, _shared_dsn
    _store_provider, _shared_dsn = provider, dsn


def run_screen_job(tenant_id: str, run_id: str, options: dict,
                   limit_seconds: int = 0) -> dict:
    """Execute one screen. Called by an RQ worker, a local thread, or the
    request that runs it (`limit_seconds` then says how long it may take)."""
    import time

    cfg = get_config()
    shared = _store_provider is not None and _shared_dsn == cfg.dsn
    store = _store_provider(tenant_id) if shared else Store(cfg.dsn, tenant_id=tenant_id)
    screener, browser = build_screener(cfg, store)
    deadline = time.monotonic() + limit_seconds if limit_seconds else None

    def progress(msg: str) -> None:
        text = msg.strip()
        if text:
            store.set_run_progress(run_id, text)
        # Checked at each step a screen reports, so it stops between steps
        # rather than being cut off by the host part-way through a write.
        if deadline is not None and time.monotonic() >= deadline:
            raise OutOfTime

    try:
        store.mark_running(run_id)
        opts = ScreenOptions(**options)
        if opts.scope and limit_seconds and not opts.time_budget:
            # A run over a whole office plans its own time, so it can stop
            # cleanly — with its notices drafted — before the hard limit.
            opts.time_budget = max(60, limit_seconds - 30)
        result = screener.run(opts, progress=progress, run_id=run_id)
        if opts.scope and opts.watchlist_id:
            store.set_watchlist_backlog(opts.watchlist_id,
                                        bool(result.stats.get("backlog")))

        notices, held = raise_notices(store, result.findings, run_id,
                                      watchlist_id=opts.watchlist_id)

        stats = dict(result.stats)
        stats["findings"] = len(result.findings)
        stats["notices_pending"] = len(notices)
        # Why the rest did not become notices. A quiet queue after a screen is
        # the intended outcome most nights, and this is how anyone can tell
        # "nothing new" from "something is misconfigured".
        stats["notices_held"] = held
        stats["notes"] = result.notes
        store.finish_run(run_id, status="complete", stats=stats)
        return {"run_id": run_id, "findings": len(result.findings),
                "notices": len(notices)}
    except OutOfTime:
        log.warning("screen %s stopped at its %ss limit", run_id, limit_seconds)
        store.finish_run(run_id, status="interrupted", error=time_limit_note(limit_seconds))
        return {"run_id": run_id, "status": "interrupted"}
    except Exception as exc:
        log.exception("screen %s failed", run_id)
        store.finish_run(run_id, status="failed", error=f"{type(exc).__name__}: {exc}",
                         stats={"traceback": traceback.format_exc()[-2000:]})
        raise
    finally:
        browser.close()
        if not shared:
            store.close()


def raise_notices(store: Store, findings, run_id: str,
                  watchlist_id: str = "") -> tuple[list[str], dict]:
    """Decide which findings become draft notices, under the run's policy —
    its watchlist's, laid over the tenant's.

    Returns the new notice ids and a count of why the others were held back.
    """
    policy = policy_for(store, watchlist_id)
    raised: list[str] = []
    held: dict[str, int] = {}

    for finding in findings:
        finding = for_notice(finding)
        if not finding.signals:
            reason = ("Only flags that stay on the site: the company's people, or the "
                      "outlook for its finances.")
            held[reason] = held.get(reason, 0) + 1
            continue
        decision = decide_notice(
            finding.severity, finding.signals, policy,
            already_notified=store.notified_signal_ids(finding.entity.key()))
        if not decision.raise_notice:
            held[decision.reason] = held.get(decision.reason, 0) + 1
            continue
        notice_id = queue_notice(store, finding, run_id,
                                 signal_ids=decision.signal_ids,
                                 trigger_reason=decision.reason,
                                 setting=setting_note(policy, finding.severity,
                                                      decision.reason, decision.strong))
        store.supersede_pending(finding.entity.key(), by_notice_id=notice_id)
        raised.append(notice_id)
    return raised, held


def for_notice(finding):
    """The finding as a notice may tell it: without the flags that stay on the
    site (policy.SITE_ONLY_CATEGORIES), and rated on what is left."""
    kept = [s for s in finding.signals if not site_only(s)]
    if len(kept) == len(finding.signals):
        return finding
    total, severity = engine.rate([(s.score, s.severity) for s in kept])
    return dataclasses.replace(finding, signals=kept, total_score=total, severity=severity)


def queue_notice(store: Store, finding, run_id: str, *,
                 signal_ids: list[str] | None = None, trigger_reason: str = "",
                 setting: str = "") -> str:
    """Persist a notice in `pending` — nothing is addressed without a human."""
    officer = finding.top_officer()
    return store.create_notice(
        run_id=run_id,
        entity_key=finding.entity.key(),
        entity_name=finding.entity.name,
        severity=finding.severity,
        recipient=officer.email,
        officer_confidence=officer.confidence if officer.is_addressable else "unresolved",
        subject=render_notice.subject_for(finding),
        body_text=render_notice.render_text(finding, run_id=run_id, setting=setting),
        status="pending",
        # Every signal in the finding is recorded as covered, not only the
        # ones that tipped it over: the draft describes all of them, so all of
        # them have been put in front of a reviewer.
        signal_ids=sorted({s.key() for s in finding.signals} | set(signal_ids or [])),
        trigger_reason=trigger_reason,
    )


# ------------------------------------------------------------------- dispatch

class JobQueue:
    """Enqueues screens onto RQ, or onto a thread when Redis is absent."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._queue = None
        # No queue, and a host that would starve a background thread: the
        # screen runs in the request that executes it.
        self._in_request = bool(cfg.screens_in_request and not cfg.redis_url)
        # Screens running as threads in this process, by run id.
        self._threads: dict[str, threading.Thread] = {}
        self._threads_lock = threading.Lock()
        if cfg.redis_url:
            try:
                from redis import Redis
                from rq import Queue

                self._queue = Queue("screens", connection=Redis.from_url(cfg.redis_url),
                                    default_timeout=cfg.job_timeout)
                log.info("job queue: RQ via Redis")
            except Exception as exc:
                # Failing over to threads silently would be worse than loud
                # degradation: jobs would start dying with the web process.
                log.error("REDIS_URL is set but the queue could not be created "
                          "(%s) — falling back to in-process threads", exc)
        else:
            log.info("job queue: in-process threads (no REDIS_URL)")

    @property
    def backend(self) -> str:
        if self._queue is not None:
            return "rq"
        return "request" if self._in_request else "thread"

    def worker_count(self) -> int | None:
        """Workers listening on this queue, or None when it cannot be asked.

        A queue with no worker is the one arrangement that is strictly worse
        than having no queue at all: screens are accepted, they queue, and
        nothing ever runs them — while the service reports a real queue and
        looks healthier than the state it replaced.

        None means the question could not be answered (no queue configured, or
        Redis did not respond) and is deliberately not reported as zero.
        """
        if self._queue is None:
            return None
        try:
            from rq import Worker

            return Worker.count(queue=self._queue)
        except Exception as exc:       # noqa: BLE001 - diagnostics must not raise
            log.debug("could not count workers: %s", exc)
            return None

    def enqueue(self, tenant_id: str, run_id: str, options: dict, *,
                hold_url: str = "", hold_token: str = "") -> None:
        """Start a screen. `hold_url` is this service's own hold endpoint for
        the run; when given, a request is kept open against it for as long as
        the screen is running in this process — see `_hold_open`."""
        if self._queue is not None:
            self._queue.enqueue(run_screen_job, tenant_id, run_id, options,
                                job_id=run_id, job_timeout=self.cfg.job_timeout)
            return
        if self._in_request:
            return              # left queued for POST /v1/screens/{id}/execute
        worker = threading.Thread(
            target=_thread_target, args=(tenant_id, run_id, options),
            name=f"screen-{run_id}", daemon=True)
        with self._threads_lock:
            self._threads = {k: t for k, t in self._threads.items() if t.is_alive()}
            self._threads[run_id] = worker
        worker.start()
        if hold_url:
            threading.Thread(target=_hold_open, args=(hold_url, hold_token, worker.is_alive),
                             name=f"hold-{run_id}", daemon=True).start()

    def is_running(self, run_id: str) -> bool:
        """Whether this process has a thread working on the run right now."""
        with self._threads_lock:
            worker = self._threads.get(run_id)
        return bool(worker and worker.is_alive())


def _thread_target(tenant_id: str, run_id: str, options: dict) -> None:
    try:
        run_screen_job(tenant_id, run_id, options)
    except Exception:
        # Already recorded on the run row by run_screen_job; this keeps a dead
        # thread from printing an unhandled-exception traceback to the log.
        log.debug("threaded screen %s ended in failure", run_id)


# How long one hold request stays open. Under Cloud Run's default request
# timeout of five minutes, with room to spare.
HOLD_SECONDS = 240


def _hold_open(url: str, token: str, still_running) -> None:
    """Keep a request open against this same service while a screen runs.

    A screen runs in a background thread after its request has been answered,
    and a managed host does not count that as work. Cloud Run gives the
    container processor time only while a request is in flight, so the thread
    would be starved to a crawl; Render's free plan, and Cloud Run again, shut
    an instance down once it has gone a few minutes without traffic, so a long
    screen would be cut off. Both treat an open request as work in progress.
    So for as long as the screen runs, the service holds one request open to
    itself: the endpoint simply waits, and this asks again each time it
    returns. It costs one idle connection, and on Cloud Run it means the
    service is billed for the minutes a screen takes and no others.

    Stops with the screen. If the service cannot reach itself, it gives up
    quietly — the screen is then no worse off than before this existed.
    """
    import time

    import requests

    failures = 0
    while still_running():
        started = time.monotonic()
        try:
            requests.get(url, headers={"X-Hold-Token": token}, timeout=HOLD_SECONDS + 30)
            failures = 0
        except requests.RequestException as exc:
            failures += 1
            log.debug("hold request failed (%s)", type(exc).__name__)
            if failures >= 5:
                log.info("could not keep a request open against %s; the screen "
                         "continues without it", url.split("/internal/")[0])
                return
        # An answer that came straight back did not hold anything — a different
        # instance took it, or the address is wrong. Do not spin on it. (A real
        # hold lasts minutes, or ends because the screen did.)
        if time.monotonic() - started < 1 and still_running():
            time.sleep(15)
