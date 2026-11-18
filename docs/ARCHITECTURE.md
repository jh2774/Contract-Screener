# How Contract Screener is built

For whoever looks after this site next. The [README](../README.md) says what it does, which
public records it reads and what each rule means; [VERCEL.md](VERCEL.md) says how to deploy
and run it. This says how the pieces fit, where things live, and how to change them safely.

Every Python module opens with a docstring saying what it is for, and most comments say *why*
something is done the way it is, often naming the failure that taught it. When something
looks roundabout, read the comment above it before simplifying it.

## In one paragraph

A **screen** takes federal contract awards (from USAspending), works out who each contractor
is, reads public records about it (SEC filings, sanctions and export lists, SAM.gov
exclusions, patent liens, its people, its finances, its own web pages) and runs **rules**
over what it read. What a rule finds is a **signal**; a contractor's signals together are a
**finding**, rated low to critical. A finding can draft a **notice** to the contracting
officer on the award, which a person reviews and nothing sends on its own. People keep
**portfolios** of contractors and get **alert emails** when something about them changes.
Everything is a website: a single-page app over an HTTP API, on Vercel, with its data in
Postgres on Supabase.

## The pieces

```
browser ── foci_screen/web/        index.html, app.js (the whole page), styles.css, intro.js
   │
   ▼  JSON over HTTP
foci_screen/api/app.py            every endpoint (FastAPI), one Vercel function
   │        api/auth.py           API keys, tenants          api/limits.py   visitor limits
   │        api/headers.py        security headers           api/schemas.py  request bodies
   ▼
the screening core
   pipeline.py                    one screen, start to finish (Screener.run, _gather)
   connectors/                    one module per outside source; each returns Documents
   risk/engine.py                 the rules: Documents → Signals → a Finding
   risk/catalogue.py              what each rule checks and the regulation it bears on
   people.py, people_sources.py   a contractor's people, and FARA / Offshore Leaks / OpenSanctions
   financials.py                  how likely it is to need money soon
   policy.py                      what a workspace screens for, and what raises a notice
   jobs.py                        running a screen: in a request, a thread or an RQ worker
   │
   ▼
store.py                          every table and query; SQLite locally, Postgres live
```

Around the core: `alerts.py` and `notify/` (alert emails, notices, bounces, consent),
`accounts.py` (sign-in, organisations), `portfolio.py` (portfolio keys), `vehicles.py` and
`fund_managers.py` (investment funds named after a contractor), `scopes.py` (a whole office
watched at once), `screen_times.py` (when scheduled screens run), `syscheck.py` (the system
check), `config.py` (every setting), `cli.py` (`foci-screen …` commands).

**What runs when.** `vercel.json` has Vercel call the site:

* `POST /v1/schedule/watchlists` every half hour: at the screening times it re-screens the
  next watchlist due; at other times it does housekeeping — re-rating findings made under
  earlier rules (`risk/rescore.py`) and, about once a day, loading OpenSanctions' data.
* `GET /v1/schedule/daily` once a day: checks every workspace's alert lists and emails what
  is new.

Both answer only Vercel (it sends `CRON_SECRET`) or the admin key. GitHub Actions runs CI on
every push, and keeps a backup of the daily alert check (`.github/workflows/alerts.yml`).

## A screen, step by step

1. **Asked for.** `POST /v1/screens` records a run as queued. On Vercel nothing runs in the
   background, so the page then calls `POST /v1/screens/{id}/execute`, and the screen runs
   inside that request for up to `FOCI_SCREEN_SECONDS`. Elsewhere it runs on a thread or an
   RQ worker. All three end up in `jobs.run_screen_job`.
2. **Awards and contractors.** `pipeline.Screener.run` reads awards
   (`connectors/usaspending.py`), adds the contracting officer from FPDS, and groups them by
   contractor. A contractor's key is its UEI, upper-cased, or its name when it has none. A
   screen of a company named keeps only the recipients of that name
   (`pipeline.named_recipients`, `aliases.how_named`): USAspending's search also returns
   names that merely contain the letters.
3. **Evidence.** `Screener._gather` asks each source in turn, each wrapped in `step()`, which
   records in the finding's **coverage** whether that source was read, not read and why, or
   only partly read. A failing source never stops the others, and never reads as "nothing
   found".
4. **What changed.** Each document is passed through `Store.observe`, which keeps a snapshot
   and says whether it is new, changed or the same as last time.
