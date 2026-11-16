# Deploying Contract Screener on Vercel, with Supabase

The website runs on **Vercel** as one Python function, at **contractscreener.com**. Its
database is **Supabase** Postgres, connected to the Vercel project, and alert emails go out
through **Resend**. Anyone with the address can use the site without a key.

About 30 minutes. Everything is done in a browser: vercel.com, supabase.com (through
Vercel), resend.com and github.com.

## What you need

* A **Vercel** account (Hobby, free). Sign in with GitHub so Vercel can see the repository.
* Access to the GitHub repository `jh2774/MajBD-AFRL-LegalPressScreenerV1`, with the latest
  code pushed.
* The domain **contractscreener.com**, and access to wherever its DNS is managed (Vercel, if
  the domain was bought there or its nameservers point to Vercel; otherwise the registrar).
* Two values you make up now and keep somewhere safe:
  * an **admin key**: a long random string, say 40 letters and digits from a password
    manager's generator. Nobody needs it to use the site. It is for the few things kept for
    whoever looks after it (see "Who can do what");
  * a **contact line for the SEC**, which refuses requests without one:
    `Contract Screener (your.name@your-organisation.com)`.

## 1. Create the Vercel project

1. vercel.com → **Add New…** → **Project** → find `MajBD-AFRL-LegalPressScreenerV1` →
   **Import**.
2. Leave **Framework Preset** as Vercel detects it (FastAPI) and the root directory as `./`.
3. Open **Environment Variables** and add:

   | Name | Value |
   |---|---|
   | `FOCI_PUBLIC` | `true` — the site needs no key |
   | `FOCI_API_KEYS` | `default:` followed by your admin key — for example `default:k3J9…` |
   | `FOCI_USER_AGENT` | your SEC contact line |

4. **Deploy.** The build takes a minute or two.

**You should see** the build succeed. The site works at this point, but has no database yet:
every page shows a banner saying the database "will not survive a restart". That is
expected, and the next step fixes it.

If the build fails with *No FastAPI entrypoint found*, the code Vercel built is older than
this guide. Push the latest commit from GitHub Desktop; Vercel builds again on its own.

**Already have the project?** Add `FOCI_PUBLIC` = `true`, keep `FOCI_API_KEYS` as it is (its
key becomes the admin key), and redeploy: **Deployments** → the newest one → **⋯** →
**Redeploy**.

## 2. Connect Supabase

1. In the Vercel project → **Storage** → **Create Database** (or **Browse Marketplace**) →
   **Supabase** → **Continue**.
2. Choose the **Free** plan. Choose the region **East US (North Virginia)**, which is next to
   where Vercel runs the site (Washington, D.C.). Give it a name, such as `foci-screener`.
   **Create**.
3. When asked which environments to connect, keep **Production** (Preview and Development
   too, if offered) and leave any **custom prefix** empty. **Connect**.

Vercel adds the database's settings to the project for you: `POSTGRES_URL`,
`POSTGRES_URL_NON_POOLING` and others. You don't need to copy or edit any of them; the site
works out which to use.

4. Redeploy so the site picks them up.

## 3. The address: contractscreener.com

Vercel → the project → **Settings** → **Domains**. `contractscreener.com` should be listed
with a **Valid Configuration** tick. If `www.contractscreener.com` is there too, set one to
redirect to the other; either way round works.

Nothing else to set: links in emails use the project's production domain, which Vercel tells
the site, so they point at `https://contractscreener.com`. If they ever point somewhere else
(a `.vercel.app` address, say), add `FOCI_PUBLIC_URL` = `https://contractscreener.com` and
redeploy.

## 4. Check it

Open **https://contractscreener.com**. No key is needed.

1. Click **Admin key** at the top right, paste your admin key — the part *after*
   `default:` — and press **Save**. The button then reads **Admin key ✓**; if it reads **Key
   not accepted**, the site does not know that key (check it against `FOCI_API_KEYS`). Only
   you need do this, on your own computer.