5. **Rules.** `risk/engine.py` runs the rules over each document and its change, and
   `build_finding` adds the signals up into a rating, with caps: finance signals alone never
   rate a contractor above medium. At an established company ($1 billion in revenue, or in
   the awards read for it: `Screener._established`) the flags of ordinary business are kept
   at INFO, unrated (`engine.as_established`).
6. **Notices.** `jobs.raise_notices`, guided by `policy.py`, drafts notices for findings
   worth one. They wait on the Notices page for a person.
7. **Alerts.** The daily check (`alerts.py`) emails each alert list what is new for its
   portfolio: findings, Form D and Form ADV changes, funds named after a contractor.

## The data

All of it is in `store.py`: the tables (`SCHEMA`), columns added since (`COLUMN_ADDITIONS`),
indexes (`INDEXES`), and every query, as methods on `Store`. Nothing else writes SQL, except
`dbcopy.py`, which copies a whole database.

**Workspaces.** Each organisation is a workspace, and most tables carry its `tenant_id`; a
`Store` is one workspace's view. Some tables are the site's, not a workspace's: users and
sign-in, SEC filings read (one company's Form D is the same for everyone), mail bounces, job
calls, visitor limits, OpenSanctions' data (`reference_data`).

The tables, by what they hold:

| | |
|---|---|
| The screening record | `runs`, `contracts`, `contract_changes`, `snapshots`, `snapshot_history`, `snapshot_bodies`, `entity_documents`, `findings`, `entity_screens`, `entity_links` (which SEC filer a contractor is) |
| Review | `notices`, `notice_sends`, `notifications`, `dispositions` (a person's verdict on a signal), `rule_settings`, `screening_policy` |
| SEC records and funds | `adv_snapshots`, `adv_changes`, `formd_snapshots`, `formd_changes`, `formd_index`, `edgar_days`, `edgar_entities`, `vehicle_watches`, `person_matches`, `entity_financials` |
| Accounts and email | `organisations`, `users`, `user_sessions`, `account_tokens`, `account_portfolios`, `account_activity`, `alert_subscriptions`, `alert_recipients`, `alert_sent`, `alert_deliveries`, `mail_suppressions`, `portfolio_emails` |
| The site itself | `watchlists`, `scope_index`, `job_calls`, `rate_counts`, `reference_data`, `schema_version` |

**Changing the schema.** Add a table to `SCHEMA`, a column to `COLUMN_ADDITIONS` (never by
editing an existing `CREATE TABLE`: databases already made would not get it), an index to
`INDEXES`. The next start applies it. A fingerprint of all three is kept in `schema_version`;
when it matches, nothing is applied at start-up, which saves every new instance about a
hundred round trips to the database.

**Connections.** One per process: the web app's workspaces share it (`Store.for_tenant`), and
so do screens run inside it. Supabase's pooler allows 15 in all, across every copy of the
site Vercel runs at once; when it is full for a moment, a new connection waits up to about
four seconds before giving up. One per workspace ran it out in November 2026, and pages
failed with HTTP 500.

**Asking about many contractors.** A page that lists contractors uses the batched methods
(`latest_findings`, `latest_severities`, `contract_totals_by_entity`,
`resolve_entity_keys`, `confirmed_cik_by_key`, `vehicle_watches_by_key`): one query for all
of them, not one each. On a hosted database every query is a round trip. `tests/test_speed.py`
holds the portfolio and agency pages to a few statements each.

## Who can do what

* **Visitors** see a public site (`FOCI_PUBLIC=true`): findings, contractors, search. Costly
  work — starting screens, lookups that call outside services — is limited per visitor
  (`api/limits.py`).
* **Accounts** (`accounts.py`) sign in with an email and password and belong to one
  organisation, whose workspace holds their screens, notices, watchlists and alert lists.
  Who a company's people are, and what was found about each, is shown only to accounts;
  flags about people name no one.
* **The admin key** (`FOCI_API_KEYS`) is for deleting, settings, and the system check.
* **Vercel's schedules** send `CRON_SECRET`; `/v1/schedule/*` answers nobody else but the
  admin key.

## Settings

Every setting is read in `config.py`. `syscheck.SETTINGS` lists them all (a test fails if
one is missing), `.env.example` explains them, and [VERCEL.md](VERCEL.md) says which a live
site needs. Secrets live in Vercel's Environment Variables and GitHub's repository secrets,
never in the repository.

## A map of the three big files

Half the code is in three files. Each is divided by banner comments; these are their sections,
in order, so you can search for the heading.

**`foci_screen/api/app.py`** (the endpoints): meta (health, system check, config) · accounts ·
links sent by email · what you have been doing · an account's portfolios · organisation ·
screens · staying awake for a screen · findings · portfolios · whole offices · investment
firms (ADV) · a contractor's own Form D · the company's people · the company's finances ·
investment funds named after a contractor · email alerts · bounce reports · the daily runs
(the scheduled endpoints) · unsubscribing · confirming · type-ahead · search · identity ·
dispositions · policy · documents · watchlists · notices · web (serving the page).

**`foci_screen/store.py`** (the data): the schema, then on `Store`: dialect · plumbing ·
cross-process lock · run record · change detection · documents · findings · findings under
earlier rules · notices · Form ADV · Form D · many contractors at once · the index of Form D
filers · what to match for a contractor · email alerts · accounts · unsubscribing · bounces,
complaints · who agreed to be emailed · screening policy · emailed portfolios · dispositions
· rule settings · entity identity · watchlists · reference data · contracts · whole offices
· search · dashboards.

**`foci_screen/web/app.js`** (the page): helpers · accounts · API client · charts ·
components · views (one `view…` function a page) · investment funds · a contractor's own
Form D · the company's finances · the company's people · portfolio · investment firms ·
email alerts · one firm · screening · system check · watchlists · router · wiring ·
type-ahead · the theme. Pages are addressed by the part after `#`; `ROUTES`, in the router
section, maps each to its view.

These files are large because they grew a feature at a time. Splitting them — app.py into
FastAPI routers by section, app.js into modules by page — would be the next tidy-up worth
doing; the sections above are the natural seams.

## How to make common changes

* **A new source of evidence.** A connector in `connectors/` that returns `Document`s (the
  text must be the source's own, never a summary that names what was searched for). Call it
  from `Screener._gather` inside `step()`, so its coverage is recorded; give its host a
  readable name in `pipeline.SOURCE_NAMES`. Add the rule that reads it.
* **A new rule, or a changed one.** In `risk/engine.py`, with an entry in
  `risk/catalogue.py` (a test checks every rule is catalogued). If findings already stored
  should be re-rated under the change, raise `RULES_VERSION` in `scopes.py`; the scheduler
  then re-rates them a batch at a time.
* **Flags that stay on the site.** Add the category to `policy.SITE_ONLY_CATEGORIES`: it is
  kept out of notices and emails.
* **A new page.** A `view…` function in `app.js` and a line in `ROUTES`; its endpoint in
  `app.py`, in the section it belongs to. The site's security headers forbid inline scripts
  and styles from elsewhere, so keep scripts in `app.js`.
* **A new setting.** In `config.py` (read with `_env`), in `syscheck.SETTINGS`, and in
  `.env.example`.

## Testing and shipping

* `python -m ruff check foci_screen tests tools` and `pytest` before every commit. The suite
  (about 1,300 tests, 5–9 minutes) never reaches the internet: sources are stood in for, and
  `tests/conftest.py` switches off the daily OpenSanctions download.
* CI (`.github/workflows/ci.yml`) runs the tests, the Postgres-only tests against a real
  Postgres (`tests/test_postgres_live.py`), and builds both Docker images.
* A push to `main` is deployed by Vercel. `/health` names the commit that is live
  (`revision`).

## Running it

* **`/health`** says whether the database, keys and scheduled jobs are working, with a
  `warnings` list the page shows as a banner. Look here first when something seems wrong.
* **The system check** (`#/system`, admin key) tries each outside service for real.
* **Vercel → the project → Logs** has every request and error; the Hobby plan keeps an hour.
* Limits to know: Vercel stops a request at 300 seconds (a screen gets 240); Supabase's
  pooler allows 15 connections; Resend's free plan sends 100 emails a day.

## Things this site is careful about

Keep these when changing it:

* **Readers are not specialists.** Every flag, email and page says what something means in
  plain words.
* **Not read is never "nothing found".** A source that failed or was skipped is named in the
  coverage, and a screen that could not read everything does not retire earlier flags.
* **Nothing is sent to a contracting officer on its own.** Notices are drafted and reviewed.
* **Alert emails go only to people who agreed** (double opt-in, `consent.py`), and stop for
  addresses that bounce.
* **People are not named in flags or emails.** Names are for signed-in accounts.
* **Polite to the sources.** An identifying User-Agent (`FOCI_USER_AGENT`), rate limits, and
  `robots.txt` honoured for company websites.