2. Open **System check** (the link at the bottom of every page). Every line should say
   **working** or **note**. In particular:
   * **Database** should read *Postgres database postgres at aws-…pooler.supabase.com, tables
     in schema foci. A row was written, read back and removed.*
   * the **SEC**, **IAPD**, **USAspending** and **FPDS** lines show Vercel can reach them, and
     that the SEC accepts your contact line.
   * **Screens** is a note about the time limit (below).
   * **Email alerts** says no mail service is connected yet. The next step connects one.

   A line that says **not working** says what failed and how to fix it.
3. The banner about the database is gone.
4. In a private browser window, which holds no key, the site opens and works the same, with
   **Admin key** at the top right.

## 5. Email through Resend

Until a mail service is connected, every alert is written and shown on the Portfolio page
exactly as it would be sent, and nothing leaves.

### Verify the domain (about 10 minutes, then a wait)

1. Sign up at [resend.com](https://resend.com) (free: 100 emails a day, 3,000 a month).
2. **Domains** → **Add Domain** → `contractscreener.com`. Choose the region nearest the site
   (**North Virginia (us-east-1)**).
3. Resend lists DNS records to add: an **MX** and a **TXT** record named `send` (for bounces)
   and a **TXT** record named `resend._domainkey` (the signature). Then:
   * **If the domain's DNS is in Vercel:** press **Auto Configure**, sign in to Vercel when
     asked and allow it. Resend adds the records itself.
   * **Otherwise:** add the three records where the domain's DNS is managed, copying each
     value from Resend exactly. Where the form asks for a name, enter only `send` or
     `resend._domainkey`, without `.contractscreener.com` after it. Then **Verify DNS
     Records** in Resend.

   It usually verifies within minutes, and can take a few hours. The domain shows
   **Verified** when it is done.

### Give the site a key

1. Resend → **API Keys** → **Create API Key**. Name it `contractscreener`, permission
   **Sending access**, domain `contractscreener.com`. Copy it; it is shown once.
2. Vercel → **Settings** → **Environment Variables**, add:

   | Name | Value |
   |---|---|
   | `RESEND_API_KEY` | the key from Resend. Only ever here — never in the repository |
   | `ALERTS_FROM` | `alerts@contractscreener.com` |
   | `ALERTS_REPLY_TO` | optional: an address you read. Without it, replies go to `alerts@contractscreener.com`, where nobody reads them |

3. Redeploy.

### Check it

* **System check** → **Email alerts** reads *Sending is on … from alerts@contractscreener.com
  through Resend.*
* On the **Portfolio** page, start an alert list with your own address. An email arrives
  asking you to confirm (check spam the first time). Confirm it, then press **Send a test
  email**.

### Hear about bounces (recommended, five minutes)

Without this, an address that does not exist goes on being sent every alert, and the site
never knows. With it, Resend tells the site, which stops mailing that address and shows it
on the Portfolio page under **Not being emailed**.

1. Resend → **Webhooks** → **Add endpoint**. URL:
   `https://contractscreener.com/hooks/mail/resend`. Events: `email.bounced` and
   `email.complained`.
2. Copy the endpoint's **signing secret** (it starts `whsec_`). In Vercel → **Environment
   Variables**, add `RESEND_WEBHOOK_SECRET` = that secret, and redeploy.

`https://contractscreener.com/health` then shows `"bounce_reports": "resend"`. DEPLOY.md,
"Hearing about bounces", says what happens to a reported address.

**To read alerts yourself first**, also set `FOCI_EMAIL_REDIRECT_TO` to your own address:
every email, including the requests to confirm, then comes to you alone, with the intended
recipients named in the subject line. Remove it when you are happy with them. To stop
sending without disconnecting anything, set `ALERTS_SEND` to `false`.

## 6. The daily alert check

Email alerts are checked whenever someone opens the Portfolio page and the last check was most
of a day ago. For days nobody does, a GitHub workflow in the repository asks the site once a
day.

GitHub → the repository → **Settings** → **Secrets and variables** → **Actions** →
**Variables** tab → `FOCI_SITE_URL` → `https://contractscreener.com` (no slash at the end).
Create it if it is not there; change it if it points anywhere else.

The secret `FOCI_ALERTS_KEY`: once `CRON_SECRET` is set on the site (below), set this to the
same value, so the workflows still get in. Until then it is not needed. Without it, once
`CRON_SECRET` is set, **Daily alerts** is turned away: the run says so and stops, without
failing, and the site's own Vercel schedule still runs the daily check.

To try it: **Actions** → **Daily alerts** → **Run workflow**.

**Scheduled screens** re-screen each active watchlist on the Watchlists page, one at a time,
at the site's **screening times**: midnight and noon Eastern unless you say otherwise.
`vercel.json` has Vercel ask the site every half hour (its **Schedules**, the
`scheduled-screens` schedule; nothing to set up, and well inside the free plan's 5,000 runs a
month). Outside the screening times the site answers "not a screening time" and nothing runs.
A call that comes late still screens, for up to four hours after a time, so a slow or missed
call costs hours, not a day. Each watchlist is screened once a day, at the first screening
time it is due; a whole office still catching up uses a share of its daily runs at each one.
Change the times with `FOCI_SCREEN_TIMES` in Vercel (for example `08:00,12:00,16:00`, or
`any` for no restriction) and the time zone with `FOCI_TIMEZONE` (`America/New_York`,
`America/Chicago`, `America/Denver`, `America/Los_Angeles`).

To see it run: Vercel → the project → **Schedules** → `scheduled-screens`, which lists its
runs and has **Run Schedule** to try it. The GitHub workflow **Scheduled screens** no longer
runs by itself — GitHub ran it late and then stopped running it, and in a private repository
each run spends Actions minutes — but **Run workflow** on it still screens everything that is
due in one go.

**A first screen runs at once; screening again is the routine's.** The first time a firm is
screened here — or an agency, or a watchlist's first run, or a new **Watch every contractor**
— it starts straight away, whoever asks. Screening something again, outside the screening
times, waits for the next one (its page says when), except for an **admin**: whoever holds
the admin key, or is signed in to an account in the site's own workspace or one you invited
them to. An admin's **Run now** or **Screen** starts at once, at any time.
Nothing on Vercel runs in the background, so without it a watchlist runs only when someone
presses **Run now**. Each screen stops after four minutes and keeps what it finished.

**The backup: Vercel's own daily check.** `vercel.json` also has Vercel ask the site for the
same check once a day, at 15:00 UTC (its `daily-alerts` schedule), so alerts go out on a day
the GitHub workflow does not run (GitHub pauses the schedules of a repository with no commits
for 60 days, and can run them late). It needs nothing set up. Nobody gets the same thing
twice: a workspace checked in the last 12 hours, by either job or by someone opening the
Portfolio page, is skipped, and an alert never repeats something it has sent — a second check
only ever finds what is new since.

**Lock the schedules to Vercel: add `CRON_SECRET`.** In Vercel → **Settings** →
**Environment Variables**, add `CRON_SECRET`, any long random string, and redeploy. Vercel
sends it with every scheduled call by itself. Without it anyone on the internet can ask the
site to run the next screen or alerts check, over and over; with it, `/v1/schedule/*` answers
only Vercel and the admin key. Then set the GitHub secret `FOCI_ALERTS_KEY` (step 6, above) to
the same value, so the GitHub workflows still get in. To see that the schedules ran: Vercel →
the project → **Schedules**, or the logs for `/v1/schedule/watchlists` and
`/v1/schedule/daily`.

**Visitors without an account** can start 6 screens an hour and 20 a day from one
connection, and 200 a day between all of them; and make 300 lookups an hour (search
suggestions, funds named after a contractor). Signed-in accounts and the admin key are not
limited. Past the limit the site says so and suggests signing in or creating an account. The
counts are kept by a hash of the visitor's address, never the address (`api/limits.py`).

## 7. Sending notices

A notice is the email the screen drafts to the contracting officer on an award. It goes
nowhere until someone approves it on the **Notices** page. Approving then sends it to whoever
you pick: **the contracting officer**, **an address you choose** (your own, to read it first or
forward it yourself), **both**, or **nobody yet**. An approved notice has a **Send…** button for
later; one already sent has **Send a copy…**. A notice reaches the officer once at most.

On this site notices go through Resend, from `ALERTS_FROM`. (Gmail, the original route, needs
a sign-in saved on disk, which Vercel does not keep.)

* **Copies to an address you choose** work as soon as Resend is connected (step 5).
* **Sending to contracting officers** is switched off until you add `NOTICES_SEND` = `true`
  in Vercel and redeploy. There are no drafts here, so this is the deliberate step that
  lets an approval reach an officer.
* **Set `ALERTS_REPLY_TO`** to an address you read before sending one to an officer, or
  their reply goes to `alerts@contractscreener.com`, where nobody reads it.
* `FOCI_EMAIL_REDIRECT_TO` sends every notice to that one address instead, the intended
  officer named in the subject, as it does for alerts. A good way to try it first.

Every send is listed on the notice: where it went, when, and who sent it.

## 8. Accounts and signing in (recommended)

The admin key works, but it is one shared secret: pasted into each browser, impossible to take
back from one person without changing it for everyone, and recorded on every approval as
`api-key:default`, which names nobody. Accounts fix that: each person signs in with their
email address and a password. Visitors still need nothing.

Every account belongs to one **organisation**, and the organisation owns a **workspace** — its
screens, notices, watchlists, settings and alert lists. The site's own workspace, everything
screened on contractscreener.com so far, is called `default`.

**Make the account that owns the site's workspace** (about two minutes):

1. On contractscreener.com, click **Admin key** at the top right and enter the admin key —
   the part *after* `default:`. This is what makes the account the site's own rather than a
   stranger's.
2. Click **Sign in**, then **Create an account** at the bottom of the box. It says the account
   will join this site's own workspace. Enter your address, a password of at least 10
   characters, and the organisation's name (for example `Concord`). **Create account**.
3. You are signed in, as the owner of the `default` workspace. Everything the admin key could
   do, you can now do under your own name.
4. **Invite colleagues** from **Organisation and people** (in the account box, or
   `#/organisation`). Each gets an email with a link to choose a password, and joins the same
   workspace. An owner can invite another owner.

**Anyone may create an account.** On a public site (`FOCI_PUBLIC`) **Sign in** → **Create an
account** needs only an address and a password. The account gets a **new, empty workspace of
its own**, not the site's, with everything the site does: screens, portfolios, notices,
watchlists, screening settings and email alerts. Nobody else sees what is in it. For your own
colleagues, use invitations instead, so they share the site's workspace.

What such an account has the site *email* is held to people who asked for it, because the
site's name is on every email and it does not know them:

* an address it puts on an alert list is asked to confirm first, as a visitor's is — except the
  account's own, once confirmed;
* portfolios, copies of notices and invitations go only from a confirmed address, and
  portfolios and copies only to the account's own organisation;
* a notice never goes from this site to a contracting officer for it: the person sends
  themselves a copy and forwards it from their own mailbox;
* the site takes at most 50 new accounts a day, an organisation sends at most 10 invitations a
  day, and an address is sent at most 3 confirmation links a day — so sign-ups cannot use up the
  day's email (Resend's free plan allows 100).

`FOCI_SIGNUP` in Vercel changes who may sign up: `closed` stops sign-ups (people then join by
invitation, and the form asks for the admin key to make the site's owner); a list such as
`@concordgroup.com` (addresses or domains, separated by commas) allows only those; unset or
`open`, anyone.

**What an account gives you**

* **A dashboard of your own work.** Signed in, the Overview is what you have searched for,
  the contractors you opened and the screens you started, with your open portfolio — not
  everything ever screened, which is folded away under **Show everything screened**. Only
  you see the list, and **Clear it** forgets it. Signed out, the Overview explains the site
  and how to begin. The search box offers your recent searches when you click into it.
* **Emails greet you by name.** "Your name" (when you sign up, or in the account box) makes
  the site's emails open "Hello Jordan,". Without one, the name comes from an address like
  jordan.smith@…, or the email opens "Hello,". First names, not Mr or Ms: a title would have
  to be guessed. Notices to contracting officers keep "Dear Jordan Smith,".
* **Your portfolios follow you.** They are kept on the account and open on any computer you
  sign in from. Keep as many as you like — one per client, say: **Your portfolios** on the
  Portfolio page lists them, and **Open**s, **Remove**s or **Start another**. A portfolio
  someone emails you is added to the list when you open its link. Each one's alert list follows
  it: add a company on your laptop and that list watches it too, without its history being
  sent as news. **Close this portfolio** puts it away without deleting it.
* **Email a portfolio** from the Portfolio page, to yourself or up to 10 colleagues: the
  companies, the latest severity of each, a link that opens it on the site, and its key. To
  anyone else it says it came from you, and replies go to you. Up to 25 addresses a day.
* **Your name on decisions.** Notices you approve, reject and send are recorded under your
  address.
* **Forgot password?** emails a reset link; confirmation, reset and invitation emails go to
  the person themselves, never through `FOCI_EMAIL_REDIRECT_TO`.

The admin key keeps working alongside accounts, as a way in. The daily workflows need no
key: they ask the site to check each workspace's alert lists and watchlists in turn, its own and
every account's.

## Who can do what

The site is open: anyone who has the address can see everything on it — every screen,
contractor, portfolio and alert list — and use it.

**Without a key**, anyone can search, screen agencies and contractors, build portfolios,
pick a contractor's SEC record, look up its funds, mark findings, create, run, pause and resume
watchlists and set their own policies, read notices, and start or add to an alert list.

**Signed in to the site's workspace** (section 8), **or with the admin key**, only:

* deleting a screen or an alert list;
* changing the screening rules or the site-wide screening policy;
* approving, rejecting and sending a notice;
* the **System check** page, which writes to the database and calls six outside services
  each time it is opened;
* seeing alert-list addresses, and where notices were sent, in full; taking an address off a
  list; "Mail again" for a bounced address.

An account in a workspace of its own (anyone who signs up) can do all of this in its own
workspace, and nothing in the site's — with what it emails held to people who asked for it
(section 8).

**Email addresses are protected.** Visitors see the addresses on a list masked
(`j•••@agency.gov`). An address a visitor adds is sent one email asking it to confirm, and
nothing else until it does; an address you add while holding the admin key is trusted
without asking. Every alert ends with a link that unsubscribes that one address, which mail
programs also show as an **Unsubscribe** button, and the page it opens has an undo. Someone
who unsubscribes is not put back by anyone else, admin included: the Portfolio page names
who left, and a save that adds them again is declined by name. They rejoin from their own
link.

**Limits that keep a visitor from running up the email or the SEC's patience:** each
address is asked to confirm at most once a day, and the whole site sends at most 40 such
requests a day (Resend's free plan allows 100 emails a day in all). Without the admin key,
**Check now** waits 10 minutes after the last check, and **Send a test email** 10 minutes
after the last test to the same list.

To close the site again, remove `FOCI_PUBLIC` and redeploy: every page then needs a key from
`FOCI_API_KEYS`, entered with **API key** at the top right.

## What the alert emails look like

Each email lists its flags first, most serious first, one line each, then sets each out in
the same order every time — a **summary**, the **action items**, then the **details**:

```
[HIGH] FLAG 1: MOMENTUS SPACE LLC — 8-K Item 3.02: Unregistered Sales of Equity Securities, and 3 more findings: IP pledged as collateral, 8-K filings, IP transfer or distress (SEC EDGAR)
     Summary:
       • 4 findings: 2 medium, 2 low.
       • What changed: this is the first screen of this contractor, so everything below is what it found.
       • 10 awards looked at, $11.6M in all, from Department of the Air Force, Missile Defense Agency, …
       • SEC filings read: those of Momentus Inc., its parent, which names Momentus Space in its 8-K filed 2021-08-18.
     Action items:
       • Confirm the contractor's current ownership chain in SAM.gov …
       • Confirm that Government data and software rights asserted under the award survive any security interest …
     Details:
       • [MEDIUM] IP security agreement found in an exhibit (EX-10.3) to a Form 8-K filed 2025-09-29
         Found: "… the recordation of said Intellectual Property Security Agreement …"
         What changed: Text added to this document since it was last read on …   (on later screens)
         Why it counts: …
         Document: … https://www.sec.gov/…
       Not fully checked:
         • USPTO patent liens: not checked: the site has no USPTO key or imported patent dataset
       Open the contractor in Contract Screener: https://contractscreener.com/#/entity/…
```

The summary says **what changed**: on a contractor's first screen, that everything is what it
found; after that, which findings are new since the last screen. Under each finding, "What
changed" says how: text added to a document since it was last read (and when), a document
first seen, or an award record moving ("On award FA…, the country of incorporation was "USA"
and is now "CHN""). A change to a Form ADV or Form D says what changed in its own line.

The rating is the screen's own, CRITICAL to LOW. A change to a filing that the screen does not
rate itself (a new Form ADV fund, a Form D) is rated from how much it matters for foreign
ownership; one of little weight, such as "filed an updated Form ADV", is an **UPDATE**, marked
INFO. **Only HIGH and CRITICAL items are emailed**; the rest stay on the site, on the
contractor's or firm's page. "Not fully checked" lists every source that could not be read for that contractor, so a
clean result is never confused with an unread one; the contractor's page has the same list.

A contractor whose awards go to a subsidiary is screened on its parent's SEC filings when the
award record names a parent that is a registrant, or when a registrant with the same
distinctive name ("Momentus Inc." for "Momentus Space LLC") names the subsidiary in its own
filings; the summary says whose filings were read. The subsidiary's name has to say more than
the registrant's own: "Aeternum Health, Inc." names "Aeternum" in every filing it makes, which
makes it no parent of "Aeternum, LLC". A contractor's finances are shown only while it is still
tied to the registrant they were read from.

## Watching a whole office or agency (AFWERX, AFRL)

To have alerts on every company an office contracts with, set up in one go: type **AFWERX**
(or **AFRL**, an office code such as **FA8650**, or open an agency's page) in the search box,
choose it, give the addresses to email, and press **Watch every contractor**. That one press:

1. **reads the office's awards** for the period chosen (12 months by default) — every contract
   and other transaction, whoever won it. An office comes from FPDS, the federal procurement
   record, because USAspending cannot narrow below the Department of the Air Force; an agency
   comes from USAspending (its 2,000 largest awards);
2. **screens each contractor in turn**, as many each run as fit in its time — dozens —
   those never screened first, then each again every month;
3. **keeps a portfolio that is the office**: new contractors join it as their awards appear.
   Signed in, it is saved to your account; it lists the flagged contractors first, 100 a page;
4. **sets up an email alert list** on it. An address is asked to confirm first, unless it is
   your own confirmed one. Alerts go out when any of the contractors is flagged.

AFWERX is its two contracting offices, FA8649 (the Air Force SBIR/STTR office) and FA2280
(AFRL/RGKA). AFRL is every office whose FPDS name says AFRL.

**It takes days, not minutes.** AFWERX awards to well over a thousand companies a year, and a
contractor's screen reads several registries. The watch runs with **Scheduled screens** at
each screening time (section 6) and, while it has work left, again every few minutes after
each run, up to **12 runs a day** shared across the screening times — each up to 4 minutes on
Vercel, screening contractors until its time is nearly spent (at most 100). Its first run
starts as soon as it is set up; after that the screening times carry it on. Change the number
with `FOCI_SCOPE_RUNS_PER_DAY` in Vercel. Every run counts towards Vercel's free-plan hours,
so keep it modest there. The portfolio shows how far it has got.

**When the screening rules change, everything is screened again.** On 5 November 2026 the
rules changed in ways that alter results — foreign funding read as FPDS codes it, sanctions and
export lists matched on distinctive names, all twelve U.S. lists rather than Treasury's alone —
and again on 8 November (loan-agreement boilerplate weighed as such, borrowing not taken for
pledged IP), so every contractor screened under the earlier rules is due again, at the
screening times or with **Screen all … now**. Each screen records the version of the rules it
ran under (`RULES_VERSION` in `foci_screen/scopes.py`), so screens the old code runs before a
new version is deployed are redone too. A re-screen does not re-raise a notice someone has
already approved or rejected: the same rule on the same unchanged document counts as covered,
whichever passage of it is quoted.

**An admin can screen all of it now.** With the admin key saved in the browser (the button at
the top right reads **Admin key ✓**), or signed in to the site's own workspace, the office's
page and its portfolio show **Screen all … now**. It runs one batch after another, each up to
4 minutes, until every contractor is screened, saying how many are done after each, and
**Stop** ends it after the batch in hand. It runs from your open tab, so keep the page open;
closing it stops after the batch in hand, and the screening times carry on from there. These
runs do not use up the 12 a day, but they do count towards Vercel's hours: several hundred
contractors take an hour or so.

DoD publishes its contract actions about **90 days late**, so the four most recent months are
read again each week as they fill in.

## Starting from an empty database

Nothing comes across from the old site. Screen the agencies or contractors you need from the
**Screening** page. A **portfolio key** file saved from the old site still works: paste it on
the Portfolio page and the companies come back. Their history on the old site does not, and
an email alert list has to be set up again.

## Limits of the free plans

**Vercel Hobby**

* **A screen stops after 4 minutes** and keeps what it finished. Vercel ends any request at 5
  minutes on this plan, and a screen runs inside the request the page sends to start it. Up to
  about 15 contractors usually fit; screen more in several goes.
* **Keep the page open while a screen runs.** Moving to another page of the site is fine.
  Closing or reloading the tab ends the screen; what it finished is kept, and it is marked
  *interrupted* a few minutes later.
* **An alert check** also has 5 minutes. If a big one is cut off, the next check carries on
  from where it got to, because everything it reads is saved as it goes.
* Vercel's terms limit Hobby to personal, non-commercial use. Commercial use needs Pro
  ($20/month per developer), which also allows screens of up to about 13 minutes: set
  `FOCI_SCREEN_SECONDS` to `770` and `maxDuration` in `vercel.json` to `800`.

**Supabase Free**

* **500 MB of database.** Enough for a long time at this tool's size; the Supabase dashboard
  shows how much is used.
* **Paused after a week without activity.** The daily check should keep it active. If it
  ever pauses, the site shows database errors: open the project on supabase.com and choose
  **Restore**.
* **No automatic backups** on the free plan.

**Resend Free**

* **100 emails a day, 3,000 a month**, counting each recipient's copy and each request to
  confirm. An alert list of 10 people uses 10. If the day's allowance runs out part-way
  through an alert, the Portfolio page lists it as *sent to some* and names who it missed;
  an alert nobody received is tried again on the next check.

## Optional

* **Other keys** you may have — `SAM_API_KEY`, `USPTO_API_KEY` — go in Vercel's
  Environment Variables too.
* **Nothing to set for the people checks.** FARA, ICIJ's Offshore Leaks and OpenSanctions
  need no key. OpenSanctions' data comes from its bulk files (free for non-commercial use):
  about once a day, a call of the screening schedule that has nothing to screen reads them
  (about 1.3 GB, streamed, a minute or two) and keeps the few hundred thousand people that
  matter in the database, table `reference_data`. Until the first such call after a deploy,
  screens say OpenSanctions was not checked. `FOCI_OPENSANCTIONS=off` stops the daily load
  (that check is then left out, and screens say so).
* **Supabase's Data API.** This site does not use it, and keeps its tables in a schema the
  Data API does not publish (`foci`). To switch the Data API off altogether: in Supabase,
  open the project → **Integrations** → **Data API** → turn **Enable Data API** off.
* **Seeing the tables in Supabase.** Table Editor → change the schema at the top from
  `public` to `foci`.

## If something goes wrong

* **Logs:** Vercel → the project → **Logs**.
* **The database line in System check is not working:**
  * *password authentication failed*: the database password was changed in Supabase.
    Disconnect and reconnect the store in Vercel → **Storage**, then redeploy.
  * *Max client connections reached*: too many copies of the site are holding connections at
    once. It clears by itself within minutes.
* **A banner says "Scheduled jobs: … has not called this site", or "… last called this site
  at …, before the 12:00 pm screening time":** the site records every call from its
  schedules and says so when a screening time passes with none (or, for alerts, when a day
  does). For screens, open Vercel → the project → **Schedules** → `scheduled-screens`: its
  runs say whether Vercel called and what the site answered; **Run Schedule** tries it now.
  A schedule that is missing was not deployed (check `vercel.json` and the latest
  deployment), and one shown as disabled can be enabled there. For the daily alerts, also
  open the repository's **Actions** tab: each failed request in the **Daily alerts**
  workflow prints the site's answer — *HTTP 000* is no answer at all; *HTTP 403* with a
  page of HTML is a firewall (Vercel's bot protection, the project's **Firewall** settings,
  challenging GitHub's machines); *HTTP 401* a missing or wrong key; *HTTP 5xx* the site
  itself, whose **Logs** say why. Until it is fixed, an admin can still screen a watchlist
  from the site.
* **Every page says the API is closed (503):** neither `FOCI_PUBLIC` nor `FOCI_API_KEYS` is
  set. Add `FOCI_PUBLIC` = `true` and redeploy.
* **"This needs an admin key, and this site has none":** `FOCI_API_KEYS` is not set. Add it
  (step 1) and redeploy.
* **Email:** the line under the Portfolio page's buttons, and **Recent alerts**, give Resend's
  own reason. A reason about the domain means step 5's verification is not finished, or
  `ALERTS_FROM` is not an address at `contractscreener.com`; one about the API key means
  `RESEND_API_KEY` was mistyped or the key was deleted in Resend.
* **A request to confirm never arrived:** check spam. A list's addresses still waiting are
  marked *asked to confirm* on the Portfolio page; saving the list again the next day asks
  any that were never sent one.

## How the site handles Vercel and Supabase

These are already in the code; this section explains what you will see.

* **Which database address.** Supabase offers a direct address, which only works over IPv6,
  and a pooled one in two modes. Vercel cannot reach IPv6. The pooler's *transaction* mode
  would break three things this site relies on: the lock that stops two alert checks running
  at once, prepared statements, and the schema setting. So the site uses the pooler's
  **session mode** (port 5432), whichever of Supabase's addresses it was given. An address
  set by hand as `DATABASE_URL` takes precedence and gets the same correction.
* **One database connection per instance.** Session mode allows 15 connections in all
  (Supabase → Database → Connection pooling, "Pool Size"), and Vercel may run several
  copies of the site at once. Each copy keeps one connection for every workspace and every
  screen it runs; when the pool is full for a moment, it waits up to about four seconds for
  a connection instead of failing. A site with many visitors at once can raise the pool size
  there.
* **Its own schema.** On Supabase every table goes in the schema `foci` rather than `public`,
  so Supabase's Data API does not publish them. `FOCI_DB_SCHEMA` chooses another; an empty
  value means `public`.
* **Screens inside requests.** Vercel gives a function no processor time once its response
  is sent, so a screen cannot run in the background. The page that starts a screen sends a
  second request that runs it, and the screen's own page shows its progress meanwhile.
  `FOCI_SCREEN_SECONDS` sets the limit (240 by default on Vercel).
* **Files** go to `/tmp`, the only place a Vercel function may write; nothing is written
  beside the code.
* **Links in emails** use `VERCEL_PROJECT_PRODUCTION_URL`, which Vercel sets to the
  project's production domain, unless `FOCI_PUBLIC_URL` says otherwise.
* **System check** names the commit Vercel built, so you can see which version is live.
