/* foci-screen web client.
 *
 * No framework and no CDN, deliberately. This ships inside the API image and
 * may run on networks that block outside origins; a build step and a remote
 * script tag would both be liabilities. The interactivity here is modest
 * enough that vanilla DOM is not a hardship.
 *
 * Everything from the API is escaped on the way into the DOM. Award
 * descriptions and company names are third-party text — government data is not
 * the same thing as trusted data.
 */
"use strict";

const SEVERITIES = ["critical", "high", "medium", "low", "info"];
const CATEGORY_LABEL = {
  FOCI: "Foreign ownership / control",
  IP_COLLATERAL: "IP pledged as collateral",
  IP_TRANSFER: "IP transfer / distress",
  SANCTIONS: "Sanctions screening",
  STRUCTURE: "Corporate structure",
};

const view = document.getElementById("view");
const keyDialog = document.getElementById("key-dialog");

/* ----------------------------------------------------------------- helpers */

const esc = (v) =>
  String(v ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

// A notice's text as the email shows it (notify/render.py notice_html): the
// flag headings, the labels under them and the section headings in bold, the
// links live. Made from the text, so a reviewer's edits keep the layout.
const NOTICE_LABELS = ["Why flagged:", "Details:", "Reference:", "Basis:"];
const noticeLink = (escaped) =>
  escaped.replace(/https?:\/\/(?:(?!&quot;|&#39;|&lt;|&gt;)[^\s<>"'])+/g, (url) => {
    const clean = url.replace(/[.,;)]+$/, "");
    return `<a href="${clean}" target="_blank" rel="noopener">${clean}</a>`
      + url.slice(clean.length);
  });
const NOTICE_FIELDS = ["Why flagged:", "Details:", "Source text:", "Reference:", "Basis:"];
// The text's own wrapping undone first (render.py unwrap): a line the text
// wrapped ends in a space and runs on into the next. Then each line is its
// own block, indented as written, and a line that wraps hangs under its own
// column: a value under its label, a flag's title after its number. In the
// page's monospace font a character is 1ch, so the spaces in the text and the
// indent agree.
function unwrapNotice(text) {
  const out = [];
  let joining = false;
  for (const line of String(text ?? "").replace(/\r\n/g, "\n").split("\n")) {
    if (joining && line.trim()) out[out.length - 1] = out[out.length - 1].trimEnd() + " " + line.trim();
    else out.push(line);
    joining = Boolean(line.trim()) && line.endsWith(" ");
  }
  return out;
}

function noticeBodyHtml(text) {
  return unwrapNotice(text).map((raw) => {
    const lead = raw.length - raw.trimStart().length;
    const line = raw.trimStart();
    const block = (html, hang = 0) =>
      `<div style="padding-left:${lead + hang}ch;text-indent:-${hang}ch">${html || " "}</div>`;
    const flag = line.match(/^(\d+\. )(\[[A-Z]+\] .+)$/);
    if (flag) return block(`<strong>${esc(flag[1])}${noticeLink(esc(flag[2]))}</strong>`,
                           flag[1].length);
    const field = NOTICE_FIELDS.find((f) => line.startsWith(f));
    if (field && lead === 5) {
      const rest = line.slice(field.length).trimStart();
      const name = NOTICE_LABELS.includes(field) ? `<strong>${esc(field)}</strong>` : esc(field);
      return block(name + " ".repeat(Math.max(1, 13 - field.length)) + noticeLink(esc(rest)), 13);
    }
    if (raw.includes(" ") && /^[A-Z][A-Z0-9 ,/&'-]*[A-Z](?:\s+\(.*\))?$/.test(raw)) {
      return block(`<strong>${esc(line)}</strong>`);
    }
    const mark = line.match(/^[-*•] +/);
    return block(noticeLink(esc(line)), mark ? mark[0].length : 0);
  }).join("");
}

const money = (n) => {
  const v = Number(n) || 0;
  if (v >= 1e9) return "$" + (v / 1e9).toFixed(2) + "B";
  if (v >= 1e6) return "$" + (v / 1e6).toFixed(1) + "M";
  if (v >= 1e3) return "$" + (v / 1e3).toFixed(0) + "K";
  return "$" + v.toFixed(0);
};

const num = (n) => (Number(n) || 0).toLocaleString();
const day = (s) => (s ? String(s).slice(0, 10) : "—");
const sevClass = (s) => (SEVERITIES.includes(s) ? `sev-${s}` : "sev-none");

/* An entity with contracts but no finding was screened and produced nothing at
 * or above the run's threshold. Labelling that "not screened" asserts the
 * opposite of what happened, which in a risk tool is the worst kind of wrong. */
const sevTag = (s) =>
  `<span class="sev ${sevClass(s)}">${esc(s || "no findings")}</span>`;

/* A contractor's rating, wherever one is listed: the same word on every page
 * (the API's `rating`, store.rating_word), and in every chart that counts
 * them. With no finding standing: [MINIMAL RISK] when it was screened and its
 * last screen read every source; [NO FINDINGS] where the information could
 * not be gathered — a source that failed or did not answer (written under
 * it), or a sole proprietor, whom the screen passes over; and "not screened
 * here" when no screen of it is on record. Why is on hover. A row without
 * `unread` (an older reply) keeps the plain [NO FINDINGS]. */
function ratingTag(r) {
  if (!r) return sevTag(null);
  if (r.severity) return sevTag(r.severity);
  if (r.unread === undefined) return sevTag(null);
  const unread = (r.unread || []).map((s) => s.replace(/^The /, "the "));
  const word = r.rating || (r.not_screened || unread.length ? "no findings" : "minimal risk");
  if (word === "not screened here") {
    return `<span class="pill" title="${esc(r.not_screened || "")}">not screened here</span>`;
  }
  if (word === "minimal risk") {
    return `<span class="sev sev-minimal" title="Screened: every source was read and nothing
      was found at or above the threshold">minimal risk</span>`;
  }
  const why = r.not_screened || `Its last screen could not read: ${unread.join("; ")}.`;
  return `<span class="sev sev-none" title="${esc(why)}">no findings</span>${unread.length
    ? `<div class="muted" style="font-size:12px">couldn’t read: ${esc(unread.join("; "))}</div>`
    : ""}`;
}

const linkEntity = (key, name) =>
  `<a href="#/entity/${encodeURIComponent(key)}">${esc(name || key)}</a>`;

function setBusy(label) {
  view.innerHTML = `<div class="spinner">${esc(label || "Loading…")}</div>`;
}

function showError(err) {
  if (err && err.navigatedAway) return;       // for a page the reader has left
  view.innerHTML =`<div class="error"><strong>${esc(err.title || "Error")}</strong>
    <div class="muted" style="margin-top:6px">${esc(err.message || err)}</div></div>`;
}

/* ---------------------------------------------------------------- accounts */

/* The signed-in account, or null. Set before the first page is drawn, so a
 * page never shows the browser's portfolio and then swaps in the account's. */
let account = null;
let authStatus = null;
let publicSite = false;         // /health said so (`showPublicKeyLabels`)

function notSignedIn() {
  // Someone holding a key has a wrong key; anyone else needs to sign in.
  if (!account && !apiKey) {
    return { title: "Sign in", signIn: true, status: 401,
             message: "Sign in to see your workspace — use \"Sign in\" at the top right." };
  }
  return { title: "Not authorised", status: 401,
           message: "The API key is missing or wrong. Set it from the top right." };
}

async function refreshAccount() {
  try {
    const res = await fetch("/v1/auth/status", {
      headers: { ...CLIENT_HEADER, ...(apiKey ? { Authorization: `Bearer ${apiKey}` } : {}) },
    });
    if (!res.ok) return;
    authStatus = await res.json();
  } catch {
    return;
  }
  account = authStatus.signed_in ? authStatus.account : null;
  // A sign-in form left open by a page that asked before signing in finished
  // would otherwise sit over the signed-in page.
  const dialog = document.getElementById("account-dialog");
  if (account && dialog.open && !document.getElementById("account-form").hidden) {
    dialog.close();
  }
  const button = document.getElementById("account-button");
  button.textContent = account ? account.email : "Sign in";
  button.title = account ? `Your account: ${account.email}` : "Sign in or create an account";
  // A signed-in account needs no key, and on a site with no keys the button
  // could only ever be refused; either way it would only confuse.
  const keyButton = document.getElementById("key-button");
  keyButton.hidden = !!account || (!authStatus.keys && !authStatus.public);
  labelKeyButton();
}

/* Whether the key in this browser is one the site knows, said where it is
 * set. Called again once /health has said the site is public, which used to
 * put back a plain "Admin key" over the answer. */
function labelKeyButton() {
  const keyButton = document.getElementById("key-button");
  const open = (authStatus && authStatus.public) || publicSite;
  keyButton.textContent = !apiKey ? (open ? "Admin key" : "API key")
    : !authStatus ? "Admin key"
    : authStatus.key_accepted ? "Admin key ✓" : "Key not accepted";
  keyButton.title = !apiKey ? "Enter the site's admin key"
    : authStatus && authStatus.key_accepted ? "This browser holds the site's admin key"
    : "The site does not know the key saved in this browser";
}

/* `key`, when given, is the site's admin key: a new account made with it
 * joins the key's workspace — the data already on the site — as its owner. */
async function postAccount(path, body, key = "") {
  const res = await fetch(path, {
    method: "POST",
    headers: { ...CLIENT_HEADER, "Content-Type": "application/json",
               ...(key ? { Authorization: `Bearer ${key}` } : {}) },
    body: JSON.stringify(body || {}),
  });
  if (!res.ok) {
    throw { message: await failureText(res) };
  }
  return res.status === 204 ? null : res.json();
}

let accountMode = "signin";

function setAccountMode(mode) {
  accountMode = mode;
  const creating = mode === "signup";
  const forgot = mode === "forgot";
  const signup = authStatus ? authStatus.signup : "closed";
  document.getElementById("account-title").textContent =
    creating ? "Create an account" : forgot ? "Reset your password" : "Sign in";
  document.getElementById("account-submit").textContent =
    creating ? "Create account" : forgot ? "Email me a link" : "Sign in";
  document.getElementById("account-hint").hidden = !creating;
  document.getElementById("account-org-row").hidden = !creating;
  document.getElementById("account-name-row").hidden = !creating;
  document.getElementById("account-password-row").hidden = forgot;
  document.getElementById("account-forgot-row").hidden = mode !== "signin";
  document.getElementById("account-note").hidden = true;
  document.getElementById("account-submit").hidden = false;
  document.getElementById("account-password").autocomplete =
    creating ? "new-password" : "current-password";
  const sw = document.getElementById("account-switch");
  sw.textContent = creating || forgot ? "Back to sign in" : "Create an account";
  // Always offered. Where the site takes no sign-ups, the form says how in:
  // an invitation, or — for whoever looks after the site — the admin key, which
  // then has a box of its own. Elsewhere nobody needs one.
  sw.hidden = false;
  const first = authStatus && authStatus.accounts === false;
  document.getElementById("account-key-row").hidden =
    !creating || signup !== "closed" || !authStatus || !authStatus.keys;
  document.getElementById("account-key").value = apiKey;
  document.getElementById("account-key-label").textContent = "Admin key";
  document.getElementById("account-explain").textContent = forgot
    ? "Enter the address you sign in with. If it has an account, we will email it a "
      + "link to choose a new password."
    : creating && signup === "closed"
    ? (first ? "No one has an account here yet. The first is made with the site's admin "
               + "key, and owns this site's workspace — everything screened here. Its "
               + "owner then invites colleagues."
             : "This site does not take sign-ups. Ask its owner to invite you — they do "
               + "it under Organisation and people. If you look after the site, the admin "
               + "key makes an owner of this site's workspace.")
    : creating && apiKey
    ? "With the admin key entered in this browser, the account joins this site's own "
      + "workspace — what has been screened here — as its owner, and you can invite "
      + "colleagues to it."
    : creating
    ? (signup === "restricted"
        ? "This site takes new accounts only for addresses its administrator has listed. "
        : "")
      + "Your account gets a workspace of its own, with everything the site does: "
      + "screens, portfolios, notices, watchlists, screening settings and email alerts. "
      + "We will email you a link to confirm your address; until you use it, portfolios, "
      + "notices and invitations cannot be emailed from your account."
    : signup === "closed"
      ? "Accounts on this site are made by invitation. Your account has its own "
        + "workspace: your portfolio, screens, notices, watchlists, screening settings "
        + "and alert lists."
      : "Your account has its own workspace: your portfolio, screens, notices, "
        + "watchlists, screening settings and alert lists.";
  document.getElementById("account-error").hidden = true;
}

function openAccountDialog() {
  const dialog = document.getElementById("account-dialog");
  if (dialog.open) return;
  const signedIn = !!account;
  document.getElementById("account-form").hidden = signedIn;
  document.getElementById("account-panel").hidden = !signedIn;
  if (signedIn) {
    document.getElementById("account-who").textContent = account.email;
    document.getElementById("account-org-name").textContent = account.organisation;
    document.getElementById("account-role").textContent = `(${account.role})`;
    document.getElementById("account-name-edit").value = account.name || "";
    document.getElementById("account-name-status").textContent = "";
    document.getElementById("account-unverified").hidden = account.email_verified;
    document.getElementById("account-unverified-more").textContent = account.vouched ? ""
      : " Nor can a portfolio, a notice or an invitation be emailed from this account.";
    document.getElementById("account-limits").hidden = account.vouched;
    document.getElementById("account-resend-status").textContent = "";
    document.getElementById("account-password-error").hidden = true;
  } else {
    setAccountMode("signin");
  }
  dialog.showModal();
  if (!signedIn) document.getElementById("account-email").focus();
}

/* A portfolio built before signing in is not lost by signing in: an account
 * with none open adds this browser's to its portfolios (once), and opens it. */
async function adoptBrowserPortfolio() {
  if (!account || account.portfolio_key) return;
  let local = "";
  try { local = localStorage.getItem(PORTFOLIO_STORAGE) || ""; } catch { /* blocked */ }
  if (!local) return;
  try {
    const r = await apiPost("/v1/me/portfolios", { portfolio_key: local });
    account = r.account;
  } catch { /* a key the server no longer reads: leave it in the browser */ }
}

function wireAccountDialog() {
  const dialog = document.getElementById("account-dialog");
  const error = document.getElementById("account-error");
  document.getElementById("account-button").onclick = openAccountDialog;
  document.getElementById("account-cancel").onclick = () => dialog.close();
  document.getElementById("account-close").onclick = () => dialog.close();
  document.getElementById("account-switch").onclick = () =>
    setAccountMode(accountMode === "signin" ? "signup" : "signin");
  document.getElementById("account-forgot").onclick = () => setAccountMode("forgot");
  document.getElementById("account-org-link").onclick = () => dialog.close();
  document.getElementById("account-name-save").onclick = async () => {
    const status = document.getElementById("account-name-status");
    try {
      const r = await apiSend("PUT", "/v1/me/name",
                              { name: document.getElementById("account-name-edit").value });
      account = r.account;
      status.textContent = account.name ? "Saved." : "Saved — emails will say “Hello,”.";
    } catch (err) {
      status.textContent = err.message || String(err);
    }
  };
  document.getElementById("account-resend").onclick = async () => {
    const status = document.getElementById("account-resend-status");
    try {
      const r = await postAccount("/v1/me/verify", {});
      status.textContent = r.already ? "Already confirmed."
        : r.email && r.email.sent ? "Sent — check your inbox."
        : (r.email && r.email.detail) || "Not sent.";
    } catch (err) {
      status.textContent = err.message || String(err);
    }
  };

  document.getElementById("account-form").onsubmit = async (e) => {
    e.preventDefault();
    const submit = document.getElementById("account-submit");
    const password = document.getElementById("account-password");
    submit.disabled = true;
    error.hidden = true;
    const email = document.getElementById("account-email").value.trim();
    if (accountMode === "forgot") {
      try {
        const r = await postAccount("/v1/auth/forgot", { email });
        const note = document.getElementById("account-note");
        note.textContent = r.detail + (r.mail_connected ? "" : " This site has no mail "
          + "service connected yet, so the link goes to its administrator instead.");
        note.hidden = false;
        submit.hidden = true;
      } catch (err) {
        error.textContent = err.message || String(err);
        error.hidden = false;
      } finally {
        submit.disabled = false;
      }
      return;
    }
    try {
      await postAccount(accountMode === "signup" ? "/v1/auth/signup" : "/v1/auth/login", {
        email,
        password: password.value,
        ...(accountMode === "signup"
          ? { organisation: document.getElementById("account-org").value.trim(),
              name: document.getElementById("account-name").value.trim() } : {}),
      }, accountMode !== "signup" ? ""
        : document.getElementById("account-key-row").hidden ? apiKey
          : document.getElementById("account-key").value.trim());
      password.value = "";
      await refreshAccount();
      await adoptBrowserPortfolio();
      dialog.close();
      route();
      refreshHealth();
    } catch (err) {
      error.textContent = err.message || String(err);
      error.hidden = false;
    } finally {
      submit.disabled = false;
    }
  };

  document.getElementById("account-signout").onclick = async () => {
    try { await postAccount("/v1/auth/logout", {}); } catch { /* signed out anyway */ }
    account = null;
    dialog.close();
    await refreshAccount();
    route();
  };

  document.getElementById("account-change").onclick = async () => {
    const box = document.getElementById("account-password-error");
    box.hidden = true;
    try {
      await postAccount("/v1/me/password", {
        current_password: document.getElementById("account-current").value,
        new_password: document.getElementById("account-new").value,
      });
      // Every session ends with a password change, this one too.
      account = null;
      dialog.close();
      await refreshAccount();
      openAccountDialog();
      const note = document.getElementById("account-error");
      note.textContent = "Password changed. Sign in again with the new one.";
      note.hidden = false;
    } catch (err) {
      box.textContent = err.message || String(err);
      box.hidden = false;
    }
  };
}

/* The pages a link in an account email opens. Their token is after the "#",
 * so it is never sent to the server until the form is submitted. */
function passwordForm(id, label) {
  return `<label class="field" for="${id}">${esc(label)}</label>
    <input id="${id}" type="password" autocomplete="new-password" class="text-input"
           style="width:100%;max-width:360px;display:block;margin-top:6px">
    <p class="muted" style="font-size:12.5px">At least 10 characters.</p>`;
}

/* An emailed link can be opened in the tab that asked for it, with the
 * sign-in dialog still showing; it would cover the form. */
function closeAccountDialog() {
  const dialog = document.getElementById("account-dialog");
  if (dialog.open) dialog.close();
}

async function viewResetPassword(token) {
  closeAccountDialog();
  view.innerHTML = `<div class="page-head"><h1>Choose a new password</h1></div>
    <div class="card" style="max-width:520px">
      ${passwordForm("reset-password", "New password")}
      <div id="reset-error" class="error" hidden></div>
      <div class="actions"><button class="primary" id="reset-go">Save and sign in</button></div>
      <p class="muted" style="font-size:12.5px">This signs the account out everywhere else.</p>
    </div>`;
  const go = document.getElementById("reset-go");
  go.onclick = async () => {
    const box = document.getElementById("reset-error");
    go.disabled = true;
    box.hidden = true;
    try {
      await postAccount("/v1/auth/reset", {
        token, password: document.getElementById("reset-password").value });
      await refreshAccount();
      location.hash = "#/";
    } catch (err) {
      box.textContent = err.message || String(err);
      box.hidden = false;
      go.disabled = false;
    }
  };
}

async function viewJoin(token) {
  closeAccountDialog();
  setBusy("Opening the invitation…");
  let invite;
  try {
    const res = await fetch(`/v1/auth/invite/${encodeURIComponent(token)}`,
                            { headers: CLIENT_HEADER });
    invite = await res.json();
    if (!res.ok) throw { title: "Invitation not valid", message: invite.detail };
  } catch (e) {
    showError(e.title ? e : { title: "Invitation not valid", message: String(e) });
    return;
  }
  if (invite.has_account) {
    showError({ title: "You already have an account",
                message: `${invite.email} already has an account, and an account belongs to `
                         + "one organisation. Sign in with it instead." });
    return;
  }
  view.innerHTML = `<div class="page-head"><h1>Join ${esc(invite.organisation)}</h1>
      <div class="sub">${esc(invite.invited_by)} invited
        <span class="mono">${esc(invite.email)}</span> as ${esc(invite.role)}.</div></div>
    <div class="card" style="max-width:520px">
      <p class="muted">You will share ${esc(invite.organisation)}'s workspace: its
      portfolio, screens, notices, watchlists and settings. Choose a password to sign in
      with.</p>
      <label class="field" for="join-name">Your name (optional)</label>
      <input id="join-name" type="text" autocomplete="name" class="text-input"
             style="width:100%;max-width:360px;display:block;margin:6px 0 12px">
      ${passwordForm("join-password", "Password")}
      <div id="join-error" class="error" hidden></div>
      <div class="actions"><button class="primary" id="join-go">Join and sign in</button></div>
    </div>`;
  const go = document.getElementById("join-go");
  go.onclick = async () => {
    const box = document.getElementById("join-error");
    go.disabled = true;
    box.hidden = true;
    try {
      await postAccount("/v1/auth/join", {
        token, password: document.getElementById("join-password").value,
        name: document.getElementById("join-name").value.trim() });
      await refreshAccount();
      location.hash = "#/";
    } catch (err) {
      box.textContent = err.message || String(err);
      box.hidden = false;
      go.disabled = false;
    }
  };
}

async function viewOrganisation(notice) {
  if (!account) {
    showError({ title: "Sign in", message: "Sign in to see your organisation.", signIn: true });
    openAccountDialog();
    return;
  }
  setBusy("Loading your organisation…");
  const org = await api("/v1/org");
  const members = org.members.map((m) => `<tr>
      <td class="mono">${esc(m.email)}${m.user_id === org.you ? " <span class=\"muted\">(you)</span>" : ""}</td>
      <td>${esc(m.role)}</td>
      <td>${m.email_verified ? "confirmed" : "<span class=\"muted\">not confirmed</span>"}</td>
      <td class="muted">${m.last_login_at ? esc(day(m.last_login_at)) : "never"}</td>
      <td>${org.owner && m.user_id !== org.you
        ? `<button class="ghost remove-member" data-id="${esc(m.user_id)}"
             data-email="${esc(m.email)}">Remove</button>` : ""}</td></tr>`).join("");
  const invites = org.invites.map((i) => `<tr>
      <td class="mono">${esc(i.email)}</td><td>${esc(i.role)}</td>
      <td class="muted">invited by ${esc(i.invited_by)}, until ${esc(day(i.expires_at))}</td>
      <td><button class="ghost withdraw-invite" data-email="${esc(i.email)}">Withdraw</button></td>
    </tr>`).join("");
  view.innerHTML = `<div class="page-head"><h1>${esc(org.name)}</h1>
      <div class="sub">Everyone here shares one workspace: the portfolio, screens,
      notices, watchlists, screening settings and alert lists. Each person belongs to
      this organisation only.</div></div>
    ${notice ? `<div class="card">${notice}</div>` : ""}
    <div class="card"><h2>People</h2>
      <table><thead><tr><th>Email</th><th>Role</th><th>Address</th><th>Last signed in</th>
      <th></th></tr></thead><tbody>${members}</tbody></table>
      <div id="org-error" class="error" hidden></div></div>
    ${org.owner ? `<div class="card"><h2>Invite someone</h2>
      <p class="muted">They get an email with a link to choose a password and join. An
      address that already has an account cannot be invited.</p>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
        <input id="invite-email" type="email" placeholder="colleague@agency.gov"
               class="text-input" style="flex:1;min-width:220px">
        <select id="invite-role" class="text-input"><option value="member">member</option>
          <option value="owner">owner</option></select>
        <button class="primary" id="invite-go">Send invitation</button></div>
      <p class="muted" style="font-size:12.5px">Owners can also invite and remove people
      and rename the organisation. Members can do everything else.</p>
      <div id="invite-status" style="margin-top:8px"></div>
      ${invites ? `<h3 style="margin-top:14px">Open invitations</h3>
        <table><tbody>${invites}</tbody></table>` : ""}</div>
    <div class="card"><h2>Name</h2>
      <div style="display:flex;gap:8px;flex-wrap:wrap">
        <input id="org-name" type="text" value="${esc(org.name)}" class="text-input"
               style="flex:1;min-width:220px">
        <button id="org-rename">Rename</button></div></div>` : ""}`;

  const fail = (err) => {
    const box = document.getElementById("org-error");
    box.textContent = err.message || String(err);
    box.hidden = false;
  };
  view.querySelectorAll(".remove-member").forEach((b) => {
    b.onclick = async () => {
      // Two clicks rather than a confirm(): a browser dialog blocks the page.
      if (b.dataset.armed !== "1") {
        b.dataset.armed = "1";
        b.textContent = `Remove ${b.dataset.email}?`;
        return;
      }
      try {
        await apiSend("DELETE", `/v1/org/members/${encodeURIComponent(b.dataset.id)}`);
        viewOrganisation();
      } catch (err) { fail(err); }
    };
  });
  view.querySelectorAll(".withdraw-invite").forEach((b) => {
    b.onclick = async () => {
      try {
        await apiSend("DELETE", `/v1/org/invites/${encodeURIComponent(b.dataset.email)}`);
        viewOrganisation();
      } catch (err) { fail(err); }
    };
  });
  const inviteGo = document.getElementById("invite-go");
  if (inviteGo) inviteGo.onclick = async () => {
    const status = document.getElementById("invite-status");
    inviteGo.disabled = true;
    try {
      const r = await apiPost("/v1/org/invites", {
        email: document.getElementById("invite-email").value.trim(),
        role: document.getElementById("invite-role").value });
      viewOrganisation(r.delivery.sent
        ? `Invitation emailed to <span class="mono">${esc(r.email)}</span>.`
        : `<strong>The invitation is ready.</strong>
           ${esc(r.delivery.detail)} Send <span class="mono">${esc(r.email)}</span>
           this link yourself — it works once, for 7 days:<div class="code" style="margin-top:8px;word-break:break-all">${esc(r.link)}</div>`);
    } catch (err) {
      status.innerHTML = `<div class="error">${esc(err.message || String(err))}</div>`;
      inviteGo.disabled = false;
    }
  };
  const rename = document.getElementById("org-rename");
  if (rename) rename.onclick = async () => {
    try {
      await apiSend("PUT", "/v1/org", { name: document.getElementById("org-name").value });
      await refreshAccount();
      viewOrganisation("Renamed.");
    } catch (err) { fail(err); }
  };
}

/* --------------------------------------------------------------- API client */

const KEY_STORAGE = "foci.apikey";
let apiKey = "";
try {
  apiKey = localStorage.getItem(KEY_STORAGE) || "";
} catch {
  // Private mode or blocked storage: the key just will not persist.
}

/* Sent with every request. With a sign-in cookie, the server accepts a
 * change only when this header is present, which another site's page cannot
 * add — that is what stops it acting on a signed-in person's behalf. */
const CLIENT_HEADER = { "X-Foci-Client": "web" };

/* Which page the reader is on, counted up by the router at each move. A read
 * asked for by one page and answered after the reader has moved on would let
 * that page draw itself over the one they moved to — a slow system check, say,
 * replacing the screen they opened next. Such an answer is dropped instead:
 * the request throws `navigatedAway`, which the router and showError ignore.
 * `background`: a read that is not drawing the page on screen — the notices
 * badge, type-ahead, "Screen all" carrying on while the reader browses, an
 * alert list following its portfolio — is never dropped. */
let routeSeq = 0;

function navigatedAway() {
  return { navigatedAway: true, title: "", message: "" };
}

async function api(path, { background = false } = {}) {
  const seq = routeSeq;
  const res = await fetch(path, {
    headers: { ...CLIENT_HEADER, ...(apiKey ? { Authorization: `Bearer ${apiKey}` } : {}) },
  });
  if (!background && seq !== routeSeq) throw navigatedAway();
  if (res.status === 401) {
    throw notSignedIn();
  }
  if (res.status === 503) {
    // The server's detail names the variable and how to set it; repeating a
    // vaguer version here just hides the fix.
    throw { title: "API is closed",
            message: await failureText(res, "The server is refusing authenticated requests.") };
  }
  if (!res.ok) {
    // `status` so a caller can tell "nothing here" from "something broke".
    throw { title: "Request failed", message: await failureText(res), status: res.status };
  }
  return res.json();
}

/* Why the server refused, in its words. A request it cannot accept (422) is
 * answered with a list of what is wrong with it, a message each — "Give the
 * address to send the notice to." — which, shown as it came, read "[object
 * Object]" (November 2026). */
async function failureText(res, fallback = `HTTP ${res.status}`) {
  let detail;
  try {
    detail = (await res.json()).detail;
  } catch {
    return fallback;                      // not JSON
  }
  if (typeof detail === "string" && detail) return detail;
  if (Array.isArray(detail)) {
    const said = detail.map((d) => {
      const msg = String((d && d.msg) || "").replace(/^Value error, /, "");
      // A field's own limit names the field; a check on the whole request
      // says what it means itself.
      const field = d && Array.isArray(d.loc) && d.loc.length > 1 ? d.loc[d.loc.length - 1] : "";
      return msg && field && !/^Value error, /.test(d.msg || "")
        ? `${msg} (${String(field).replace(/_/g, " ")})` : msg;
    }).filter(Boolean);
    if (said.length) return said.join(" ");
  }
  if (detail && typeof detail.message === "string") return detail.message;
  return fallback;
}

/* PUT and DELETE, which the rule settings need. Shares apiPost's error shape so
 * callers handle failures the same way whatever the verb. */
async function apiSend(method, path, body) {
  const res = await fetch(path, {
    method,
    headers: {
      ...CLIENT_HEADER,
      ...(body ? { "Content-Type": "application/json" } : {}),
      ...(apiKey ? { Authorization: `Bearer ${apiKey}` } : {}),
    },
    ...(body ? { body: JSON.stringify(body) } : {}),
  });
  if (!res.ok) {
    throw { title: "Request failed", message: await failureText(res) };
  }
  return res.status === 204 ? null : res.json();
}

/* Where the site runs a screen inside the request that asks for it — Vercel,
 * which stops a function once its answer is sent — the page that started the
 * screen sends that request and leaves it open. Moving to another page of this
 * site keeps it open; closing or reloading the tab ends the screen, which then
 * keeps what it had finished. The screen's own page shows how it went. */
function runScreenInRequest(started) {
  if (!started || !started.execute) return null;
  return apiPost(started.execute, {}).catch(() => null);
}

/* `page`: a read done by POST that draws a page (the portfolio), dropped like
 * api()'s when the reader has moved on. A change is never dropped: its answer
 * says whether it was made. */
async function apiPost(path, body, { page = false } = {}) {
  const seq = routeSeq;
  const res = await fetch(path, {
    method: "POST",
    headers: {
      ...CLIENT_HEADER,
      "Content-Type": "application/json",
      ...(apiKey ? { Authorization: `Bearer ${apiKey}` } : {}),
    },
    body: JSON.stringify(body || {}),
  });
  if (page && seq !== routeSeq) throw navigatedAway();
  if (!res.ok) {
    throw { title: "Request failed", message: await failureText(res) };
  }
  return res.json();
}

/* -------------------------------------------------------------------- charts
 *
 * Hand-rolled SVG. A charting library would be a megabyte and an outside
 * origin for three chart types, none of which are hard.
 */

/* Horizontal bars are HTML, not SVG. An SVG viewBox scaled to the container
 * stretches its own text with it, which at container width made an 11px label
 * render about 60px tall. A grid row with a percentage-width fill is simpler,
 * responsive for free, and keeps text at the document's own size. */
function barChart(rows, opts = {}) {
  const { label, value, color, format = money, href } = opts;
  if (!rows.length) return `<div class="empty">Nothing to chart yet.</div>`;

  const max = Math.max(...rows.map((r) => Number(r[value]) || 0), 1);

  return `<div class="bars">${rows
    .map((r) => {
      const v = Number(r[value]) || 0;
      const pct = Math.max((v / max) * 100, 1.2); // keep tiny values visible
      const fill = typeof color === "function" ? color(r) : color || "var(--accent)";
      const text = esc(r[label] ?? "");
      return `<div class="bar-row">
          <div class="bar-label">${href ? `<a href="${href(r)}">${text}</a>` : text}</div>
          <div class="bar-track">
            <div class="bar-fill" style="width:${pct.toFixed(1)}%;background:${fill}"></div>
          </div>
          <div class="bar-value">${esc(format(v))}</div>
        </div>`;
    })
    .join("")}</div>`;
}

/* Contractors by how each stands: a bar for every word a list of them uses —
 * the severities, then MINIMAL RISK, NO FINDINGS and, on a portfolio, NOT
 * SCREENED HERE — so the bars add up to the list. `ratings` is the API's
 * count of all of them; a reply without it (severities only) charts as it
 * always did. The chart used to stop at LOW, and the 500 contractors rated
 * MINIMAL RISK in the table under it were nowhere on it (November 2026). */
const RATING_BARS = [...SEVERITIES, "minimal risk", "no findings", "not screened here"];
const RATING_COLOR = { "minimal risk": "var(--text)", "no findings": "var(--muted)",
                       "not screened here": "var(--border)" };

function severityChart(counts, ratings) {
  const from = ratings && Object.keys(ratings).length ? ratings : counts || {};
  const rows = RATING_BARS.filter((s) => from[s]).map((s) => ({
    name: s.toUpperCase(),
    n: from[s],
  }));
  if (!rows.length) return `<div class="empty">No entities screened yet.</div>`;
  return barChart(rows, {
    label: "name",
    value: "n",
    format: num,
    color: (r) => RATING_COLOR[r.name.toLowerCase()] || `var(--${r.name.toLowerCase()})`,
  });
}

function categoryChart(counts) {
  const rows = Object.entries(counts)
    .sort((a, b) => b[1] - a[1])
    .map(([k, v]) => ({ name: CATEGORY_LABEL[k] || k, n: v }));
  if (!rows.length) return `<div class="empty">No signals recorded yet.</div>`;
  return barChart(rows, { label: "name", value: "n", format: num });
}

function sparkline(points) {
  if (points.length < 2) {
    return `<div class="empty">Not enough history yet — this fills in as screens accumulate.</div>`;
  }
  const w = 600;
  const h = 90;
  const max = Math.max(...points.map((p) => p.n), 1);
  const step = w / (points.length - 1);
  const coords = points.map((p, i) => [i * step, h - (p.n / max) * (h - 14) - 6]);

  const line = coords.map(([x, y], i) => `${i ? "L" : "M"}${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
  const area = `${line} L${w},${h} L0,${h} Z`;
  const dots = coords
    .map(([x, y], i) => `<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="2.5"
        fill="var(--accent)"><title>${esc(points[i].day)}: ${points[i].n}</title></circle>`)
    .join("");

  return `<svg class="chart" viewBox="0 0 ${w} ${h}" height="${h}">
      <path d="${area}" fill="var(--accent-soft)"></path>
      <path d="${line}" fill="none" stroke="var(--accent)" stroke-width="2"></path>
      ${dots}
    </svg>
    <div class="legend"><span class="muted">${esc(points[0].day)}</span>
      <span class="muted" style="margin-left:auto">${esc(points[points.length - 1].day)}</span></div>`;
}

/* --------------------------------------------------------------- components */

function statCard(label, value) {
  return `<div class="card stat"><div class="value">${esc(value)}</div>
          <div class="label">${esc(label)}</div></div>`;
}

/* The API returns the 200 best-funded awards and the true count alongside.
 * Rendering the page without saying it is a page invites the reader to count
 * the rows and believe the answer. */
/* Where a long list is, and the way back and on. `hrefFor(offset)` builds
 * the address of another page, so a page can be linked to and Back works.
 * Says nothing when everything fits on one page. */
function listPager(offset, shown, more, total, noun, hrefFor) {
  offset = offset || 0;
  if (!offset && !more) return "";
  const first = shown ? offset + 1 : offset;
  const of = total ? ` of ${num(total)}` : "";
  return `
    <div class="pager">
      <span class="muted">Showing ${num(first)}–${num(offset + shown)}${of} ${esc(noun)}, largest first</span>
      ${offset ? `<a class="linkish" href="${hrefFor(Math.max(0, offset - PAGE_ROWS))}">← Previous</a>` : ""}
      ${more ? `<a class="linkish" href="${hrefFor(offset + shown)}">Next →</a>` : ""}
    </div>`;
}

const PAGE_ROWS = 200;

const pageParam = (params, name) =>
  Math.max(0, parseInt((params && params.get(name)) || "0", 10) || 0);

/* The award record as it moved, not as it stands. The contracts table holds
 * only the present value — once a novation is written over the old contractor,
 * nothing on that row says an award changed hands. */
const CHANGE_IS_RISK = new Set([
  "entity_key", "recipient_uei", "country_of_incorporation",
  "recipient_country", "foreign_owned",
]);

/* One row per event. A change seen on several awards in one screen — a
 * contractor re-registering in another country, say — is one event listing the
 * awards, not a row per award. An award that moved to another contractor shows
 * on both sides: "moved away" here, "moved here" on the new holder's page. */
function changedAwards(ch) {
  const links = (ch.contracts || []).slice(0, 3).map(
    (k) => `<a href="#/contract/${encodeURIComponent(k)}" class="mono">${esc(k)}</a>`);
  const rest = (ch.contract_count || 0) - links.length;
  return links.join(", ") + (rest > 0 ? ` and ${num(rest)} more` : "");
}

function recordChanges(changes, selfKey) {
  if (!changes.length) return "";
  const side = (k, name) =>
    k && k !== selfKey ? linkEntity(k, name || k) : '<span class="muted">this contractor</span>';
  const rows = changes.map((ch) => {
    let what = esc(ch.label || ch.field);
    let was = `<span class="mono">${esc(ch.old_value || "—")}</span>`;
    let now = `<span class="mono">${esc(ch.new_value || "—")}</span>`;
    if (ch.direction === "departed") {
      what = "Award moved away";
      was = side(selfKey);
      now = side(ch.counterparty_key, ch.counterparty_name);
    } else if (ch.direction === "arrived") {
      what = "Award moved here";
      was = side(ch.counterparty_key, ch.counterparty_name);
      now = side(selfKey);
    }
    return `
    <tr>
      <td>${day(ch.observed_at)}</td>
      <td>${what}</td>
      <td>${was}</td>
      <td>${now}</td>
      <td>${changedAwards(ch)}</td>
      <td>${CHANGE_IS_RISK.has(ch.field)
             ? '<span class="pill warn">structural</span>'
             : '<span class="pill">administrative</span>'}</td>
    </tr>`;
  }).join("");
  return `
    <div class="card">
      <h2>Changes to the award record</h2>
      <div class="muted" style="font-size:12px;margin-bottom:10px">
        What moved between screens. A contractor or UEI changing is a novation,
        and shows on both contractors' pages; a country of incorporation
        changing is the most direct structural indicator in the contract
        record. Both are written over in place, so this is the only place the
        previous value survives.</div>
      <table>
        <thead><tr><th>Seen</th><th>Change</th><th>Was</th><th>Now</th>
          <th>Awards</th><th></th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
    </div>`;
}

function contractsTable(contracts) {
  if (!contracts.length) return `<div class="empty">No awards recorded.</div>`;
  const rows = contracts
    .map(
      (c) => `<tr>
        <td><a href="#/contract/${encodeURIComponent(c.contract_key || c.piid)}"
               class="mono">${esc(c.piid || c.contract_key)}</a>
          ${c.is_subaward
            ? `<div class="muted" style="font-size:11.5px">subaward under
                 <span class="mono">${esc(c.prime_award_id || "?")}</span></div>`
            : ""}</td>
        <td>${linkEntity(c.entity_key, c.entity_name)}</td>
        <td>${esc(c.sub_agency || c.agency || "—")}</td>
        <td>${esc(c.psc_description || c.naics_description || "—")}</td>
        <td>${c.ko_email ? `<a href="#/officer/${encodeURIComponent(c.ko_email)}">${esc(c.ko_name || c.ko_email)}</a>` : '<span class="muted">unresolved</span>'}</td>
        <td class="num">${esc(money(c.amount))}</td>
      </tr>`
    )
    .join("");
  return `<div class="table-wrap"><table>
      <thead><tr><th>PIID</th><th>Contractor</th><th>Agency</th><th>Requirement</th>
      <th>Contracting officer</th><th class="num">Obligated</th></tr></thead>
      <tbody>${rows}</tbody></table></div>`;
}

function entitiesTable(entities, opts = {}) {
  if (!entities.length) return `<div class="empty">No contractors recorded.</div>`;
  const showScreened = opts.showScreened !== false;
  const rows = entities
    .map(
      (e) => `<tr>
        <td>${linkEntity(e.entity_key, e.entity_name)}
          ${e.foreign_owned ? '<span class="pill warn">foreign owned</span>' : ""}</td>
        <td>${ratingTag(e)}</td>
        <td class="num">${esc(num(e.contract_count))}</td>
        <td class="num">${esc(money(e.obligated))}</td>
        ${showScreened ? `<td class="muted">${esc(day(e.last_screened))}</td>` : ""}
      </tr>`
    )
    .join("");
  return `<div class="table-wrap"><table>
      <thead><tr><th>Contractor</th><th>Latest rating</th><th class="num">Awards</th>
      <th class="num">Obligated</th>${showScreened ? "<th>Screened</th>" : ""}</tr></thead>
      <tbody>${rows}</tbody></table></div>`;
}

function officersTable(officers) {
  if (!officers.length) return `<div class="empty">No contracting officers resolved.</div>`;
  const rows = officers
    .map(
      (o) => `<tr>
        <td><a href="#/officer/${encodeURIComponent(o.ko_email)}">${esc(o.ko_name || o.ko_email)}</a>
            <div class="muted mono">${esc(o.ko_email)}</div></td>
        <td><span class="pill">${esc(o.ko_confidence || "unknown")} confidence</span></td>
        <td class="num">${esc(num(o.contract_count))}</td>
        <td class="num">${esc(num(o.entity_count))}</td>
        <td class="num">${esc(money(o.obligated))}</td>
      </tr>`
    )
    .join("");
  return `<div class="table-wrap"><table>
      <thead><tr><th>Officer</th><th>Attribution</th><th class="num">Awards</th>
      <th class="num">Contractors</th><th class="num">Obligated</th></tr></thead>
      <tbody>${rows}</tbody></table></div>`;
}

function agenciesTable(agencies) {
  if (!agencies.length) return `<div class="empty">No agencies recorded.</div>`;
  const rows = agencies
    .map(
      (a) => `<tr>
        <td><a href="#/agency/${encodeURIComponent(a.agency)}">${esc(a.agency)}</a>
          ${a.sub_agency ? `<div class="muted">${esc(a.sub_agency)}</div>` : ""}</td>
        <td class="num">${esc(num(a.contract_count))}</td>
        <td class="num">${esc(num(a.entity_count))}</td>
        <td class="num">${esc(num(a.officer_count))}</td>
        <td class="num">${esc(money(a.obligated))}</td>
      </tr>`
    )
    .join("");
  return `<div class="table-wrap"><table>
      <thead><tr><th>Agency</th><th class="num">Awards</th><th class="num">Contractors</th>
      <th class="num">Officers</th><th class="num">Obligated</th></tr></thead>
      <tbody>${rows}</tbody></table></div>`;
}

const VERDICT_LABEL = {
  true_positive: "confirmed",
  false_positive: "false positive",
  unclear: "unclear",
};

/* `opts.entityKey` turns on the verdict controls. A verdict is the only
 * labelled data this tool ever produces, so it is collected where a reviewer
 * is already reading the evidence rather than on a separate screen. */
/* What each source said in the latest screen: a clean result means something
 * only next to the sources that were actually read. */
function coverageCard(coverage, secNote = "") {
  const rows = Object.entries(coverage).sort(([, a], [, b]) =>
    (a === "checked") - (b === "checked"));
  const gaps = rows.filter(([, said]) => said !== "checked").length;
  return `<div class="card">
    <h2>What the latest screen checked</h2>
    <div class="muted" style="font-size:12px;margin-bottom:8px">${gaps
      ? `${gaps} source${gaps === 1 ? " was" : "s were"} not fully checked: nothing found
         there is not the same as nothing there.`
      : "Every source this screen reads was checked."}</div>
    ${secNote ? `<p style="font-size:13px;margin:0 0 8px">${esc(secNote)}</p>` : ""}
    <table><tbody>${rows.map(([source, said]) => `<tr>
      <td>${esc(source)}</td>
      <td class="${said === "checked" ? "muted" : ""}">${said === "checked"
        ? "Checked" : esc(said.charAt(0).toUpperCase() + said.slice(1))}</td></tr>`).join("")}
    </tbody></table>
  </div>`;
}

function signalList(signals, opts = {}) {
  if (!signals || !signals.length) return `<div class="empty">No signals.</div>`;
  const verdicts = opts.dispositions || {};
  return signals
    .map((s) => {
      const recorded = verdicts[s.signal_id];
      const controls =
        opts.entityKey && s.signal_id
          ? `<div class="verdict" data-signal="${esc(s.signal_id)}"
                  data-rule="${esc(s.rule_id)}" data-category="${esc(s.category || "")}"
                  data-severity="${esc(s.severity || "")}">
               ${recorded
                 ? `<span class="pill ${recorded.verdict === "false_positive" ? "warn" : ""}">
                      marked ${esc(VERDICT_LABEL[recorded.verdict] || recorded.verdict)}
                      ${recorded.decided_by ? `by ${esc(recorded.decided_by)}` : ""}</span>
                    <button class="verdict-btn ghost" data-verdict="">Change</button>`
                 : `<span class="muted" style="font-size:12px">Was this right?</span>
                    <button class="verdict-btn" data-verdict="true_positive">Confirmed</button>
                    <button class="verdict-btn" data-verdict="false_positive">False positive</button>
                    <button class="verdict-btn ghost" data-verdict="unclear">Unclear</button>`}
             </div>`
          : "";
      return `<div class="signal s-${esc(s.severity)}">
        <div class="title">${sevTag(s.severity)} ${esc(s.title)}
          ${s.is_new ? '<span class="pill warn">new</span>' : ""}</div>
        ${s.summary ? `<div class="summary">${esc(s.summary)}</div>` : ""}
        <div class="why">${esc(s.rationale)}</div>
        ${s.evidence ? `<div class="evidence">${esc(s.evidence)}</div>` : ""}
        ${s.change ? `<div class="why"><strong>What changed:</strong> ${esc(s.change)}</div>`
                   : ""}
        <div class="muted" style="margin-top:6px;font-size:12px">
          ${esc(s.rule_id)} · ${esc(s.source)}
          ${s.source_url ? ` · <a href="${esc(s.source_url)}" target="_blank" rel="noopener noreferrer">source</a>` : ""}
        </div>
        ${controls}</div>`;
    })
    .join("");
}

/* A contractor's signals with the finance ones (financials.py) folded away at
 * the end: forecasts about a need for money, not findings, so they wait under
 * a closed drop-down instead of sitting among the rest. */
function signalsFinanceFolded(signals, opts = {}) {
  const all = signals || [];
  const money = all.filter((s) => s.category === "FINANCE");
  const rest = all.filter((s) => s.category !== "FINANCE");
  if (!money.length) return signalList(rest, opts);
  const top = SEVERITIES.find((sev) => money.some((s) => s.severity === sev)) || "low";
  return (rest.length ? signalList(rest, opts) : `<div class="empty">No other signals.</div>`)
    + `<details class="fold signal-fold"><summary>Forecasts from its finances
        <span class="muted">· ${num(money.length)} · at most ${esc(top)}</span></summary>
        <div class="muted" style="font-size:12px;margin:8px 0">What its finances suggest
          about a need for money soon: a forecast, not a finding. The figures are under
          “${FINANCE_TITLE}” on the contractor's page.</div>
        ${signalList(money, opts)}</details>`;
}

/* Wires the verdict buttons inside `root` for one entity. */
function wireVerdicts(root, entityKey, runId) {
  root.querySelectorAll(".verdict").forEach((box) => {
    box.querySelectorAll(".verdict-btn").forEach((btn) => {
      btn.onclick = async () => {
        const verdict = btn.dataset.verdict;
        if (!verdict) {            // "Change" — offer the choices again
          box.innerHTML =
            `<span class="muted" style="font-size:12px">Was this right?</span>
             <button class="verdict-btn" data-verdict="true_positive">Confirmed</button>
             <button class="verdict-btn" data-verdict="false_positive">False positive</button>
             <button class="verdict-btn ghost" data-verdict="unclear">Unclear</button>`;
          wireVerdicts(box.parentElement, entityKey, runId);
          return;
        }
        btn.disabled = true;
        try {
          await apiPost("/v1/dispositions", {
            signal_id: box.dataset.signal,
            entity_key: entityKey,
            rule_id: box.dataset.rule,
            category: box.dataset.category,
            severity: box.dataset.severity,
            verdict,
            run_id: runId || "",
          });
          box.innerHTML = `<span class="pill ${verdict === "false_positive" ? "warn" : ""}">
            marked ${esc(VERDICT_LABEL[verdict])}</span>`;
        } catch (e) {
          btn.disabled = false;
          box.insertAdjacentHTML(
            "beforeend",
            `<span class="muted" style="font-size:12px"> — ${esc(e.message)}</span>`);
        }
      };
    });
  });
}

/* ------------------------------------------------------------------- views */

/* An empty database and a closed API produce the same blank-looking page, and
 * reading eight charts of zeros to tell them apart is not reasonable. Say
 * which one it is, and how to leave the state. */
function firstRunPanel() {
  return `
    <div class="page-head">
      <h1>Overview</h1>
      <div class="sub">There is nothing in this database${
        storageIsEphemeral ? " right now" : " yet"}.</div>
    </div>

    ${storageIsEphemeral ? `
    <div class="card" style="border-left:3px solid var(--high)">
      <h2>If you screened something and it is not here, this is why</h2>
      <p class="muted">This deployment keeps its database on a filesystem that
      is replaced on every deploy — and on an idle instance that spins down and
      comes back up. A screen that ran and finished is discarded along with it,
      which looks from here exactly like a screen that never ran.</p>
      <p class="muted">Running another one will work, and will be lost the same
      way. <strong>Fix the storage first</strong> — see
      <span class="mono">DEPLOY.md</span>: attach a persistent disk and point
      <span class="mono">FOCI_DB</span> at it (one service, needs a paid
      instance type), or create a Postgres instance and set
      <span class="mono">DATABASE_URL</span> (works on any plan).</p>
    </div>` : ""}

    ${account ? `<div class="card">
      <h2>Your workspace is empty</h2>
      <p class="muted">Nothing has been screened in your account yet — which is a
      different thing from a screen that found nothing. To start:</p>
      <ul class="muted">
        <li><strong>One contractor:</strong> search for it in the box at the top. If it
        has not been screened, the results offer to screen it now.</li>
        <li><strong>Every contractor at an office or agency:</strong> search for the
        office's code (such as W912DY, N00019 or FA8650), AFWERX or AFRL, or the agency's
        name, open it, and press <em>Watch every contractor</em>.</li>
        <li><strong>An agency's largest awards, on a schedule:</strong> add it on the
        <a href="#/watchlists">Watchlists</a> page.</li>
        <li><strong>Companies you already follow:</strong> build a
        <a href="#/portfolio">portfolio</a>; it is saved to your account.</li>
      </ul>
      <p class="muted">Expect minutes, not seconds. The first screen is a
      <strong>baseline</strong>: it records what each document looks like now. From
      the second on, findings are about what changed.</p>
    </div>` : `<div class="card">
      <h2>No screens have run</h2>
      <p class="muted">The API is answering and your key works — this database
      is simply empty, which is a different thing from a screen that found
      nothing. Start one:</p>
      <div class="code">curl -X POST ${esc(location.origin)}/v1/screens \\
  -H "Authorization: Bearer &lt;your key&gt;" \\
  -H "Content-Type: application/json" \\
  -d '{"agency":"Department of Defense","months_back":6,"max_awards":25,"max_entities":5}'</div>
      <p class="muted">Expect minutes, not seconds. The first run is a
      <strong>baseline</strong>: it records what each document looks like now,
      and damps its findings accordingly. The second run onward is where the
      change detection earns its keep — so a database that gets discarded
      between runs never produces the thing this tool is for.</p>
      <p class="muted">Findings are scoped to the tenant that wrote them. The
      command line writes as <code>default</code>, so screens run there are
      invisible here unless your key names that tenant.</p>
    </div>`}`;
}

/* The first page.
 *
 * Signed in, it is yours: what you have searched for, the contractors you opened,
 * the screens you started, and your open portfolio. Everything screened in the
 * workspace is a click away rather than the default — on a site anyone can use,
 * most of it is somebody else's work, and the page you land on should be about
 * yours. Signed out on such a site, it says what the site does and how to begin.
 * A site that needs a key for everything shows the whole workspace, as before:
 * every visitor holds a key to it, and it is theirs. */
async function viewOverview() {
  if (account) return viewMyDashboard();
  if (authStatus && authStatus.public) return viewWelcome();
  const portfolioKey = savedPortfolioKey();
  if (portfolioKey) return viewPortfolio();

  setBusy("Loading overview…");
  const d = await api("/v1/overview");
  const t = d.totals;

  if (!t.contracts && !t.entities && !t.notices_pending) {
    // The panel's wording depends on whether this deployment keeps anything,
    // and the boot-time health call may not have landed yet.
    await refreshHealth();
    view.innerHTML = firstRunPanel();
    return;
  }

  renderFullDatabase(d);
}

/* What the screen reads, as a table to look things up in rather than a
 * story told in steps. */
function aboutCard() {
  const sources = [
    ["USAspending.gov, FPDS-NG", "Awards: the company that won each, its parent, and the "
      + "contracting officer responsible"],
    ["SEC EDGAR", "Filings: 5% holders (Schedules 13D and 13G), 8-Ks and their exhibits, "
      + "annual and quarterly reports and their financial statements, Form D"],
    ["SEC adviser records (Form ADV)", "Who manages the funds that hold the company, and "
      + "how much of each fund is owned outside the U.S."],
    ["Twelve U.S. sanctions and export lists", "The company, its parent and its 5% holders, "
      + "among them Treasury's SDN list and Commerce's Entity List"],
    ["SAM.gov", "Exclusions and registrations"],
    ["OpenSanctions, FARA and ICIJ's Offshore Leaks", "The people a company names on its "
      + "Form D: sanctions, politically exposed people, foreign agents and offshore "
      + "companies (shown to accounts only)"],
    ["USPTO", "Patent assignments, and patents pledged to lenders"],
    ["The company's own pages", "Press and investor releases"],
  ];
  return `
    <div class="card about">
      <h2>Sources that Contract Screener covers</h2>
      <div class="table-wrap"><table>
        <thead><tr><th>Source</th><th>For</th></tr></thead>
        <tbody>${sources.map(([s, f]) => `<tr><td>${esc(s)}</td>
          <td class="muted">${esc(f)}</td></tr>`).join("")}</tbody>
      </table></div>
      <p class="muted">Every document read is kept and fingerprinted, so a later screen
      reports what changed, not what was always there. A finding serious enough drafts a
      notice to the contracting officer named on the award; a person reviews each one, and
      none goes to an officer without that person's approval. Email alerts, for anyone who
      asks for them on a portfolio, carry flags rated HIGH or CRITICAL. Results are leads
      drawn from public records, not a FOCI determination.</p>
    </div>
`;
}

function databaseHtml(d) {
  const t = d.totals;
  return `
    <div class="grid cols-4">
      ${statCard("Obligated", money(t.obligated))}
      ${statCard("Awards", num(t.contracts))}
      ${statCard("Contractors", num(t.entities))}
      ${statCard("Notices pending", num(t.notices_pending))}
    </div>

    <div class="grid cols-2">
      <div class="card">
        <h2>Contractors by latest rating</h2>
        ${severityChart(d.severity, d.ratings)}
      </div>
      <div class="card">
        <h2>Signals by category</h2>
        ${categoryChart(d.categories)}
      </div>
    </div>

    <div class="card">
      <h2>Findings recorded per day</h2>
      ${sparkline(d.findings_by_day)}
    </div>

    <div class="card">
      <h2>Largest contractors screened</h2>
      ${barChart(d.top_entities, {
        label: "entity_name",
        value: "obligated",
        href: (r) => `#/entity/${encodeURIComponent(r.entity_key)}`,
        color: (r) => (r.severity ? `var(--${r.severity})` : "var(--info)"),
      })}
      <div class="legend">
        ${SEVERITIES.map(
          (s) => `<span class="item"><span class="dot" style="background:var(--${s})"></span>${esc(s)}</span>`
        ).join("")}
      </div>
    </div>

    <div class="card">
      <h2>Screens that produced this</h2>
      <div class="muted" style="font-size:12px;margin-bottom:10px">
        Everything above came from these runs. Open one to see what it read, or
        to remove it if it brought in contractors you did not mean to watch.</div>
      <div id="recent-runs" class="muted">Loading…</div>
    </div>

    <div class="card">
      <h2>Most recent findings</h2>
      ${entitiesTable(
        d.recent_findings.map((f) => ({
          entity_key: (f.entity || {}).key || (f.entity || {}).uei || (f.entity || {}).name,
          entity_name: (f.entity || {}).name,
          severity: f.severity,
          contract_count: (f.contracts || []).length,
          obligated: (f.contracts || []).reduce((a, c) => a + (c.award_amount || 0), 0),
          last_screened: f.generated_at,
        }))
      )}
    </div>`;
}

function renderFullDatabase(d) {
  view.innerHTML = `
    <div class="page-head">
      <h1>Overview</h1>
      <div class="sub">What has been screened, and what changed.</div>
    </div>
    ${aboutCard()}
    ${databaseHtml(d)}`;
  loadRecentRuns();
}

/* Everything screened, folded away until asked for, and only then fetched. */
function everythingSection(where) {
  return `<details class="everything" id="everything">
      <summary>Show everything screened ${esc(where)}</summary>
      <p class="muted" style="font-size:12.5px;margin:8px 0 0">Not only your own searches
        and screens: every contractor and finding recorded ${esc(where)}.</p>
      <div id="everything-body" class="muted" style="margin-top:10px">Loading…</div>
    </details>`;
}

function wireEverything() {
  const box = document.getElementById("everything");
  if (!box) return;
  box.addEventListener("toggle", async () => {
    if (!box.open || box.dataset.loaded) return;
    box.dataset.loaded = "1";
    const body = document.getElementById("everything-body");
    try {
      const d = await api("/v1/overview");
      const t = d.totals;
      if (!t.contracts && !t.entities && !t.notices_pending) {
        body.textContent = "Nothing has been screened here yet.";
        return;
      }
      body.classList.remove("muted");
      body.innerHTML = databaseHtml(d);
      loadRecentRuns();
    } catch (e) {
      body.textContent = e.message || String(e);
    }
  });
}

function startCard(title) {
  return `<div class="card">
      <h2>${esc(title)}</h2>
      <ul class="muted">
        <li><strong>One contractor:</strong> type its name in the search box at the top.
        Suggestions appear as you type; if it has not been screened, the results offer
        to screen it now.</li>
        <li><strong>Every contractor at an office or agency:</strong> search for the
        office's code (such as W912DY, N00019 or FA8650), AFWERX or AFRL, or the agency's
        name, open it, and press <em>Watch every contractor</em>.</li>
        <li><strong>An agency's largest awards, on a schedule:</strong> add it on the
        <a href="#/watchlists">Watchlists</a> page.</li>
        <li><strong>Companies you already follow:</strong> build a
        <a href="#/portfolio">portfolio</a>, and have changes emailed to you.</li>
      </ul>
      <p class="muted">A screen takes minutes, not seconds. The first one is a
      <strong>baseline</strong>: it records what each document looks like now. From the
      second on, findings are about what changed.</p>
    </div>`;
}

async function viewMyDashboard() {
  setBusy("Loading your dashboard…");
  const [act, mine] = await Promise.all([
    api("/v1/me/activity").catch(() => null), myPortfolios()]);
  const first = (account.name || "").trim().split(/\s+/)[0];
  const open = mine && mine.portfolios.find((p) => p.portfolio_id === mine.open);
  const others = mine ? mine.portfolios.length - (open ? 1 : 0) : 0;
  const nothing = !act || (!act.searches.length && !act.companies.length
                           && !act.screens.length);
  const where = account.workspace === "default" ? "on this site" : "in your workspace";

  view.innerHTML = `
   <div class="dash">
    <aside class="dash-aside">
      <div class="dash-frame" aria-hidden="true">
        <span class="corner tl"></span><span class="corner tr"></span>
        <span class="corner bl"></span><span class="corner br"></span>
        <div class="dash-globe" id="dash-globe"></div>
      </div>
      <p class="dash-credit">Developed by <a href="https://www.linkedin.com/in/julian-higgins/"
        target="_blank" rel="noopener noreferrer">Julian Higgins</a> | About <a
        href="https://concordnatsec.org/" target="_blank" rel="noopener noreferrer">Concord</a></p>
    </aside>
    <div class="dash-main">
    <div class="page-head">
      <h1>${first ? `Hello, ${esc(first)}` : "Your dashboard"}</h1>
      <div class="sub">What you have searched for, opened and screened.</div>
    </div>

    ${open ? `<div class="card">
      <h2>Your portfolio: ${esc(open.name)}</h2>
      <p class="muted">${open.companies === null ? "" : `${num(open.companies)} compan${
        open.companies === 1 ? "y" : "ies"}. `}${others ? `${num(others)} more saved to your
        account.` : ""}</p>
      <div class="actions"><a class="button primary" href="#/portfolio">Open the portfolio</a></div>
    </div>` : mine && mine.portfolios.length ? `<div class="card">
      <h2>Your portfolios</h2>
      <p class="muted">${num(mine.portfolios.length)} saved to your account; none is open.</p>
      <div class="actions"><a class="button" href="#/portfolio">Choose one</a></div>
    </div>` : ""}

    ${nothing ? startCard("Start here") : ""}

    ${act && act.searches.length ? `<div class="card">
      <h2>Your recent searches</h2>
      <ul class="chips" aria-label="Your recent searches">${act.searches.map((s) => `
        <li><a class="chip" href="#/search/${encodeURIComponent(s.query)}">${esc(s.query)}</a></li>`
      ).join("")}</ul>
    </div>` : ""}

    ${act && act.companies.length ? `<div class="card">
      <h2>Contractors you opened</h2>
      <div class="table-wrap"><table>
        <thead><tr><th>Contractor</th><th>Latest rating</th><th>You opened it</th></tr></thead>
        <tbody>${act.companies.map((c) => `<tr>
          <td>${linkEntity(c.key, c.name)}</td>
          <td>${ratingTag(c)}</td>
          <td>${day(c.at)}</td></tr>`).join("")}</tbody>
      </table></div>
    </div>` : ""}

    ${act && act.screens.length ? `<div class="card">
      <h2>Screens you started</h2>
      <div class="table-wrap"><table>
        <thead><tr><th>Screen</th><th>Status</th><th>Started</th></tr></thead>
        <tbody>${act.screens.map((r) => `<tr>
          <td>${r.status === "removed" ? esc(r.subject)
            : `<a href="#/screens/${encodeURIComponent(r.run_id)}">${esc(r.subject || r.run_id)}</a>`}</td>
          <td>${esc(r.status)}</td><td>${day(r.at)}</td></tr>`).join("")}</tbody>
      </table></div>
    </div>` : ""}

    ${nothing ? "" : `<p class="muted" style="font-size:12.5px">Only you see this list.
      <button type="button" class="linkish" id="activity-clear">Clear it</button></p>`}

    ${everythingSection(where)}
    </div>
   </div>`;

  // The aside is first in the markup so it stands above the lists on a
  // narrow window; on a wide one the grid puts it on the right.
  if (window.ContractGlobe) window.ContractGlobe.mount(document.getElementById("dash-globe"));
  wireEverything();
  const clear = document.getElementById("activity-clear");
  if (clear) {
    clear.onclick = async () => {
      if (!confirm("Clear your recent searches, and the lists of contractors you opened "
                   + "and screens you started? Nothing screened is removed.")) return;
      await apiSend("DELETE", "/v1/me/activity");
      recentCache = null;
      viewMyDashboard();
    };
  }
}

/* Signed out, on a site anyone can use. */
function viewWelcome() {
  const browserPortfolio = savedPortfolioKey();
  const closed = authStatus && authStatus.signup === "closed";
  view.innerHTML = `
    <section class="hero" aria-labelledby="welcome-title">
      <span class="corner tl" aria-hidden="true"></span><span class="corner tr" aria-hidden="true"></span>
      <span class="corner bl" aria-hidden="true"></span><span class="corner br" aria-hidden="true"></span>
      <div class="hero-globe" id="welcome-globe"></div>
      <h1 id="welcome-title">Contract Screener</h1>
      <p class="hero-sub">Companies that hold federal contracts, screened in public records
        for foreign ownership, control or influence and for risks to their intellectual
        property.</p>
      <form class="hero-search" id="welcome-search-form" role="search">
        <label class="hero-prompt" for="welcome-q">&gt;</label>
        <input id="welcome-q" type="search" autocomplete="off" spellcheck="false"
               placeholder="a contractor, an award, an officer, an agency or office"
               aria-label="Search contractors, awards, contracting officers, agencies and offices">
        <button type="submit" class="primary">Search</button>
      </form>
      <p class="hero-links">
        <button type="button" class="linkish" id="welcome-signin">Sign in</button>
        ${closed ? "" : `or <button type="button" class="linkish" id="welcome-signup">create an
          account</button>`}
        to keep your searches, portfolios, watchlists and alerts.</p>
    </section>

    ${browserPortfolio ? `<div class="card">
      <h2>Your portfolio in this browser</h2>
      <p class="muted">Saved in this browser only. Sign in and it is kept on your account.</p>
      <div class="actions"><a class="button" href="#/portfolio">Open it</a></div>
    </div>` : ""}

    ${aboutCard()}

    ${everythingSection("on this site")}`;

  // The same search as the header's: the results page, with every kind of match.
  document.getElementById("welcome-search-form").onsubmit = (e) => {
    e.preventDefault();
    const q = document.getElementById("welcome-q").value.trim();
    if (!q) { document.getElementById("welcome-q").focus(); return; }
    recentCache = null;
    location.hash = `#/search/${encodeURIComponent(q)}`;
  };
  if (window.ContractGlobe) window.ContractGlobe.mount(document.getElementById("welcome-globe"));
  document.getElementById("welcome-signin").onclick = () => openAccountDialog();
  const signup = document.getElementById("welcome-signup");
  if (signup) {
    signup.onclick = () => {
      openAccountDialog();
      setAccountMode("signup");
    };
  }
  wireEverything();
}

/* Loaded after the page so a slow history call cannot hold up the dashboard. */
function loadRecentRuns() {
  api("/v1/screens?limit=10").then((r) => {
    const box = document.getElementById("recent-runs");
    if (!box) return;
    const runs = r.runs || [];
    box.innerHTML = runs.length
      ? `<table><thead><tr><th>Subject</th><th>Status</th><th>Started</th></tr></thead>
         <tbody>${runs.map((run) => `
           <tr>
             <td><a href="#/screens/${encodeURIComponent(run.run_id)}">${esc(run.agency || run.run_id)}</a></td>
             <td>${esc(run.status || "")}</td>
             <td>${day(run.started_at)}</td>
           </tr>`).join("")}</tbody></table>`
      : "No screens recorded.";
  }).catch(() => {
    const box = document.getElementById("recent-runs");
    if (box) box.textContent = "Could not load the run history.";
  });
}

/* Search reads what the site has already read, so something it has never
 * looked at correctly matches nothing. Saying only that is a dead end: the
 * honest reply says what search covers, and offers the way in for each kind
 * of thing the words could be — a company to screen, or an office or agency to
 * open (offerScope asks whether the words name one). It used to speak only of
 * contractors, and offered to screen "Air Force Research Laboratory" as a
 * company (November 2026). */
function screenThisFirm(q, closeShown = false) {
  if (!q) {
    return `<div class="card"><div class="empty">Type a contractor, an award, a
      contracting officer, an agency or an office to search what this site has
      read.</div></div>`;
  }
  return `
    <div id="scope-match"></div>
    <div class="card">
      <h2>${closeShown ? "None of those?" : `Nothing here matches “${esc(q)}”`}</h2>
      <p class="muted">Search looks through what this site has already read: the
      contractors it has screened, their awards, the contracting officers named on
      them, and the agencies and offices that made them. Something it has never read
      does not appear yet.</p>
      <ul class="muted">
        <li><strong>A company:</strong> screen it now — this pulls its federal awards
        from USAspending and runs the full check.</li>
        <li><strong>A contracting office or an agency:</strong> find an office by its
        six-character code (such as W912DY, N00019 or FA8650) and an agency by the name
        its awards give it (such as Department of the Army). Either opens a page that
        watches every contractor it has awarded to.</li>
      </ul>
      <div class="actions">
        <button class="primary" id="screen-firm">Screen “${esc(q)}” as a company</button>
      </div>
      <p class="muted" id="screen-firm-status" style="margin-top:10px"></p>
    </div>`;
}

/* When the words name an office or agency the site can watch (an office code,
 * AFWERX or AFRL, or an agency its awards name), say so above the offer to
 * screen them as a company, with the way to its page. Nothing is started. */
async function offerScope(q) {
  const box = document.getElementById("scope-match");
  if (!box || !q || q.length < 2) return;
  let d;
  try {
    d = await api(`/v1/scopes/lookup?q=${encodeURIComponent(q)}`, { background: true });
  } catch {
    return;                                   // not an office or agency: the offer stands
  }
  const here = document.getElementById("scope-match");
  if (!here) return;                          // the reader has moved on
  const s = d.scope || {};
  here.innerHTML = `<div class="card">
      <h2>${esc(s.label || q)}</h2>
      <p class="muted">“${esc(q)}” is ${s.kind === "agency" ? "an agency"
        : "a contracting office"} this site can watch: every contractor it has awarded to,
      screened in turn, with alerts.${d.progress && d.progress.contractors
        ? ` ${num(d.progress.contractors)} of its contractors are on file here already.` : ""}</p>
      <div class="actions"><a class="button primary"
        href="#/scope/${encodeURIComponent(s.id)}">Open ${esc(s.label || q)}</a></div>
    </div>`;
}

/* A first screen runs at once. Running one again is the routine's job, at the
 * screening times — an admin can do it whenever they like. Said where "Run
 * now" is, for anyone it would make wait. */
function rerunNote() {
  const s = authStatus && authStatus.screening;
  if (!s || s.instant || !s.next) return "";
  return `<p class="muted" style="font-size:12.5px">A watchlist's first run starts at once.
    After that it re-runs at ${esc(s.times)}; "Run now" on one that has run before starts at
    the next of those, ${esc(s.next)}, unless an admin presses it.</p>`;
}

function wireScreenFirm(q) {
  const button = document.getElementById("screen-firm");
  if (!button) return;
  offerScope(q);
  const status = document.getElementById("screen-firm-status");
  button.onclick = async () => {
    button.disabled = true;
    status.textContent = "Starting…";
    try {
      const d = await apiPost("/v1/screens", {
        recipient: q, months_back: 12, max_awards: 25, max_entities: 3,
      });
      runScreenInRequest(d);
      status.innerHTML = d.status === "scheduled"
        ? `Screens run at ${esc(d.times)}; this one will start at ${esc(d.next)}.
           <a href="#/screens/${encodeURIComponent(d.run_id)}">Its page</a> shows when it
           has.`
        : `Screening started (run <span class="mono">${esc(d.run_id)}</span>).
        This takes minutes — the contractor appears in search once it finishes.
        ${d.execute ? `Keep this page open until it ends; it stops after
          ${num(Math.round(d.time_limit_seconds / 60))} minutes at most.` : ""}
        <a href="#/screens/${encodeURIComponent(d.run_id)}">Watch it</a>.`;
    } catch (e) {
      button.disabled = false;
      status.textContent = e.message || String(e);
    }
  };
}

const SEARCH_PAGE = 25;

/* Search is paged on the server. The "All" tab shows the first page of each
 * kind and links to that kind's own tab when there is more; a kind's tab pages
 * through every match with Previous / Next. The count says "25+" rather than
 * "25" when there is more — it used to count only the rows on screen, so a
 * search with hundreds of matches reported twenty-five. */
async function viewSearch(q, kind, offset) {
  kind = kind || "all";
  offset = Math.max(0, parseInt(offset, 10) || 0);
  document.getElementById("search-input").value = q;
  setBusy(`Searching for “${q}”…`);
  const d = await api(
    `/v1/search?q=${encodeURIComponent(q)}&kind=${encodeURIComponent(kind)}` +
    `&limit=${SEARCH_PAGE}&offset=${offset}`
  );
  const more = d.more || {};
  const anyMore = Object.values(more).some(Boolean);
  const searchHash = (k, off) =>
    `#/search/${encodeURIComponent(q)}/${k}${off ? `/${off}` : ""}`;

  const tabs = [
    ["all", "All"],
    ["entity", "Contractors"],
    ["contract", "Awards"],
    ["officer", "Officers"],
    ["agency", "Agencies"],
  ]
    .map(
      ([k, lbl]) =>
        `<button data-kind="${k}" class="${kind === k ? "active" : ""}">${lbl}</button>`
    )
    .join("");

  const shown =
    (d.entities || []).length + (d.contracts || []).length +
    (d.officers || []).length + (d.agencies || []).length;
  // Offered when no contractor has every word as typed: what the name may
  // mean all the same, apart from the matches (Store.search_entities_loosely).
  const closeEntities = d.close_entities || [];

  // On "All", a kind with more than one page links to its own tab.
  const seeAll = (key, k, label) =>
    kind === "all" && more[key]
      ? `<div class="actions"><a class="linkish" href="${searchHash(k)}">See all ${label} →</a></div>`
      : "";
  const section = (title, html, rows, key, k, label) =>
    rows && rows.length
      ? `<div class="card"><h2>${title}</h2>${html}${seeAll(key, k, label)}</div>`
      : "";

  // On a single kind's tab, page through every match.
  const pager = () => {
    if (kind === "all" || (!offset && !anyMore)) return "";
    const first = shown ? offset + 1 : offset;
    return `
      <div class="pager">
        <span class="muted">Showing ${num(first)}–${num(offset + shown)}${anyMore ? "" : " (end)"}</span>
        ${offset ? `<a class="linkish" href="${searchHash(kind, Math.max(0, offset - SEARCH_PAGE))}">← Previous</a>` : ""}
        ${anyMore ? `<a class="linkish" href="${searchHash(kind, offset + SEARCH_PAGE)}">Next →</a>` : ""}
      </div>`;
  };

  const count = offset
    ? `Page ${Math.floor(offset / SEARCH_PAGE) + 1}`
    : `${shown}${anyMore ? "+" : ""} match${shown === 1 && !anyMore ? "" : "es"}`;

  view.innerHTML = `
    <div class="page-head">
      <h1>${q ? `Results for “${esc(q)}”` : "Browse"}</h1>
      <div class="sub">${count}${q ? "" : " — largest first"}</div>
    </div>
    <div class="tabs">${tabs}</div>
    ${closeEntities.length ? `<div class="card"><h2>Close matches</h2>
      <p class="muted">No contractor here has every word of “${esc(q)}” as typed.
      These may be the one you mean: the same name written another way, without a word
      such as “Holdings”, or spelt slightly differently.</p>
      ${entitiesTable(closeEntities)}</div>` : ""}
    ${shown === 0 && !offset ? screenThisFirm(q, closeEntities.length > 0) : ""}
    ${section("Contractors", entitiesTable(d.entities || []), d.entities,
              "entities", "entity", "contractors")}
    ${section("Awards", contractsTable(d.contracts || []), d.contracts,
              "contracts", "contract", "awards")}
    ${section("Contracting officers", officersTable(d.officers || []), d.officers,
              "officers", "officer", "contracting officers")}
    ${section("Agencies", agenciesTable(d.agencies || []), d.agencies,
              "agencies", "agency", "agencies")}
    ${shown === 0 && offset ? `<div class="card empty">No more results on this page.</div>` : ""}
    ${pager()}`;

  view.querySelectorAll(".tabs button").forEach((b) => {
    b.onclick = () => {
      location.hash = searchHash(b.dataset.kind);
    };
  });
  wireScreenFirm(q);
}

/* A screen takes minutes, so starting one from the search page and being given
 * nothing to look at is its own dead end. */
let screenPollTimer = null;

async function viewScreen(runId) {
  if (screenPollTimer) clearTimeout(screenPollTimer);
  const d = await api(`/v1/screens/${encodeURIComponent(runId)}`);
  const running = d.status === "running" || d.status === "queued";
  const waiting = d.status === "scheduled";
  const stats = d.stats || {};

  view.innerHTML = `
    <div class="breadcrumb"><a href="#/">Overview</a> › Screen</div>
    <div class="page-head">
      <h1>${esc(d.agency || "Screen")}</h1>
      <div class="sub"><span class="mono">${esc(runId)}</span> · started ${day(d.started_at)}</div>
    </div>

    <div class="card">
      <h2>${waiting ? "Waiting for the next screening time" : esc(d.status || "unknown")}</h2>
      ${waiting && d.screening ? `<p class="muted">Screens run at ${esc(d.screening.times)}.
        This one starts at ${esc(d.screening.next)}; this page will show it running then.</p>`
        : ""}
      ${running
        ? `<p class="muted">Running. This page refreshes itself; a screen
           usually takes a few minutes.</p>
           <div class="code">${esc(d.progress || "starting…")}</div>`
        : ""}
      ${d.error ? `<div class="error"><strong>${esc(d.status)}</strong>
        <div class="muted" style="margin-top:6px">${esc(d.error)}</div></div>` : ""}
      ${!running && !waiting && !d.error
        ? `<p class="muted">Finished ${day(d.finished_at)}.</p>` : ""}
    </div>

    ${Object.keys(stats).length ? `
    <div class="grid cols-4">
      ${statCard(stats.scope ? "New awards read" : "Awards examined",
                 num(stats.awards_examined ?? stats.awards_indexed ?? 0))}
      ${statCard(stats.scope ? `Contractors screened, of ${num(stats.contractors ?? 0)}`
                             : "Contractors", num(stats.entities_screened))}
      ${statCard("Findings", num(stats.findings))}
      ${statCard("Notices pending", num(stats.notices_pending))}
    </div>` : ""}

    ${(stats.notes || []).length ? `
    <div class="card">
      <h2>${stats.scope ? "How the watch stands" : "What the run could not read"}</h2>
      <ul class="muted" style="font-size:13px">
        ${stats.notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul>
    </div>` : ""}

    ${!running && !waiting ? `
    <div class="card">
      <h2>Remove this screen</h2>
      <p class="muted">Everything this run put on the dashboard — its awards,
      findings and pending notices — goes with it. Useful when a screen brought
      in contractors you did not mean to watch. Stored document revisions are
      shared between screens and are left alone.</p>
      <div class="actions">
        <button class="ghost" id="screen-remove">Remove this screen's data</button>
      </div>
      <p class="muted" id="screen-remove-status" style="margin-top:10px"></p>
    </div>` : ""}

    ${!running ? `<div class="actions">
      <a class="linkish" href="#/">Back to the overview</a></div>` : ""}`;

  wireScreenRemove(runId);
  // Outside the router, so its errors are handled here: one for a page the
  // reader has since left is dropped like any other (showError).
  const poll = () => viewScreen(runId).catch(showError);
  if (running) screenPollTimer = setTimeout(poll, 5000);
  else if (waiting) screenPollTimer = setTimeout(poll, 60000);
}

/* Two steps on purpose: the first shows what would go, the second does it.
 * The counts are the only way to tell a stray screen from the run holding a
 * quarter's work, and this cannot be undone. */
function wireScreenRemove(runId) {
  const button = document.getElementById("screen-remove");
  if (!button) return;
  const status = document.getElementById("screen-remove-status");
  let confirmed = false;

  button.onclick = async () => {
    try {
      if (!confirmed) {
        const d = await apiSend("DELETE", `/v1/screens/${encodeURIComponent(runId)}`);
        const counts = d.would_remove || {};
        const parts = Object.entries(counts)
          .filter(([, n]) => n > 0)
          .map(([k, n]) => `${num(n)} ${k.replace(/_/g, " ")}`);
        status.textContent = parts.length
          ? `This will delete ${parts.join(", ")}. It cannot be undone — click again to confirm.`
          : "This run recorded nothing. Click again to remove the run itself.";
        button.textContent = "Confirm removal";
        confirmed = true;
        return;
      }
      await apiSend("DELETE", `/v1/screens/${encodeURIComponent(runId)}?confirm=true`);
      location.hash = "#/";
    } catch (e) {
      status.textContent = e.message || String(e);
    }
  };
}

async function viewEntity(key, params) {
  setBusy("Loading contractor…");
  const awardsFrom = pageParam(params, "awards");
  const [d, docs, verdicts, identity] = await Promise.all([
    // Nothing recorded is an answer, not a failure: a company named in a
    // portfolio but never screened still has a page — see viewUnscreened.
    api(`/v1/entities/${encodeURIComponent(key)}?offset=${awardsFrom}`)
      .catch((e) => { if (e.status === 404) return null; throw e; }),
    api(`/v1/documents?entity_key=${encodeURIComponent(key)}`).catch(() => ({ documents: [] })),
    api(`/v1/entities/${encodeURIComponent(key)}/dispositions`)
      .catch(() => ({ dispositions: {} })),
    api(`/v1/entities/${encodeURIComponent(key)}/identity`).catch(() => null),
  ]);
  if (!d) return viewUnscreened(key, identity);
  // Opened by the name typed into a portfolio, but screened under its UEI:
  // go to the page everything else is filed against.
  if (d.entity_key && d.entity_key !== key.toUpperCase()) {
    location.replace(`#/entity/${encodeURIComponent(d.entity_key)}`);
    return;
  }
  d.documents = docs.documents || [];
  d.dispositions = verdicts.dispositions || {};
  d.identity = identity;
  const e = d.entity || {};
  const f = d.latest_finding;

  const history = (d.history || []).map((h) => ({
    day: day(h.created_at),
    n: SEVERITIES.length - SEVERITIES.indexOf(h.severity),
  }));

  view.innerHTML = `
    <div class="breadcrumb"><a href="#/">Overview</a> › Contractor</div>
    <div class="page-head">
      <h1>${esc(e.name || key)}</h1>
      <div class="sub">
        ${f ? sevTag(f.severity) + ` score ${esc((f.total_score ?? 0).toFixed ? f.total_score.toFixed(1) : f.total_score)}` : ratingTag(d.rating)}
        ${f && f.current_rules === false
          ? ' <span class="muted">(made under earlier screening rules: screen it again for '
            + "today's)</span>" : ""}
        ${e.uei ? ` · UEI <span class="mono">${esc(e.uei)}</span>` : ""}
        ${e.cik ? ` · CIK <span class="mono">${esc(e.cik)}</span>` : ""}
        ${e.cage ? ` · CAGE <span class="mono">${esc(e.cage)}</span>` : ""}
      </div>
    </div>

    <div class="grid cols-3">
      ${statCard("Obligated", money(d.obligated))}
      ${statCard("Awards", num(d.contract_count ?? (d.contracts || []).length))}
      ${statCard("Screens", num((d.history || []).length))}
    </div>

    ${(e.countries || []).length || (e.domains || []).length ? `<div class="card">
      <h3>Registration</h3>
      ${(e.countries || []).map((c) => `<span class="pill">${esc(c)}</span>`).join("")}
      ${(e.domains || []).map((c) => `<span class="pill">${esc(c)}</span>`).join("")}
      ${e.parent_name ? `<span class="pill">parent: ${esc(e.parent_name)}</span>` : ""}
    </div>` : ""}

    ${identityCard(d.identity, key)}

    ${formdPlaceholder()}

    ${peoplePlaceholder()}

    ${vehiclesPlaceholder()}

    ${f ? `<div class="card"><h2>Signals</h2>
      <div class="muted" style="font-size:12px;margin-bottom:10px">
        Marking these is what makes rule weights measurable rather than assumed —
        see <a href="#/rules">rule precision</a>.</div>
      ${signalsFinanceFolded(f.signals, { entityKey: key, dispositions: d.dispositions })}</div>` : ""}

    ${f && f.coverage && Object.keys(f.coverage).length
      ? coverageCard(f.coverage, (f.entity || {}).sec_note) : ""}

    ${history.length > 1 ? `<div class="card">
      <h2>Severity over time</h2>
      <div class="muted" style="font-size:12px;margin-bottom:8px">
        Higher is worse. Each point is one screen.</div>
      ${sparkline(history)}
    </div>` : ""}

    ${financePlaceholder()}

    <div class="card">
      <h2>Source documents</h2>
      <div class="muted" style="font-size:12px;margin-bottom:10px">
        What the screen read. Documents with more than one revision can be
        diffed — that is where a change actually shows itself.</div>
      ${documentsTable(d.documents || [], key)}
    </div>

    ${addToPortfolioButton([key], "Watch this contractor on your dashboard.")}

    ${recordChanges(d.record_changes || [], d.entity_key || key.toUpperCase())}

    <div class="card" id="awards">
      <h2>Awards</h2>
      ${contractsTable(d.contracts || [])}
      ${listPager(d.contracts_offset, (d.contracts || []).length, d.contracts_more,
                  d.contract_count, "awards",
                  (off) => `#/entity/${encodeURIComponent(key)}${off ? `?awards=${off}` : ""}`)}
    </div>`;

  wireVerdicts(view, key, f ? f.run_id : "");
  wireIdentity(view, key);
  wireAddToPortfolio();
  // After the page is drawn: a company's first Form D check reads each of its
  // filings from EDGAR, and the rest of the page should not wait for that.
  loadFormD(key, e.name || key);
  loadPeople(key);
  loadFinancials(key);
  loadVehicles(key);
}

/* A company someone put in a portfolio by name, which this database has never
 * screened. It used to have no page at all — the portfolio linked to an error —
 * which made the one thing that needs no screen, picking its SEC record to
 * watch its fundraising, impossible for exactly the companies it is for. */
async function viewUnscreened(key, identity) {
  let name = (identity && identity.entity_name) || "";
  let inPortfolio = false;
  const saved = savedPortfolioKey();
  if (saved) {
    try {
      const p = await apiPost("/v1/portfolio", { key: saved });
      const row = p.companies.find(
        (c) => (c.entity_key || "").toUpperCase() === key.toUpperCase());
      if (row) {
        inPortfolio = true;
        name = name || row.entity_name;
      }
    } catch { /* the page works without the portfolio */ }
  }
  name = name || key;

  view.innerHTML = `
    <div class="breadcrumb"><a href="#/">Overview</a> ›
      ${inPortfolio ? '<a href="#/portfolio">Portfolio</a> › ' : ""}Contractor</div>
    <div class="page-head">
      <h1>${esc(name)}</h1>
      <div class="sub"><span class="pill">not screened here</span>
        ${inPortfolio ? " · in your portfolio" : ""}</div>
    </div>

    <div class="card">
      <h2>Not screened on this site yet</h2>
      <p class="muted">Nothing is stored here about this company's federal awards. You
      can still pick its SEC record below and be told when it raises money — that
      needs no screen. To pull its awards from USAspending and run the full check,
      screen it; that takes a few minutes.</p>
      <div class="actions">
        <button class="primary" id="screen-firm">Screen “${esc(name)}”</button>
      </div>
      <p class="muted" id="screen-firm-status" style="margin-top:10px"></p>
    </div>

    ${identity ? identityCard(identity, key) : ""}

    ${formdPlaceholder()}

    ${peoplePlaceholder()}

    ${vehiclesPlaceholder()}

    ${financePlaceholder()}

    ${inPortfolio ? "" : addToPortfolioButton([key], "Watch this company on your dashboard.")}`;

  wireScreenFirm(name);
  wireIdentity(view, key);
  wireAddToPortfolio();
  loadFormD(key, name);
  loadPeople(key);
  loadFinancials(key);
  loadVehicles(key);
}

/* ------------------------------ investment funds named after a contractor */

/* A private company's shares change hands without the company filing a thing.
 * What is filed is the fund set up to buy them — "Moringa x Anduril LLC" — and
 * its Form D says how much was pooled, from how many investors, and who runs
 * it. The fund is tied to the contractor by its name and nothing else, so the
 * words to match are the reader's to choose, every result is a lead rather
 * than a fact, and any fund can be marked as unrelated. */
const VEHICLES_TITLE = "Money pooled to invest in this company";

function vehiclesPlaceholder() {
  return `<div class="card" id="vehicles-card"><h2>${VEHICLES_TITLE}</h2>
    <p class="muted">Checking…</p></div>`;
}

async function loadVehicles(key) {
  const card = document.getElementById("vehicles-card");
  if (!card) return;
  try {
    drawVehicles(card, key, await api(`/v1/entities/${encodeURIComponent(key)}/vehicles`));
  } catch (e) {
    card.innerHTML = `<h2>${VEHICLES_TITLE}</h2><p class="muted">${esc(e.message || String(e))}</p>`;
  }
}

/* What the firm managing a fund says about it on its own Form ADV. Shown only
 * when a firm's filing lists a fund of exactly this name — or the company this
 * fund is one series of, in which case the firm's figure covers every series
 * together and the sentence has to say so. */
function outsideUs(e, whole) {
  if (e.non_us_pct === null || e.non_us_pct === undefined) {
    return `The firm gives no figure for how much of ${whole} is owned outside the U.S.`;
  }
  return `The firm reports <strong>${num(e.non_us_pct)}%</strong> of ${whole} owned by
    people and organisations outside the U.S.`;
}

function firmLink(e) {
  return `<a href="#/adviser/${esc(e.crd)}">${esc(e.firm)}</a>`;
}

function managedBy(f) {
  const line = (html) => `<div style="font-size:12px;margin-top:4px;padding-left:8px;
    border-left:2px solid var(--accent)">${html}</div>`;
  const filed = (e) => `<span class="muted">(its Form ADV of ${esc(e.filing_date || "unknown date")})</span>`;
  if ((f.reported || []).length) {
    return f.reported.map((e) => line(`Managed by ${firmLink(e)}.
      ${outsideUs(e, "this fund")} ${filed(e)}`)).join("");
  }
  return (f.reported_parent || []).map((e) => line(`One series of ${esc(e.name)}, which
    ${firmLink(e)} manages. ${outsideUs(e,
      "that whole company (all of its series together, not this one alone)")}
    ${filed(e)}`)).join("");
}

function managersSection(d) {
  if (!d.vehicles.length && !d.reported_only.length) return "";
  const counted = (m) => [
    m.funds ? `Lists ${num(m.funds)} of these funds by name.` : "",
    m.series ? `Lists the company that ${num(m.series)} of these funds
      ${m.series === 1 ? "is a series" : "are series"} of.` : "",
    m.only ? `Lists ${num(m.only)} more fund${m.only === 1 ? "" : "s"} named after this
      company, with no Form D found under the same name.` : "",
  ].filter(Boolean).join(" ");
  return `
    <h3 style="margin-top:18px">Who manages these funds</h3>
    <p class="muted" style="font-size:12.5px">A fund's own filing names its officers, not the
    investment firm behind it. The firm says so itself: an investment firm that reports to
    the SEC lists every fund it manages on its <strong>Form ADV</strong>, with the share of
    each owned outside the United States. <strong>A firm is named here only when its own
    Form ADV lists the fund by exactly this name</strong> — never because the names look
    alike.</p>

    ${d.managers.length ? `<table>
      <thead><tr><th>Investment firm</th><th>What its Form ADV lists</th><th></th></tr></thead>
      <tbody>${d.managers.map((m) => `<tr>
        <td><a href="#/adviser/${esc(m.crd)}">${esc(m.name)}</a>
          <div class="muted" style="font-size:11.5px">CRD ${esc(m.crd)}
            · Form ADV of ${esc(m.filing_date || "unknown date")}</div></td>
        <td>${counted(m)}</td>
        <td style="text-align:right;white-space:nowrap">
          <button class="vm-watch" data-crd="${esc(m.crd)}" data-name="${esc(m.name)}"
            title="Add this firm to your portfolio, so its email list hears when the firm's Form ADV changes">Watch this firm</button></td>
      </tr>`).join("")}</tbody></table>` : ""}

    ${d.reported_only.length ? `<p class="muted" style="font-size:12.5px">Also on a firm's
      Form ADV, with no Form D found under the same name:
      ${d.reported_only.map((e) => `<strong>${esc(e.name)}</strong> (${firmLink(e)}${
        e.non_us_pct === null || e.non_us_pct === undefined ? ""
          : `, ${num(e.non_us_pct)}% owned outside the U.S.`})`).join("; ")}.</p>` : ""}

    <div class="actions">
      <button id="vm-find">${d.managers.length ? "Look again for the firms that manage them"
        : "Look for the firms that manage them"}</button>
      <span class="muted" id="vm-status" style="font-size:12.5px;align-self:center"></span>
    </div>
    <p class="muted" style="font-size:12px">Looks in the SEC's adviser database for the
    companies and officers named on these funds' filings, then reads each likely firm's Form
    ADV, which takes a few seconds a firm. Form ADV is refiled once a year, so a fund set up
    since a firm's last filing is not on it yet: no match here does not mean no manager.</p>

    <label class="field" style="display:block;font-size:12.5px">Know which firm it is? Check its
      Form ADV directly
      <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:4px">
        <input id="vm-q" placeholder="Firm name, e.g. Manhattan West"
          style="flex:1;min-width:200px;padding:8px;border:1px solid var(--border);
          border-radius:8px;background:var(--surface-2);color:var(--text)">
        <button id="vm-search">Search firms</button>
      </div></label>
    <div id="vm-results" class="muted" style="font-size:12.5px"></div>`;
}

function vehicleRow(f) {
  const latest = f.latest || {};
  const facts = latest.facts;
  const people = facts ? (facts.people || []) : [];
  const shown = people.slice(0, 2).map((p) =>
    `${esc(p.name)}${p.role ? ` <span class="muted">(${esc(p.role)})</span>` : ""}${
      p.outside_us ? ` <span class="pill warn">${esc(p.place || "outside the U.S.")}</span>` : ""}`);
  const raised = !facts ? '<span class="muted">not read yet</span>'
    : facts.read_ok === false ? '<span class="muted">unreadable</span>'
    : facts.amount_sold ? `<strong>${money(facts.amount_sold)}</strong>` : "none yet";
  return `<tr>
    <td>${esc(f.name)}
      ${facts && facts.outside_us ? `<span class="pill warn">based in ${esc(facts.place || "another country")}</span>` : ""}
      <div class="muted" style="font-size:11.5px">${num(f.filings)} filing${f.filings === 1 ? "" : "s"}
        since ${esc(f.first_filed)}</div>
      ${managedBy(f)}</td>
    <td>${esc(latest.filed || "—")}<div class="muted" style="font-size:11.5px">${
      latest.form === "D/A" ? "update to an earlier notice" : "new notice"}</div></td>
    <td class="num">${raised}</td>
    <td class="num">${facts && facts.investors !== null && facts.investors !== undefined ? num(facts.investors) : "—"}</td>
    <td style="font-size:12.5px">${shown.join("<br>") || "—"}${
      people.length > 2 ? `<div class="muted">and ${people.length - 2} more</div>` : ""}</td>
    <td style="white-space:nowrap;text-align:right">
      <a class="linkish" href="${esc(latest.url || f.url)}" target="_blank" rel="noopener noreferrer">Open →</a>
      <button class="ghost vh-unrelated" data-cik="${esc(f.cik)}"
        title="This fund has nothing to do with this contractor; hide it and never alert on it"
        style="margin-left:6px">Not related</button></td>
  </tr>`;
}

/* Looking a name up is one request for the names and then one per handful of
 * funds, each a few seconds, drawn as it arrives. A company like Anduril has
 * eighty of these funds and each costs two requests to EDGAR; done in one go
 * the card sat on "Asking EDGAR…" for a minute and a half. */
const VEHICLE_STEPS = 4;

async function vehicleSteps(card, key, first, waiting) {
  const url = `/v1/entities/${encodeURIComponent(key)}/vehicles`;
  const left = (d) => d.pending_names.length + d.unread;
  let d = null;
  drawBusy(card, waiting);
  try {
    d = await apiPost(url, first);
    // Stop when nothing is left, when a step read nothing (EDGAR is failing
    // on what remains), or when the reader has moved to another page.
    let before = Infinity;
    for (let step = first.more ? 1 : 0;
      step < VEHICLE_STEPS && left(d) && left(d) < before && card.isConnected; step++) {
      before = left(d);
      drawVehicles(card, key, d, `Reading what each fund filed — ${num(before)} to go…`);
      d = await apiPost(url, { more: true });
    }
    drawVehicles(card, key, d);
  } catch (e) {
    if (d) drawVehicles(card, key, d);
    else card.querySelectorAll("button, input").forEach((el) => { el.disabled = false; });
    const status = card.querySelector("#vh-status");
    if (status) status.innerHTML = `<span class="error">${esc(e.message || String(e))}</span>`;
  }
}

/* The day a watch began is kept in UTC, which in a U.S. evening is already
 * tomorrow: "files from 2026-10-08 on", read on the 7th, looks like a mistake.
 * A date is only shown once it is in the past where the reader is. */
function sinceWords(day) {
  const here = new Date();
  const today = `${here.getFullYear()}-${String(here.getMonth() + 1).padStart(2, "0")}-${
    String(here.getDate()).padStart(2, "0")}`;
  return day && day < today ? `from ${esc(day)} on` : "from now on";
}

function drawBusy(card, text, where = "#vh-status") {
  const status = card.querySelector(where) || card.querySelector("#vh-status");
  if (status) status.textContent = text;
  card.querySelectorAll("button, input").forEach((el) => { el.disabled = true; });
}

/* Finding the managers: one request for which firms are worth reading, then
 * one per firm, because reading a firm's Form ADV is a download of up to 40 MB.
 * `firms` given means a person chose the firm, and nothing is looked up. */
async function managerSteps(card, key, firms = null) {
  const url = `/v1/entities/${encodeURIComponent(key)}/vehicles/managers`;
  const at = "#vm-status";
  const chosen = firms && firms.length === 1 ? firms[0].name : "";
  let d = null;
  let note = "";
  drawBusy(card, chosen ? `Reading the Form ADV of ${chosen}…`
    : "Looking in the SEC's adviser database for the firms and officers named on these funds…", at);
  try {
    if (!firms) {
      d = await apiPost(url, { find: true });
      firms = d.candidates || [];
    }
    let listing = 0;
    let unreadable = 0;
    for (let i = 0; i < firms.length && card.isConnected; i++) {
      const doing = `Reading the Form ADV of ${firms[i].name} (${i + 1} of ${firms.length})…`;
      if (d) drawVehicles(card, key, d, doing, at); else drawBusy(card, doing, at);
      d = await apiPost(url, { check: firms[i].crd });
      if (!d.checked.funds_read) unreadable++;
      else if (d.checked.lists) listing++;
    }
    const none = firms.length - listing - unreadable;
    if (chosen) {
      note = listing ? `${chosen}'s Form ADV lists funds named here — see the table above.`
        : unreadable ? `${chosen}'s Form ADV could not be read here.`
          : `${chosen}'s Form ADV does not list a fund under any of these names.`;
    } else {
      note = !firms.length
        ? "No investment firm was found under the names on these funds' filings."
        : `Read the Form ADV of ${num(firms.length)} firm${firms.length === 1 ? "" : "s"}: `
          + `${num(listing)} list${listing === 1 ? "s" : ""} these funds`
          + (none ? `, ${num(none)} ${none === 1 ? "does" : "do"} not` : "")
          + (unreadable ? `, and ${num(unreadable)} could not be read here` : "") + ".";
    }
  } catch (e) {
    note = e.message || String(e);
  }
  if (d) drawVehicles(card, key, d);
  else card.querySelectorAll("button, input").forEach((el) => { el.disabled = false; });
  const status = card.querySelector(at);
  if (status) status.textContent = note;
}

/* The fallback when the lookup finds nothing: the reader names the firm. It is
 * checked the same way — its Form ADV either lists these funds or it does not. */
function wireManagerSearch(card, key) {
  const input = card.querySelector("#vm-q");
  const out = card.querySelector("#vm-results");
  const search = async () => {
    const q = input.value.trim();
    if (q.length < 2) return;
    out.textContent = "Searching the SEC's adviser database…";
    try {
      const d = await api(`/v1/advisers/search?q=${encodeURIComponent(q)}`);
      if (!d.firms.length) {
        out.textContent = d.detail || "No registered investment firm by that name.";
        return;
      }
      out.innerHTML = `<table><tbody>${d.firms.map((f) => `
        <tr><td>${esc(f.name)} <span class="muted" style="font-size:12px">· CRD ${esc(f.crd)}${
          f.status ? " · " + esc(f.status.toLowerCase()) : ""}</span></td>
        <td style="text-align:right"><button class="vm-check" data-crd="${esc(f.crd)}"
          data-name="${esc(f.name)}">Check its Form ADV</button></td></tr>`).join("")}
        </tbody></table>`;
      out.querySelectorAll(".vm-check").forEach((b) => {
        b.onclick = () => managerSteps(card, key, [{ crd: b.dataset.crd, name: b.dataset.name }]);
      });
    } catch (e) {
      out.textContent = e.message || String(e);
    }
  };
  card.querySelector("#vm-search").onclick = search;
  input.onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); search(); } };
}

function drawVehicles(card, key, d, busy = "", busyAt = "#vh-status") {
  const w = d.watch;
  const t = d.totals || {};
  const phrase = w ? w.phrase : d.suggested_phrase;
  const through = d.index_through
    ? `${d.index_through.slice(0, 4)}-${d.index_through.slice(4, 6)}-${d.index_through.slice(6)}` : "";
  const found = (t.funds || 0) + d.pending_names.length;
  const unreadYet = d.pending_names.length + (d.unread || 0);

  card.innerHTML = `
    <h2>${VEHICLES_TITLE}</h2>
    <p class="muted">When shares in a private company change hands, the company itself
    files nothing. What is filed is the <strong>investment fund set up to buy them</strong>:
    a small entity, usually named after the company, that collects money from a group of
    investors. Each files a Form D saying how much it raised, from how many investors,
    and who runs it.</p>
    <p class="muted" style="font-size:12.5px"><strong>The only link to this contractor is
    the fund's name.</strong> The filing does not say what the fund invests in, so each of
    these is a lead to check, not a finding. Mark any that has nothing to do with this
    company as “Not related”.</p>

    <label class="field" style="display:block;font-size:12.5px">Words to look for in a fund's name
      <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:4px">
        <input id="vh-phrase" value="${esc(phrase)}"
          style="flex:1;min-width:200px;padding:8px;border:1px solid var(--border);
          border-radius:8px;background:var(--surface-2);color:var(--text)">
        <button id="vh-look" ${w ? "" : 'class="primary"'}>${w ? "Look again" : "Look on EDGAR"}</button>
      </div></label>
    <p class="muted" style="font-size:12px">Use the name people call the company by. Shorter
    finds more: “Anduril” rather than “Anduril Industries”. The names come back first; what
    each fund filed is then read a few at a time.</p>
    <p class="muted" id="vh-status" style="font-size:12.5px"></p>

    ${w && w.looked_at ? `
      <p>${found
        ? `<strong>${w.more_exist ? "At least " : ""}${num(found)}</strong>
           fund${found === 1 ? "" : "s"} named after “${esc(w.phrase)}”
           ${found === 1 ? "has" : "have"} filed with the
           SEC${w.more_exist ? " (EDGAR's name lookup returns ten at a time, so there may be more)" : ""}.
           ${t.read ? `${unreadYet
               ? `The latest notices of the ${num(t.read)} read so far report`
               : (found === 1 ? "Its latest notice reports" : "Their latest notices report")}
             <strong>${money(t.raised)}</strong> raised from ${num(t.investors)}
             investor${t.investors === 1 ? "" : "s"}.` : ""}
           ${t.abroad ? `<span class="pill warn">${num(t.abroad)} based or run from outside the U.S.</span>` : ""}
           ${t.reported ? `${num(t.reported)} ${t.reported === 1 ? "is" : "are"} on the Form ADV
             of the investment firm that manages ${t.reported === 1 ? "it" : "them"}; what the
             firm reports is noted under each.` : ""}`
        : `No fund named after “${esc(w.phrase)}” has filed with the SEC, as far as EDGAR's
           name lookup shows.`}</p>

      ${d.vehicles.length ? `<table>
        <thead><tr><th>Fund</th><th>Latest notice</th><th class="num">Raised</th>
          <th class="num">Investors</th><th>Run by</th><th></th></tr></thead>
        <tbody>${d.vehicles.map(vehicleRow).join("")}</tbody></table>` : ""}

      ${d.pending_names.length ? `<p class="muted" style="font-size:12.5px;margin-top:10px">
        <strong>${num(d.pending_names.length)} more</strong> found by name, not read yet:
        ${d.pending_names.slice(0, 6).map((p) => esc(p.name)).join("; ")}${
          d.pending_names.length > 6 ? "; …" : ""}</p>` : ""}
      ${unreadYet ? `<div class="actions"><button id="vh-more">Read the next ${
          num(Math.min(VEHICLE_STEPS * 6, unreadYet))}</button></div>` : ""}

      ${d.same_name.length ? `<p class="muted" style="font-size:12.5px">Left out of the list:
        ${d.same_name.map((s) => `<a class="linkish" href="${esc(s.url)}" target="_blank"
          rel="noopener noreferrer">${esc(s.name)}</a>`).join(", ")}, which
        ${d.same_name.length === 1 ? "has" : "have"} this company's own name and so
        ${d.same_name.length === 1 ? "is" : "are"} most likely the company itself rather than a
        fund. Its own fundraising is followed in the card above, once its SEC record is
        picked there.</p>` : ""}

      ${managersSection(d)}

      <div class="actions" style="margin-top:12px">
        <button id="vh-watch" class="${w.watching ? "" : "primary"}">${
          w.watching ? "Stop alerts for new funds" : "Alert me when a new one files"}</button>
        <span class="muted" style="font-size:12.5px;align-self:center">${
          w.watching
            ? `The portfolio's email list is told about any fund named after “${esc(w.phrase)}”
               that files ${sinceWords(w.watching_since)}, and about what the firms managing
               these funds change about them on a new Form ADV.`
            : "Sends to the email list of any portfolio this contractor is in. Past filings are never sent."}</span>
      </div>
      <p class="muted" style="font-size:12px">New filings are picked up from EDGAR's daily list
        of every filing${through ? `, read up to ${esc(through)}` : ""}.</p>

      ${d.unrelated.length ? `<p class="muted" style="font-size:12.5px">Marked not related:
        ${d.unrelated.map((u) => `${esc(u.name)}
          <button class="ghost vh-related" data-cik="${esc(u.cik)}">undo</button>`).join(" · ")}</p>` : ""}
    ` : ""}`;

  if (busy) { drawBusy(card, busy, busyAt); return; }

  const find = card.querySelector("#vm-find");
  if (find) {
    find.onclick = () => managerSteps(card, key);
    wireManagerSearch(card, key);
    card.querySelectorAll(".vm-watch").forEach((b) => {
      b.onclick = async () => {
        b.disabled = true;
        const firm = `CRD:${b.dataset.crd}`;
        try {
          const r = await apiPost("/v1/portfolio/edit", {
            key: savedPortfolioKey(), add: [firm], names: { [firm]: b.dataset.name },
          });
          await portfolioChanged(r.key);
          b.outerHTML = '<a href="#/portfolio">In your portfolio →</a>';
        } catch (e) {
          b.disabled = false;
          card.querySelector("#vm-status").textContent = e.message || String(e);
        }
      };
    });
  }

  // A decision recorded, not a look: one request, nothing read from EDGAR.
  const send = async (body) => {
    drawBusy(card, "");
    try {
      drawVehicles(card, key, await apiPost(`/v1/entities/${encodeURIComponent(key)}/vehicles`, body));
    } catch (e) {
      card.querySelectorAll("button, input").forEach((el) => { el.disabled = false; });
      card.querySelector("#vh-status").innerHTML =
        `<span class="error">${esc(e.message || String(e))}</span>`;
    }
  };
  const typed = () => card.querySelector("#vh-phrase").value.trim();

  card.querySelector("#vh-look").onclick = () =>
    vehicleSteps(card, key, { look: true, phrase: typed() },
      "Asking EDGAR which funds carry this name…");
  card.querySelector("#vh-phrase").onkeydown = (e) => {
    if (e.key === "Enter") { e.preventDefault(); card.querySelector("#vh-look").click(); }
  };
  const more = card.querySelector("#vh-more");
  if (more) more.onclick = () => vehicleSteps(card, key, { more: true }, "Reading more…");
  const watch = card.querySelector("#vh-watch");
  if (watch) watch.onclick = () => send({ watching: !w.watching });
  card.querySelectorAll(".vh-unrelated").forEach((b) => {
    b.onclick = () => send({ unrelated: b.dataset.cik });
  });
  card.querySelectorAll(".vh-related").forEach((b) => {
    b.onclick = () => send({ related: b.dataset.cik });
  });
}

/* --------------------------------------------- a contractor's own Form D */

/* Form D is the notice a company files when it raises money privately — the
 * contractor's own record, where Form ADV is the investment firms'. It is only
 * read once a person has picked which SEC filer the contractor is: EDGAR's
 * name list mixes in investment vehicles that merely bought shares in a
 * company, and a wrong pick would put their fundraising under this name. */
const FORMD_TITLE = "Private fundraising (SEC Form D)";

function formdPlaceholder() {
  return `<div class="card" id="formd-card"><h2>${FORMD_TITLE}</h2>
    <p class="muted">Checking…</p></div>`;
}

/* ----------------------------------------------------- the company's finances
 * The last screen's reading of its statements (or Form D record) for how
 * likely it is to need money soon (financials.py). A forecast, on the site
 * only. */
const FINANCE_TITLE = "The company's finances";

/* Folded away, lower on the page: a forecast weighs less than what the
 * filings say (asked for, November 2026). The line beside the title says
 * whether opening it is worth it. */
function financePlaceholder() {
  return `<details class="card fold" id="finance-card">
    <summary><h2>${FINANCE_TITLE}</h2> <span class="muted fold-gist">checking…</span></summary>
    <div class="fold-body"></div></details>`;
}

function financeGist(d) {
  if (!d.read) return "not read yet";
  const found = d.indicators || [];
  if (!found.length) return "nothing suggests it needs money soon";
  const top = SEVERITIES.find((sev) => found.some((i) => i.level === sev)) || "low";
  return `${num(found.length)} sign${found.length === 1 ? "" : "s"} it may need money
    soon · at most ${top}`;
}

async function loadFinancials(key) {
  const card = document.getElementById("finance-card");
  if (!card) return;
  const gist = card.querySelector(".fold-gist"), body = card.querySelector(".fold-body");
  let d;
  try {
    d = await api(`/v1/entities/${encodeURIComponent(key)}/financials`);
  } catch (e) {
    gist.textContent = "could not be loaded";
    body.innerHTML = `<p class="muted">${esc(e.message || String(e))}</p>`;
    return;
  }
  gist.textContent = financeGist(d).replace(/\s+/g, " ");
  body.innerHTML = financeBody(d);
}

function times(v) {
  return v === null || v === undefined ? "—" : `${Number(v).toFixed(1)}x`;
}

/* money(), with a minus sign: earnings and cash flow can be negative. */
function signedMoney(v) {
  return v < 0 ? `−${money(-v)}` : money(v);
}

function financeRows(r, s) {
  const rows = [
    ["Cash and short-term investments", r.cash != null ? signedMoney(r.cash) : "—",
     "What it holds that is cash, or nearly.", ""],
    ["Cash runway", r.runway_months != null ? `about ${num(Math.round(r.runway_months))} months`
       : (r.free_cash_flow != null ? "not burning cash" : "—"),
     "How long the cash lasts at last year's spending beyond its income.",
     "Under 12 months: money needed within the year."],
    ["Current ratio", times(r.current_ratio),
     "What turns to cash within a year, against what it owes within a year.",
     "Below 1: relies on new money or credit."],
    ["Total debt", r.total_debt != null ? signedMoney(r.total_debt) : "—", "Borrowings of every term.", ""],
    ["EBITDA", r.ebitda != null ? signedMoney(r.ebitda) : "—",
     "A year's earnings before interest, tax, depreciation and amortisation"
       + (r.ebitda_without_depreciation ? " (no depreciation reported: operating income)." : "."),
     ""],
    ["Debt to EBITDA", r.debt_to_ebitda != null ? times(r.debt_to_ebitda)
       : (r.total_debt && r.ebitda != null && r.ebitda <= 0 ? "no earnings to set against it" : "—"),
     "Years of earnings it would take to repay the debt.",
     "Above 4x heavily borrowed; above 6x distressed."],
    ["Interest cover", times(r.interest_cover),
     "Operating earnings (EBIT) against the year's interest.",
     "Below 3x weak; below 1.5x close to not meeting it."],
    ["Debt service coverage", times(r.dscr),
     "EBITDA against the year's interest plus the debt due within a year.",
     "Lenders usually ask for 1.25x."],
    ["Debt due within a year", r.debt_due_12m != null ? money(r.debt_due_12m) : "—",
     "To be repaid or refinanced within twelve months.", "More than its cash: new money needed."],
    ["Off the balance sheet", r.off_balance_sheet != null ? money(r.off_balance_sheet) : "—",
     "Guarantees, purchase commitments, letters of credit, supplier finance: owed, but not "
       + "shown as debt.", ""],
    ["Convertible debt", r.convertible_debt ? money(r.convertible_debt) : "—",
     "Loans its lenders can turn into shares.", ""],
  ];
  return rows.map(([name, value, what, line]) => `<tr><td>${esc(name)}</td>
    <td class="num">${esc(value)}</td><td class="muted">${esc(what)}</td>
    <td class="muted">${esc(line)}</td></tr>`).join("");
}

function financeBody(d) {
  if (!d.read) {
    return `<p class="muted">Not read yet. The screen reads a company's finances when it
      next screens it: its published statements if it files with the SEC, otherwise its
      Form D notices.</p>`;
  }
  const s = d.statements || {}, fd = d.form_d || {};
  let body = "";
  if (s.source === "xbrl" && !s.stale) {
    body += `<p class="muted" style="font-size:12.5px">From the financial statements
      ${esc(s.company || "")} files with the SEC: the year to ${esc(s.year_end || "—")}, and
      the balance sheet at ${esc(s.balance_sheet_date || "—")}.</p>
      <table><thead><tr><th>Measure</th><th class="num">Figure</th><th>What it is</th>
        <th>The usual line</th></tr></thead><tbody>${financeRows(s.ratios || {}, s)}</tbody></table>`;
  } else if (s.source === "xbrl" && s.stale) {
    body += `<p class="muted">Its latest statements filed with the SEC are from
      ${esc(s.balance_sheet_date || s.year_end || "long ago")}: too old to judge from.</p>`;
  }
  if (fd.source === "form_d" && (s.source !== "xbrl" || s.stale)) {
    body += `<p class="muted" style="font-size:12.5px">No published financial statements: a
      private company. From its Form D notices to the SEC:</p>
      <ul style="margin:0 0 8px;padding-left:20px">
        <li>${num(fd.raises || 0)} raise${fd.raises === 1 ? "" : "s"} on record,
          ${money(fd.total_raised || 0)} in all.</li>
        <li>The latest filed ${esc(fd.latest_filed || "—")}${fd.latest_amount != null
          ? `: ${money(fd.latest_amount)} raised` : ""}${fd.still_raising && fd.latest_aim
          ? ` of ${money(fd.latest_aim)} sought, and still raising` : ""}${(fd.latest_securities || []).length
          ? `, selling ${esc(fd.latest_securities.join(", "))}` : ""}.</li>
        ${fd.pace_months != null ? `<li>About every ${num(Math.round(fd.pace_months))} months;
          ${num(Math.round(fd.months_since))} months since the last.</li>` : ""}
      </ul>`;
  }
  if (!body) {
    body = `<p class="muted">No published financial statements or Form D notices: nothing to
      read for this company.</p>`;
  }
  if (d.going_concern_checked && !d.going_concern) {
    body += `<p class="muted" style="font-size:12.5px">Its 10-Ks and 10-Qs of the last year and
      a half were searched for a going-concern doubt — a filing saying the company may not
      last another year — and none says so.</p>`;
  }
  const found = d.indicators || [];
  body += found.length
    ? `<h3 style="margin-top:14px">What this suggests</h3>${found.map((i) => `
        <div style="margin:8px 0">${sevTag(i.level)} <strong>${esc(i.title)}</strong>
          <div class="muted" style="font-size:12.5px">${esc(i.summary)}</div></div>`).join("")}`
    : `<p class="muted">Nothing here suggests the company needs money soon.</p>`;
  return body + `<p class="muted" style="font-size:12px;margin-top:10px">A forecast, not a
    finding: a company that needs money soon has fewer choices about where it comes from, and
    new money is how foreign ownership or influence, and liens on its patents, usually arrive.
    Kept on the site: none of this goes into a notice or an email. Read
    ${esc(day(d.computed_at))}.</p>`;
}

/* ------------------------------------------------------- the company's people
 * The directors, officers and promoters the contractor's Form D names, with
 * what was found for each (people.py). Signed-in accounts only: everyone else
 * sees the flags, which name no one, and an invitation to sign in. */
const PEOPLE_TITLE = "The company's people";

function peoplePlaceholder() {
  return `<div class="card" id="people-card"><h2>${PEOPLE_TITLE}</h2>
    <p class="muted">Checking…</p></div>`;
}

function maySeePeople() {
  return !!account || !!(authStatus && authStatus.key_accepted);
}

async function loadPeople(key) {
  const card = document.getElementById("people-card");
  if (!card) return;
  if (!maySeePeople()) {
    card.innerHTML = `<h2>${PEOPLE_TITLE}</h2>
      <p class="muted">The people named in this company's filings, and what they are tied
      to, are shown to signed-in accounts. Flags about them, which name no one, are with the
      others on this page.</p>
      <div class="actions"><button type="button" id="people-sign-in">Sign in</button></div>`;
    card.querySelector("#people-sign-in").onclick = () => openAccountDialog();
    return;
  }
  let d;
  try {
    d = await api(`/v1/entities/${encodeURIComponent(key)}/people`);
  } catch (e) {
    card.innerHTML = `<h2>${PEOPLE_TITLE}</h2><p class="muted">${esc(e.message || String(e))}</p>`;
    return;
  }
  card.innerHTML = `<h2>${PEOPLE_TITLE}</h2>${peopleBody(d)}`;
}

function peopleTie(p) {
  const out = [];
  if (p.tier === "statutory") {
    out.push(`<span class="sev sev-medium">Address in ${esc(p.country)}</span>
      <span class="muted">a foreign adversary (15 CFR 791.4)</span>`);
  } else if (p.tier === "lower") {
    out.push(`<span class="sev sev-low">Address in ${esc(p.country)}</span>
      <span class="muted">on the watch list</span>`);
  }
  for (const m of p.listed || []) {
    out.push(`<span class="sev sev-high">Same name and country</span> as
      ${m.url ? `<a href="${esc(m.url)}" target="_blank" rel="noopener">${esc(m.entry)}</a>`
              : esc(m.entry)}, on the ${esc(m.list)}${m.programs ? ` (${esc(m.programs)})` : ""}.
      <span class="muted">${m.dates_of_birth ? `The list gives a date of birth,
      ${esc(m.dates_of_birth)}, which a Form D does not: confirm it before anything else.`
      : "Not confirmed: a name and a country are not a person."}</span>`);
  }
  for (const m of p.fara || []) {
    const tier = faraTier(m);
    out.push(`<span class="sev ${tier === "statutory" ? "sev-medium" : "sev-low"}">FARA:
      same name and state</span> as a person who ${esc(m.kind)}
      (${outLink(m.url, `${m.registrant}, registration ${m.reg}`)}), ${principalsSaid(m)}${
      m.terminated ? "; the registration has ended" : ""}.
      <span class="muted">Registering is lawful: it is how a tie to a foreign government,
      party or company is disclosed. Not confirmed: a name and a state are not a
      person.</span>`);
  }
  for (const m of p.offshore || []) {
    out.push(`<span class="sev sev-low">Offshore Leaks: same name and country</span> as
      ${outLink(m.url, m.name)}, an officer of offshore companies or trusts
      (${esc((m.countries || []).join(", "))}).
      <span class="muted">Holding an offshore company or trust is lawful, and the
      database says so. Not confirmed: a name and a country are not a person.</span>`);
  }
  for (const m of p.opensanctions || []) {
    const level = osTier(m, p);
    out.push(`<span class="sev ${level === "sanction" ? "sev-high"
      : level === "concern" ? "sev-medium" : "sev-low"}">OpenSanctions: same name and
      country</span> as ${outLink(m.url, m.caption)}, listed as
      ${esc((m.said || []).join("; ") || "in its database")}.
      <span class="muted">Not confirmed: a name and a country are not a person.</span>`);
  }
  for (const m of p.same_name_only || []) {
    out.push(`<span class="muted">${sameNameOnly(m)}: most likely another person.</span>`);
  }
  return out.length ? out.map((x) => `<div>${x}</div>`).join("")
                    : '<span class="muted">Nothing found</span>';
}

function outLink(url, text) {
  return url ? `<a href="${esc(url)}" target="_blank" rel="noopener">${esc(text)}</a>`
             : esc(text);
}

// As people.documents rates them: the highest tier among the registration's
// foreign principals still active; none once it has ended.
function faraTier(m) {
  if (m.terminated) return "";
  const active = (m.principals || []).filter((x) => !x.terminated);
  const tiers = (active.length ? active : m.principals || []).map((x) => x.tier);
  return tiers.includes("statutory") ? "statutory" : tiers.includes("lower") ? "lower" : "";
}

function principalsSaid(m) {
  const active = (m.principals || []).filter((x) => !x.terminated);
  const shown = active.length ? active : m.principals || [];
  if (!shown.length) return "with no foreign principal on file";
  const named = shown.slice(0, 4).map((x) => esc(x.name)
    + (x.country ? ` (${esc(x.country.charAt(0) + x.country.slice(1).toLowerCase())})` : ""));
  return `for ${named.join("; ")}${shown.length > 4 ? ` and ${shown.length - 4} more` : ""}`;
}

// people_sources.opensanctions_tier, for the card.
function osTier(m, p) {
  const topics = m.topics || [];
  if (topics.includes("sanction") || topics.includes("sanction.linked")) return "sanction";
  if ((topics.includes("role.pep") || topics.includes("role.rca")) && p.tier) return "concern";
  return "";
}

function sameNameOnly(m) {
  const where = (c) => (c && c.length ? esc(c.join(", ")) : "no country");
  if (m.source === "FARA") {
    return `The same name as a person who ${esc(m.kind)} under FARA (${outLink(m.url,
      m.registrant)}), but in ${m.state ? esc(m.state) : "no state given"}`;
  }
  if (m.source === "Offshore Leaks") {
    return `The same name as ${outLink(m.url, m.name)}, an officer in ICIJ's Offshore Leaks
      Database, which gives ${where(m.countries)}`;
  }
  if (m.source === "OpenSanctions") {
    return `The same name as ${outLink(m.url, m.caption)}, on OpenSanctions
      (${esc((m.said || []).join("; ") || "in its database")}), which gives
      ${where(m.countries)}`;
  }
  return `The same name as ${esc(m.entry)}, on the ${esc(m.list)}, but the list gives
    ${where(m.countries)}`;
}

function peopleBody(d) {
  if (!d.linked) {
    return `<p class="muted">Pick the company's SEC record (in ${FORMD_TITLE}, above) to see
      the people its Form D names.</p>`;
  }
  if (!d.form_d_on_record || !(d.people || []).length) {
    return `<p class="muted">No Form D on record names anyone yet.</p>`;
  }
  const checked = (d.people.find((p) => p.lists_checked_at) || {}).lists_checked_at;
  const rows = d.people.map((p) => `<tr${p.current ? "" : ' class="muted"'}>
      <td>${esc(p.name)}${p.current ? "" : " (earlier filing)"}</td>
      <td>${esc(p.role)}</td>
      <td>${esc(p.place || "—")}</td>
      <td>${peopleTie(p)}</td>
      <td>${p.url ? `<a href="${esc(p.url)}" target="_blank" rel="noopener">Form D
        ${esc(p.filed)}</a>` : esc(p.filed || "")}</td></tr>`).join("");
  return `
    <p class="muted" style="font-size:12.5px">The directors, executive officers and
    promoters the company's Form D names, each with the address it gives. An address is where
    a filing says a person can be reached, not their citizenship; nothing here is read from a
    name, a birthplace or nationality. Names are checked against the individuals on the U.S.
    sanctions and export lists, OpenSanctions' sanctions and politically exposed persons,
    the Justice Department's register of foreign agents (FARA) and ICIJ's Offshore Leaks
    Database, and count only when a second detail agrees — the country, or for FARA the
    state${checked
      ? `; last checked ${esc(day(checked))}` : "; not yet checked — they are at the next screen"}.
    For now none of this goes into a notice or an email.</p>
    <table><thead><tr><th>Name</th><th>Role</th><th>Address</th><th>Found</th>
      <th>Source</th></tr></thead><tbody>${rows}</tbody></table>
    <p class="muted" style="font-size:12px;margin-top:8px">Offshore Leaks matches are from
    the <a href="https://offshoreleaks.icij.org" target="_blank" rel="noopener">ICIJ Offshore
    Leaks Database</a> (ODbL; contents CC BY-SA). There are legitimate uses for offshore
    companies and trusts, and appearing there does not suggest anyone has broken the law.
    Sanctions and politically exposed persons data from
    <a href="https://www.opensanctions.org" target="_blank" rel="noopener">OpenSanctions</a>
    (CC BY-NC 4.0, non-commercial use).</p>`;
}

async function loadFormD(key, name, refresh = false) {
  const card = document.getElementById("formd-card");
  if (!card) return;
  if (refresh) card.querySelector("#fd-status")?.replaceChildren("Checking EDGAR for new filings…");
  let d;
  try {
    d = await api(`/v1/entities/${encodeURIComponent(key)}/formd${refresh ? "?refresh=true" : ""}`);
  } catch (e) {
    card.innerHTML = `<h2>${FORMD_TITLE}</h2>
      <p class="muted">${esc(e.message || String(e))}</p>`;
    return;
  }
  card.innerHTML = d.linked ? formdFilings(d) : formdPicker(d, name);
  wireFormD(card, key, name);
}

function formdPicker(d, name) {
  const link = d.link || {};
  return `
    <h2>${FORMD_TITLE}</h2>
    <p class="muted">When a private company sells shares to investors, it must file a
    short notice with the SEC — <strong>Form D</strong> — saying how much it is raising
    and how many investors bought in. To see and watch this contractor's, find its SEC
    record below and pick it.</p>
    <p class="muted" style="font-size:12.5px">Pick the company itself. EDGAR also lists
    <strong>investment vehicles</strong> named after a company — pools of money that only
    bought shares in it. Those are not the company, and their filings are not its
    fundraising. Picking one here also tells the screen which SEC filer this contractor is.</p>
    ${link.cik && link.status === "auto" ? `<p class="muted" style="font-size:12.5px">
      The screen matched this contractor by name to CIK ${esc(link.cik)}
      (${esc(link.matched_title || "")}), but nobody has checked that. Confirm it in the
      SEC identity card above, or pick below.</p>` : ""}
    ${d.suggested ? `<div class="notice-body" style="margin:10px 0">
      Before this company was screened, someone picked
      <strong>${esc(d.suggested.matched_title || "CIK " + d.suggested.cik)}</strong>
      (CIK ${esc(d.suggested.cik)}) as its SEC record. If this is the same company:
      <button class="fd-pick" style="margin-left:8px" data-cik="${esc(d.suggested.cik)}"
        data-name="${esc(d.suggested.matched_title || "")}">Use it here</button></div>` : ""}
    <div style="display:flex;gap:8px;flex-wrap:wrap">
      <input id="fd-q" value="${esc(name)}" aria-label="Company name to look up on EDGAR"
        style="flex:1;min-width:220px;padding:8px;border:1px solid var(--border);
        border-radius:8px;background:var(--surface-2);color:var(--text)">
      <button id="fd-search">Search EDGAR</button>
    </div>
    <div id="fd-results" style="margin-top:10px"></div>`;
}

const FORMD_LABEL = {
  company: "company",
  vehicle: "investment vehicle — not the company",
  person: "looks like a person",
};

function formdResults(results) {
  if (!results.length) {
    return '<p class="muted">Nothing on EDGAR by that name. Private companies that have never raised money from investors often have no SEC record at all.</p>';
  }
  return `<table><tbody>${results.map((r) => `
    <tr><td><strong>${esc(r.name)}</strong>
        <span class="pill${r.label === "company" ? "" : " warn"}">${esc(FORMD_LABEL[r.label] || r.label)}</span>
        <div class="muted" style="font-size:12px">CIK ${esc(r.cik)}${
          r.place ? " · " + esc(r.place) : ""}${
          r.incorporated_in ? " · incorporated in " + esc(r.incorporated_in) : ""}${
          r.form_d_count !== undefined ? ` · ${num(r.form_d_count)} Form D notice${r.form_d_count === 1 ? "" : "s"}` : ""}${
          (r.tickers || []).length ? " · traded as " + esc(r.tickers.join(", ")) : ""}</div></td>
      <td style="text-align:right;white-space:nowrap">
        ${r.label === "company"
          ? `<button class="fd-pick" data-cik="${esc(r.cik)}" data-name="${esc(r.name)}">This is the company</button>`
          : `<button class="ghost fd-pick" data-cik="${esc(r.cik)}" data-name="${esc(r.name)}"
               title="The label is a guess from the name; pick this only if you know better">Pick anyway</button>`}
      </td></tr>`).join("")}</tbody></table>`;
}

function formdFilings(d) {
  const s = d.snapshot || {};
  const filings = s.filings || [];
  const latest = filings.find((f) => f.read_ok !== false);
  const cell = (v) => (v === null || v === undefined ? "—" : v);
  const rows = filings.map((f) => f.read_ok === false ? `
    <tr><td>${esc(f.filed)}</td><td>${f.form === "D/A" ? "Update" : "New"}</td>
      <td colspan="4" class="muted">Could not be read here — open it on EDGAR.</td>
      <td><a class="linkish" href="${esc(f.url)}" target="_blank" rel="noopener noreferrer">Open →</a></td></tr>` : `
    <tr>
      <td>${esc(f.filed)}</td>
      <td>${f.form === "D/A" ? "Update to an earlier notice" : "New fundraising"}
        ${f.business_combination ? '<span class="pill warn">tied to a merger or acquisition</span>' : ""}
        ${f.outside_us ? '<span class="pill warn">company address outside the U.S.</span>' : ""}</td>
      <td class="num">${f.offering_indefinite ? "no set total" : cell(f.offering_amount === null ? null : money(f.offering_amount))}</td>
      <td class="num"><strong>${cell(f.amount_sold === null ? null : money(f.amount_sold))}</strong></td>
      <td class="num">${cell(f.investors === null ? null : num(f.investors))}</td>
      <td>${esc(f.first_sale || "—")}</td>
      <td><a class="linkish" href="${esc(f.url)}" target="_blank" rel="noopener noreferrer">Open →</a></td>
    </tr>`).join("");

  const people = latest ? (latest.related_persons || []) : [];
  return `
    <h2>${FORMD_TITLE}</h2>
    <p class="muted">Notices <strong>${esc(s.name || "")}</strong> (CIK ${esc(d.cik)}) filed
    with the SEC when it sold shares or other stakes to private investors. Each says how
    much the company set out to raise, how much it had raised by then, and how many
    investors had bought in. It does not name the investors. Wrong company? Change it in
    the SEC identity card above.</p>

    ${d.changes.length ? `<h3>New since this company was first checked</h3>
      ${d.changes.map((c) => `
        <div style="border-left:3px solid var(--accent);padding:4px 12px;margin:10px 0">
          <div><strong>${esc(c.headline)}</strong> <span class="muted" style="font-size:12px">· ${esc(day(c.detected_at))}</span></div>
          ${c.detail ? `<div>${esc(c.detail)}</div>` : ""}
          <div class="muted" style="font-size:12.5px"><em>What this is:</em> ${esc(c.explainer)}</div>
          <div class="muted" style="font-size:12.5px"><em>Where to look:</em> ${esc(c.where)}</div>
        </div>`).join("")}` : ""}

    ${filings.length ? `<table>
      <thead><tr><th>Filed</th><th>Notice</th><th class="num">Trying to raise</th>
        <th class="num">Raised so far</th><th class="num">Investors</th><th>First sale</th><th></th></tr></thead>
      <tbody>${rows}</tbody></table>
      ${s.total_filings > filings.length ? `<p class="muted" style="font-size:12px">
        Showing the latest ${num(filings.length)} of ${num(s.total_filings)}; the rest are on EDGAR.</p>` : ""}`
      : `<p class="muted">This company has not filed a Form D. If it is in a portfolio with
         email alerts, the list will be told when it does.</p>`}

    ${s.names_hidden && latest && latest.people_named ? `<h3 style="margin-top:14px">People
      named on the latest notice</h3>
      <p class="muted" style="font-size:12.5px">${num(latest.people_named)}
      ${latest.people_named === 1 ? "person is" : "people are"} named: the company's
      directors and top executives, and anyone paid to promote the fundraising. Who they are
      is shown to signed-in accounts, in ${PEOPLE_TITLE} below.</p>` : ""}

    ${people.length ? `<h3 style="margin-top:14px">People named on the latest notice</h3>
      <p class="muted" style="font-size:12.5px">Form D must list the company's directors and
      top executives, and anyone paid to promote the fundraising.</p>
      <ul style="margin:0;padding-left:20px">${people.map((p) => `<li>${esc(p.name)}
        <span class="muted">— ${esc(p.title || (p.roles || []).join(", ").toLowerCase() || "named")}${p.place ? ", " + esc(p.place) : ""}</span>
        ${p.outside_us ? '<span class="pill warn">address outside the U.S.</span>' : ""}</li>`).join("")}</ul>` : ""}

    <div class="actions">
      <a class="linkish" href="${esc(d.links.company)}" target="_blank" rel="noopener noreferrer">All of its SEC filings on EDGAR →</a>
      <button id="fd-refresh">Check EDGAR now</button>
    </div>
    <p class="muted" id="fd-status" style="font-size:12px">${
      d.refresh_detail ? esc(d.refresh_detail) + " " : ""}Last checked ${esc(day(s.checked_at))}.</p>`;
}

function wireFormD(card, key, name) {
  const refresh = card.querySelector("#fd-refresh");
  if (refresh) {
    refresh.onclick = () => { refresh.disabled = true; loadFormD(key, name, true); };
    return;
  }
  const input = card.querySelector("#fd-q");
  const out = card.querySelector("#fd-results");
  const wirePicks = (root) => root.querySelectorAll(".fd-pick").forEach((b) => {
    b.onclick = async () => {
      b.disabled = true;
      b.textContent = "Saving…";
      try {
        await apiPost(`/v1/entities/${encodeURIComponent(key)}/identity`, {
          status: "confirmed",
          cik: b.dataset.cik.padStart(10, "0"),
          matched_title: b.dataset.name,
          note: "Picked from EDGAR's company list on the fundraising card.",
        });
        route();
      } catch (e) {
        b.disabled = false;
        b.textContent = "Try again";
        out.insertAdjacentHTML("afterbegin", `<p class="error">${esc(e.message || String(e))}</p>`);
      }
    };
  });
  wirePicks(card);      // an SEC record picked earlier under the company's name
  const search = async () => {
    const q = input.value.trim();
    if (q.length < 2) return;
    out.textContent = "Searching EDGAR…";
    try {
      const d = await api(`/v1/edgar/companies?q=${encodeURIComponent(q)}`);
      out.innerHTML = d.detail ? `<p class="muted">${esc(d.detail)}</p>` : formdResults(d.results);
    } catch (e) {
      out.textContent = e.message || String(e);
      return;
    }
    wirePicks(out);
  };
  card.querySelector("#fd-search").onclick = search;
  input.onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); search(); } };
}

/* Which SEC registrant this contractor is. Shown prominently because EDGAR
 * full-text search is constrained by CIK: a wrong mapping does not come back
 * empty, it comes back with another company's filings attached to this name. */
function identityCard(link, key) {
  if (!link) {
    return `<div class="card"><h3>SEC identity</h3>
      <div class="muted">Not resolved yet — screen this contractor to attempt a match.</div>
    </div>`;
  }
  const pct = link.confidence ? Math.round(link.confidence * 100) : null;
  const state = {
    confirmed: '<span class="pill warn">confirmed by a reviewer</span>',
    rejected: '<span class="pill warn">rejected — filings are not attributed</span>',
    auto: '<span class="pill">matched by name similarity, unreviewed</span>',
  }[link.status] || "";

  return `<div class="card" id="identity">
    <h3>SEC identity</h3>
    <div style="display:flex;gap:10px;align-items:baseline;flex-wrap:wrap">
      ${link.cik
        ? `<strong class="mono">CIK ${esc(link.cik)}</strong>
           <span>${esc(link.matched_title || "")}</span>`
        : "<strong>No registrant attributed</strong>"}
      ${state}
      ${pct !== null && link.status === "auto"
        ? `<span class="muted">name match ${pct}%</span>` : ""}
    </div>
    ${link.note ? `<div class="muted" style="margin-top:6px">${esc(link.note)}</div>` : ""}
    ${link.decided_by ? `<div class="muted" style="font-size:12px;margin-top:4px">
      decided by ${esc(link.decided_by)}</div>` : ""}
    <div class="muted" style="font-size:12px;margin-top:10px">
      Getting this wrong attributes another company's SEC filings to this one. A
      decision here is remembered and overrides the matcher on every later run.</div>
    <div class="actions" id="identity-actions">
      ${link.status !== "confirmed" && link.cik
        ? '<button class="primary id-btn" data-status="confirmed">Correct registrant</button>'
        : ""}
      ${link.status !== "rejected"
        ? '<button class="id-btn" data-status="rejected">Not this company</button>'
        : ""}
      <button class="ghost id-btn" data-status="override">Set a different CIK</button>
    </div>
    <div class="decide-panel" id="identity-panel" hidden>
      <label class="decide-prompt" for="cik-${esc(key)}">
        Ten-digit CIK, as EDGAR writes it (zero-padded).</label>
      <input id="cik-${esc(key)}" class="decide-note" inputmode="numeric"
             placeholder="0000936468">
      <label class="decide-prompt" style="margin-top:8px">Why? (recorded)</label>
      <textarea class="decide-note id-note" rows="2"></textarea>
      <div class="panel-error error" hidden></div>
      <div class="actions">
        <button class="primary id-save">Save</button>
        <button class="ghost id-cancel">Cancel</button>
      </div>
    </div>
  </div>`;
}

function wireIdentity(root, key) {
  const panel = root.querySelector("#identity-panel");
  if (!panel) return;
  const errorBox = panel.querySelector(".panel-error");
  const cikBox = panel.querySelector("input");
  const noteBox = panel.querySelector(".id-note");

  const send = async (status, cik) => {
    errorBox.hidden = true;
    const payload = { status, note: noteBox ? noteBox.value : "" };
    if (cik) payload.cik = cik;
    try {
      await apiPost(`/v1/entities/${encodeURIComponent(key)}/identity`, payload);
      route();
    } catch (e) {
      errorBox.innerHTML = `<strong>${esc(e.title)}</strong>
        <div class="muted" style="margin-top:4px">${esc(e.message)}</div>`;
      errorBox.hidden = false;
      panel.hidden = false;
    }
  };

  root.querySelectorAll(".id-btn").forEach((btn) => {
    btn.onclick = () => {
      if (btn.dataset.status === "override") {
        panel.hidden = false;
        cikBox.focus();
        return;
      }
      send(btn.dataset.status, null);
    };
  });
  const save = panel.querySelector(".id-save");
  if (save) save.onclick = () => send("confirmed", cikBox.value.trim());
  const cancel = panel.querySelector(".id-cancel");
  if (cancel) cancel.onclick = () => { panel.hidden = true; };
}

async function viewRules() {
  setBusy("Loading rules…");
  const [d, catalogue] = await Promise.all([
    api("/v1/rules/precision"),
    api("/v1/rules"),
  ]);
  const t = d.totals;

  const rows = catalogue.rules
    .map((r) => {
      const judged = r.true_positive + r.false_positive;
      const pct = r.precision === null ? null : Math.round(r.precision * 100);
      const colour = pct === null ? "var(--info)"
        : pct >= 80 ? "var(--low)" : pct >= 50 ? "var(--medium)" : "var(--critical)";
      const regs = (r.regulations || []).map((g) =>
        `<a href="${esc(g.url)}" target="_blank" rel="noopener">${esc(g.cite)}</a>`).join(", ");
      return `<tr data-rule="${esc(r.rule_id)}" ${r.enabled ? "" : 'class="rule-off"'}>
        <td><span class="mono">${esc(r.rule_id)}</span>
          ${r.overridden ? '<span class="pill">tuned</span>' : ""}
          ${r.fires ? `<div class="muted" style="font-size:12px;max-width:340px">Fires when
            ${esc(r.fires)}.${regs ? ` Bears on ${regs}.` : ""}</div>` : ""}</td>
        <td>${esc(CATEGORY_LABEL[r.category] || r.category || "—")}</td>
        <td class="num">${esc(num(r.true_positive))}</td>
        <td class="num">${esc(num(r.false_positive))}</td>
        <td class="num">${esc(num(r.unclear))}</td>
        <td class="num">${pct === null
          ? '<span class="muted">not measured</span>'
          : `<strong style="color:${colour}">${pct}%</strong>
             <span class="muted">of ${judged}</span>`}</td>
        <td class="num"><input class="rule-weight" type="number" min="0" max="5"
             step="0.1" value="${esc(r.weight)}" aria-label="weight"></td>
        <td>
          <button class="rule-toggle ${r.enabled ? "" : "primary"}">
            ${r.enabled ? "Disable" : "Enable"}</button>
          ${r.overridden ? '<button class="ghost rule-reset">Reset</button>' : ""}
        </td>
      </tr>`;
    })
    .join("");

  view.innerHTML = `
    <div class="page-head">
      <h1>Rule precision</h1>
      <div class="sub">What reviewers concluded, worst first. Weights in this tool
        were set by judgement; this is the only thing that measures them.</div>
    </div>

    <div class="grid cols-3">
      ${statCard("Verdicts recorded", num(t.verdicts))}
      ${statCard("Rules with verdicts", num(t.rules_with_verdicts))}
      ${statCard("Overall precision",
                 t.overall_precision === null ? "—"
                   : Math.round(t.overall_precision * 100) + "%")}
    </div>

    ${catalogue.rules.length ? `<div class="card">
      <div class="table-wrap"><table>
        <thead><tr><th>Rule</th><th>Category</th><th class="num">Confirmed</th>
        <th class="num">False positive</th><th class="num">Unclear</th>
        <th class="num">Precision</th><th class="num">Weight</th><th></th></tr></thead>
        <tbody>${rows}</tbody></table></div>
      <div class="muted" style="font-size:12px;margin-top:12px">
        "Unclear" is counted but kept out of the precision denominator: a reviewer
        who could not tell has not said the rule was wrong, and folding that in
        would punish rules that raise genuinely hard questions. A rule with no
        verdicts reads "not measured" rather than 100% — unmeasured is not the
        same as perfect.<br>
        Weight scales a rule's score and the severity band is recomputed from the
        result, so a rule scored down cannot keep a label it no longer earns.
        Changes apply to the next screen, not to findings already recorded.</div>
    </div>` : `<div class="card"><div class="empty">
      No rules have fired here yet. Run a screen, then mark its signals
      confirmed or false positive; they collect here.</div></div>`}`;

  view.querySelectorAll("tr[data-rule]").forEach((row) => {
    const ruleId = row.dataset.rule;
    const weightBox = row.querySelector(".rule-weight");

    const save = async (enabled, weight) => {
      try {
        await apiSend("PUT", `/v1/rules/${encodeURIComponent(ruleId)}`,
                      { enabled, weight: Number(weight) });
        route();
      } catch (e) {
        showError(e);
      }
    };

    const isOff = () => row.classList.contains("rule-off");
    const toggle = row.querySelector(".rule-toggle");
    if (toggle) {
      toggle.onclick = () => save(isOff(), weightBox ? weightBox.value : 1);
    }
    if (weightBox) {
      weightBox.onchange = () => save(!isOff(), weightBox.value);
    }
    const reset = row.querySelector(".rule-reset");
    if (reset) {
      reset.onclick = async () => {
        try {
          await apiSend("DELETE", `/v1/rules/${encodeURIComponent(ruleId)}`);
          route();
        } catch (e) {
          showError(e);
        }
      };
    }
  });
}

function documentsTable(docs, entityKey) {
  if (!docs.length) {
    return `<div class="empty">No documents recorded. Re-run a screen to index them.</div>`;
  }
  const rows = docs
    .map((doc) => {
      const diffable = doc.revisions > 1;
      const target = `#/diff/${encodeURIComponent(doc.source)}/`
        + `${encodeURIComponent(doc.document_key)}?entity=${encodeURIComponent(entityKey)}`;
      return `<tr>
        <td>${doc.url
              ? `<a href="${esc(doc.url)}" target="_blank" rel="noopener noreferrer">${esc(doc.title || doc.document_key)}</a>`
              : esc(doc.title || doc.document_key)}
          <div class="muted mono" style="font-size:11.5px">${esc(doc.document_key)}</div></td>
        <td><span class="pill">${esc(doc.source)}</span></td>
        <td class="num">${esc(num(doc.revisions))}</td>
        <td class="muted">${esc(day(doc.last_seen_at))}</td>
        <td>${diffable
              ? `<a href="${target}">View changes</a>`
              : '<span class="muted">single revision</span>'}</td>
      </tr>`;
    })
    .join("");
  return `<div class="table-wrap"><table>
      <thead><tr><th>Document</th><th>Source</th><th class="num">Revisions</th>
      <th>Last seen</th><th></th></tr></thead>
      <tbody>${rows}</tbody></table></div>`;
}

async function viewDiff(source, key, fromSha, entityKey) {
  setBusy("Loading changes…");
  const qs = `source=${encodeURIComponent(source)}&key=${encodeURIComponent(key)}`;
  let diffQs = fromSha ? `${qs}&from_sha=${encodeURIComponent(fromSha)}` : qs;
  if (entityKey) diffQs += `&entity_key=${encodeURIComponent(entityKey)}`;

  const [history, diff] = await Promise.all([
    api(`/v1/documents/history?${qs}`),
    api(`/v1/documents/diff?${diffQs}`),
  ]);

  const rendered = diff.lines
    .map((l) => {
      const rules = l.rules || [];
      const cls = `dl-${esc(l.kind)}${rules.length ? " dl-matched" : ""}`;
      const title = rules.length ? ` title="Matched by ${esc(rules.join(", "))}"` : "";
      const badge = rules.length
        ? `<span class="rule-tag">${esc(rules.join(" "))}</span>`
        : "";
      return `<div class="${cls}"${title}>${badge}${esc(l.text) || "&nbsp;"}</div>`;
    })
    .join("");

  const matchedCount = diff.lines.filter((l) => (l.rules || []).length).length;

  const revisionRows = history.revisions
    .map(
      (r) => `<tr>
        <td class="mono">${esc(r.sha256.slice(0, 12))}</td>
        <td>${esc(r.observed_at)}</td>
        <td>${r.has_body
              ? (r.sha256 === (diff.to || {}).sha256
                  ? '<span class="pill warn">shown as “after”</span>'
                  : r.sha256 === (diff.from || {}).sha256
                    ? '<span class="pill warn">shown as “before”</span>'
                    : `<a href="#/diff/${encodeURIComponent(source)}/${encodeURIComponent(key)}/${encodeURIComponent(r.sha256)}">compare to latest</a>`)
              : '<span class="muted">text no longer retained</span>'}</td>
      </tr>`
    )
    .join("");

  view.innerHTML = `
    <div class="breadcrumb"><a href="#/">Overview</a> › Document changes</div>
    <div class="page-head">
      <h1>${esc(key)}</h1>
      <div class="sub">
        <span class="pill">${esc(source)}</span>
        ${diff.baseline
          ? '<span class="pill warn">first observation</span>'
          : `<span class="pill">+${diff.stats.added} / −${diff.stats.removed} lines</span>`}
      </div>
    </div>

    ${diff.baseline ? `<div class="card"><div class="muted">
      This is the first time the document was recorded, so all of it reads as new.
      That is a baseline, not a change the contractor made.</div></div>` : ""}

    ${(diff.signals || []).length ? `<div class="card">
      <h2>Signals from this document</h2>
      <div class="muted" style="font-size:12px;margin-bottom:10px">
        ${matchedCount
          ? `${matchedCount} line(s) below are marked with the rule that fired on them.`
          : "None of these rules matched a changed line — they fired on text that "
            + "was already there, which is a weaker basis than a fresh disclosure."}</div>
      ${signalList(diff.signals)}
    </div>` : ""}

    <div class="card">
      <h2>${diff.baseline ? "Content" : "What changed"}</h2>
      ${diff.from ? `<div class="muted" style="font-size:12px;margin-bottom:10px">
        <span class="mono">${esc(diff.from.sha256.slice(0, 12))}</span>
        (${esc(diff.from.observed_at)}) →
        <span class="mono">${esc(diff.to.sha256.slice(0, 12))}</span>
        (${esc(diff.to.observed_at)})</div>` : ""}
      <div class="difflines">${rendered || '<div class="empty">No textual difference.</div>'}</div>
    </div>

    <div class="card">
      <h2>Revisions</h2>
      <div class="table-wrap"><table>
        <thead><tr><th>Hash</th><th>Observed</th><th></th></tr></thead>
        <tbody>${revisionRows}</tbody></table></div>
    </div>`;
}

async function viewOfficer(email, params) {
  setBusy("Loading contracting officer…");
  const awardsFrom = pageParam(params, "awards");
  const d = await api(`/v1/officers/${encodeURIComponent(email)}?offset=${awardsFrom}`);
  const o = d.officer;

  view.innerHTML = `
    <div class="breadcrumb"><a href="#/">Overview</a> › Contracting officer</div>
    <div class="page-head">
      <h1>${esc(o.name || o.email)}</h1>
      <div class="sub mono">${esc(o.email)}</div>
      <div class="sub" style="margin-top:6px">
        <span class="pill">${esc(o.confidence || "unknown")} confidence</span>
        <span class="pill">${esc(o.source || "source unrecorded")}</span>
        ${o.agency ? `<span class="pill">${esc(o.agency)}</span>` : ""}
      </div>
    </div>

    <div class="grid cols-3">
      ${statCard("Obligated", money(d.obligated))}
      ${statCard("Awards", num(d.contract_count ?? d.contracts.length))}
      ${statCard("Flagged contractors", num(d.findings.length))}
    </div>

    <div class="card">
      <h2>Contractors with findings</h2>
      <div class="muted" style="font-size:12px;margin-bottom:10px">
        Notices about these would be addressed to this officer.</div>
      ${d.findings.length
        ? entitiesTable(d.findings.map((f) => ({
            entity_key: (f.entity || {}).uei || (f.entity || {}).name,
            entity_name: (f.entity || {}).name,
            severity: f.severity,
            contract_count: (f.contracts || []).length,
            obligated: (f.contracts || []).reduce((a, c) => a + (c.award_amount || 0), 0),
            last_screened: f.generated_at,
          })))
        : '<div class="empty">No findings on this officer’s contractors.</div>'}
    </div>

    ${addToPortfolioButton(
        (d.entity_keys || []).filter(Boolean),
        "Watch the contractors this officer holds awards with.")}

    <div class="card">
      <h2>Awards</h2>
      ${contractsTable(d.contracts)}
      ${listPager(d.contracts_offset, d.contracts.length, d.contracts_more,
                  d.contract_count, "awards",
                  (off) => `#/officer/${encodeURIComponent(email)}${off ? `?awards=${off}` : ""}`)}
    </div>`;

  wireAddToPortfolio();
}

async function viewAgency(name, params) {
  setBusy("Loading agency…");
  const from = { contractors: pageParam(params, "contractors"),
                 officers: pageParam(params, "officers") };
  const d = await api(`/v1/agencies/${encodeURIComponent(name)}` +
                      `?entities_offset=${from.contractors}&officers_offset=${from.officers}`);
  // Each list pages on its own, keeping the other where it was.
  const agencyHref = (which) => (off) => {
    const q = new URLSearchParams();
    const next = { ...from, [which]: off };
    if (next.contractors) q.set("contractors", next.contractors);
    if (next.officers) q.set("officers", next.officers);
    return `#/agency/${encodeURIComponent(name)}${q.toString() ? `?${q}` : ""}`;
  };

  view.innerHTML = `
    <div class="breadcrumb"><a href="#/">Overview</a> › Agency</div>
    <div class="page-head">
      <h1>${esc(d.agency)}</h1>
      <div class="sub">${num(d.contract_count)} award(s) screened</div>
    </div>

    ${d.scope ? `<div class="actions" style="margin:-6px 0 16px">
      <a class="button primary" href="#/scope/${encodeURIComponent(d.scope)}">Watch every
        contractor at ${esc(d.agency)}</a></div>` : ""}

    <div class="grid cols-3">
      ${statCard("Obligated", money(d.obligated))}
      ${statCard("Contractors", num(d.entity_count ?? d.entities.length))}
      ${statCard("Officers", num(d.officer_count ?? d.officers.length))}
    </div>

    <div class="card">
      <h2>Contractors by obligated value</h2>
      ${barChart(d.entities.slice(0, 12), {
        label: "entity_name",
        value: "obligated",
        href: (r) => `#/entity/${encodeURIComponent(r.entity_key)}`,
        color: (r) => (r.severity ? `var(--${r.severity})` : "var(--info)"),
      })}
    </div>

    <div class="card"><h2>Contractors</h2>
      ${entitiesTable(d.entities, { showScreened: false })}
      ${listPager(d.entities_offset, d.entities.length, d.entities_more,
                  d.entity_count, "contractors", agencyHref("contractors"))}</div>

    <div class="card"><h2>Contracting officers</h2>${officersTable(d.officers)}
      ${listPager(d.officers_offset, d.officers.length, d.officers_more,
                  d.officer_count, "officers", agencyHref("officers"))}</div>

    ${addToPortfolioButton(
        (d.entity_keys || d.entities.map((e) => e.entity_key)).filter(Boolean),
        "Watch this agency's contractors on your dashboard.")}`;

  wireAddToPortfolio();
}

async function viewContract(key) {
  setBusy("Loading award…");
  const d = await api(`/v1/contracts/${encodeURIComponent(key)}`);
  const c = d.contract;

  const field = (label, value) =>
    `<tr><th style="width:210px">${esc(label)}</th><td>${value}</td></tr>`;

  view.innerHTML = `
    <div class="breadcrumb"><a href="#/">Overview</a> › Award</div>
    <div class="page-head">
      <h1 class="mono">${esc(c.piid || c.contract_key)}</h1>
      <div class="sub">${linkEntity(c.entity_key, c.entity_name)} · ${esc(money(c.amount))}</div>
    </div>

    <div class="card">
      <h2>Award</h2>
      <div class="table-wrap"><table>
        ${field("Contractor", linkEntity(c.entity_key, c.entity_name))}
        ${field("Agency", esc(c.agency || "—"))}
        ${field("Sub-agency", esc(c.sub_agency || "—"))}
        ${field("Obligated", esc(money(c.amount)))}
        ${field("Period", `${esc(day(c.start_date))} → ${esc(day(c.end_date))}`)}
        ${field("Requirement", esc(c.psc_description || c.naics_description || "—"))}
        ${field("Description", esc(c.description || "—"))}
        ${field("Solicitation", `<span class="mono">${esc(c.solicitation_id || "—")}</span>`)}
        ${field("UEI", `<span class="mono">${esc(c.recipient_uei || "—")}</span>`)}
        ${field("Country of incorporation", esc(c.country_of_incorporation || "—"))}
        ${field("Foreign owned / located", c.foreign_owned
            ? '<span class="pill warn">yes</span>' : "no")}
        ${field("Foreign funding", esc(c.foreign_funding || "—"))}
      </table></div>
    </div>

    <div class="card">
      <h2>Contracting officer</h2>
      ${c.ko_email
        ? `<div><a href="#/officer/${encodeURIComponent(c.ko_email)}">${esc(c.ko_name || c.ko_email)}</a>
           <div class="muted mono">${esc(c.ko_email)}</div>
           <div style="margin-top:8px">
             <span class="pill">${esc(c.ko_confidence || "unknown")} confidence</span>
             <span class="pill">${esc(c.ko_source || "source unrecorded")}</span>
           </div></div>`
        : '<div class="empty">No contracting officer resolved for this award. A notice about it could not be addressed automatically.</div>'}
    </div>

    ${(c.ip_clauses || []).length ? `<div class="card">
      <h2>Data-rights clauses</h2>
      <div class="muted" style="font-size:12px;margin-bottom:8px">
        These decide what the Government keeps if the contractor's IP moves.</div>
      ${c.ip_clauses.map((x) => `<span class="pill warn">${esc(x)}</span>`).join("")}
    </div>` : ""}

    ${d.entity_finding ? `<div class="card">
      <h2>Contractor signals</h2>
      ${signalsFinanceFolded(d.entity_finding.signals)}
    </div>` : ""}

    ${c.source_url ? `<div class="card"><a href="${esc(c.source_url)}" target="_blank"
      rel="noopener noreferrer">Open source record →</a></div>` : ""}`;
}

async function viewNotices() {
  setBusy("Loading notices…");
  const d = await api("/v1/notices?limit=100");

  if (!d.notices.length) {
    view.innerHTML = `<div class="page-head"><h1>Notices</h1></div>
      <div class="card"><div class="empty">${d.visitor
        ? `Notices are drafts to contracting officers, shown to the people who review
           them. <a href="#" class="open-account">Sign in or make an account</a> to see
           the ones your own screens raise.`
        : `No notices yet. What raises one is set
      on the <a href="#/screening">Screening</a> page.`}</div></div>`;
    wireOpenAccount();
    return;
  }

  const cards = d.notices
    .map(
      (n) => `<div class="card" data-notice="${esc(n.notice_id)}">
      <div style="display:flex;gap:10px;align-items:baseline;flex-wrap:wrap">
        ${sevTag(n.severity)}
        <strong>${esc(n.entity_name)}</strong>
        <span class="pill">${esc(n.status)}</span>
        ${n.edits ? '<span class="pill warn">edited by reviewer</span>' : ""}
        <span class="muted" style="margin-left:auto">${esc(day(n.created_at))}</span>
      </div>
      <div style="margin:10px 0 6px">${esc(n.subject)}</div>
      ${n.trigger_reason ? `<div class="muted" style="font-size:12.5px;margin-bottom:4px">
        <strong>Why this was raised:</strong> ${esc(n.trigger_reason)}</div>` : ""}
      <div class="muted" style="font-size:12.5px">
        To: ${n.recipient ? `<span class="mono">${esc(n.recipient)}</span>
             <span class="pill">${esc(n.officer_confidence || "")}</span>`
            : "<em>no contracting officer resolved</em>"}
      </div>
      <details style="margin-top:10px">
        <summary class="muted" style="cursor:pointer">Read the notice</summary>
        <div class="notice-body">${noticeBodyHtml(n.body_text)}</div>
      </details>
      ${n.edits ? `<details style="margin-top:6px">
        <summary class="muted" style="cursor:pointer">
          What the reviewer changed (+${n.edits.stats.added} / −${n.edits.stats.removed} lines)</summary>
        <div class="difflines" style="margin-top:8px">${plainDiff(n.edits.lines)}</div>
      </details>` : ""}
      <div class="actions">
        <button class="dl">Download .eml</button>
        ${n.status === "pending" && d.can_decide
          ? `<button class="primary approve">Approve</button>
             <button class="edit">Edit, then approve</button>
             <button class="reject">Reject</button>`
          : n.status === "pending" ? ""
          : `<span class="muted" style="align-self:center">
               decided by ${esc(n.decided_by || "—")}${n.decision_note ? ` · ${esc(n.decision_note)}` : ""}</span>`}
        ${d.can_decide && n.status === "approved" ? '<button class="send-open">Send…</button>' : ""}
        ${d.can_decide && ["drafted", "sent"].includes(n.status)
          ? '<button class="send-open">Send a copy…</button>' : ""}
      </div>
      ${noticeDelivery(n)}
      <div class="send-panel" hidden>
        ${sendChoice(n, d, false)}
        <div class="panel-error error" hidden></div>
        <div class="actions">
          <button class="primary send-confirm">Send</button>
          <button class="ghost send-cancel">Cancel</button>
        </div>
      </div>
      <div class="decide-panel" hidden>
        <div class="send-slot">${n.status === "pending" ? sendChoice(n, d, true) : ""}</div>
        <div class="edit-area" hidden>
          <label class="decide-prompt" for="body-${esc(n.notice_id)}">
            Notice text. Reword anything; the limitations statement at the end has
            to stay, because it is what makes this a screen rather than an accusation.
            The generated version is kept alongside whatever you approve.</label>
          <textarea id="body-${esc(n.notice_id)}" class="decide-note edit-body mono"
                    rows="18">${esc(n.body_text)}</textarea>
        </div>
        <label class="decide-prompt note-prompt" for="note-${esc(n.notice_id)}"></label>
        <textarea id="note-${esc(n.notice_id)}" class="decide-note note-body" rows="3"></textarea>
        <div class="panel-error error" hidden></div>
        <div class="actions">
          <button class="primary confirm"></button>
          <button class="ghost cancel">Cancel</button>
        </div>
      </div>
    </div>`
    )
    .join("");

  const pending = d.notices.filter((n) => n.status === "pending").length;
  view.innerHTML = `
    <div class="page-head">
      <h1>Notices</h1>
      <div class="sub">${pending} awaiting review. Approving records a decision; you then
        choose who it goes to — the contracting officer named on it, an address you choose,
        or both.${d.sending.detail ? ` ${esc(d.sending.detail)}` : ""}</div>
    </div>
    ${d.can_decide ? "" : `<div class="card muted" style="font-size:13px">Approving, rejecting
      and sending notices need the admin key or a sign-in (top right).</div>`}
    ${cards}`;

  const PROMPTS = {
    approve: {
      label: "What did you verify? (optional, recorded with the approval)",
      confirm: "Confirm approval",
    },
    edit: {
      label: "What did you change, and why? (recorded with the approval)",
      confirm: "Approve edited notice",
    },
    reject: {
      label: "Why is this a false positive? Rejections are the only labelled data " +
             "rule tuning ever gets, so a sentence here is worth more than it looks.",
      confirm: "Confirm rejection",
    },
  };

  const byId = Object.fromEntries(d.notices.map((n) => [n.notice_id, n]));

  view.querySelectorAll("[data-notice]").forEach((card) => {
    const id = card.dataset.notice;
    const panel = card.querySelector(".decide-panel");
    const editArea = panel.querySelector(".edit-area");
    const bodyBox = panel.querySelector(".edit-body");
    const noteBox = panel.querySelector(".note-body");
    const errorBox = panel.querySelector(".panel-error");
    const dl = card.querySelector(".dl");
    if (dl) dl.onclick = () => downloadNotice(id);

    const sendPanel = card.querySelector(".send-panel");
    wireSendChoice(sendPanel);
    wireSendChoice(panel);
    const so = card.querySelector(".send-open");
    if (so) so.onclick = () => { sendPanel.hidden = !sendPanel.hidden; };
    sendPanel.querySelector(".send-cancel").onclick = () => { sendPanel.hidden = true; };
    const sc = sendPanel.querySelector(".send-confirm");
    sc.onclick = async () => {
      const box = sendPanel.querySelector(".panel-error");
      sc.disabled = true;
      try {
        const choice = readSendChoice(sendPanel);
        await apiPost(`/v1/notices/${encodeURIComponent(id)}/deliver`, choice);
        rememberCopyTo(choice);
        route();
      } catch (e) {
        box.innerHTML = `<strong>${esc(e.title)}</strong>
          <div class="muted" style="margin-top:4px">${esc(e.message)}</div>`;
        box.hidden = false;
        sc.disabled = false;
      }
    };

    const open = (mode) => {
      panel.querySelector(".note-prompt").textContent = PROMPTS[mode].label;
      const confirm = panel.querySelector(".confirm");
      confirm.textContent = PROMPTS[mode].confirm;
      editArea.hidden = mode !== "edit";
      panel.querySelector(".send-slot").hidden = mode === "reject";
      errorBox.hidden = true;
      confirm.onclick = async () => {
        const action = mode === "reject" ? "reject" : "approve";
        const original = byId[id].body_text || "";
        // Unchanged text is not an edit, and must not be recorded as one.
        const bodyText = mode === "edit" && bodyBox.value.trim() !== original.trim()
          ? bodyBox.value : "";
        confirm.disabled = true;
        const failure = await decide(id, action, noteBox.value, bodyText,
                                     action === "approve" ? readSendChoice(panel) : null);
        confirm.disabled = false;
        if (failure) {
          // Shown in place: replacing the page would discard a long edit over
          // one validation message.
          errorBox.innerHTML = `<strong>${esc(failure.title)}</strong>
            <div class="muted" style="margin-top:4px">${esc(failure.message)}</div>`;
          errorBox.hidden = false;
        }
      };
      panel.hidden = false;
      (mode === "edit" ? bodyBox : noteBox).focus();
    };

    const ap = card.querySelector(".approve");
    if (ap) ap.onclick = () => open("approve");
    const ed = card.querySelector(".edit");
    if (ed) ed.onclick = () => open("edit");
    const rj = card.querySelector(".reject");
    if (rj) rj.onclick = () => open("reject");
    const cancel = card.querySelector(".cancel");
    if (cancel) cancel.onclick = () => { panel.hidden = true; };
  });
}

/* Where an approved notice went. Approval and delivery are separate events,
 * and a reviewer should never have to guess which one happened. Copies sent to
 * other addresses are listed after the officer's. */
function noticeDelivery(n) {
  const line = (text) =>
    `<div class="muted" style="font-size:12.5px;margin-top:6px">${text}</div>`;
  const VIA = { gmail: "Gmail", resend: "Resend", brevo: "Brevo", smtp: "SMTP" };
  const lastOfficer = [...(n.sends || [])].reverse().find((s) => s.role === "officer");
  const via = lastOfficer && VIA[lastOfficer.via] ? ` through ${VIA[lastOfficer.via]}` : "";
  const out = [];
  if (n.status === "drafted")
    out.push(line(`Gmail draft created for <span class="mono">${esc(n.delivered_to || "")}</span>
      · ${esc(day(n.delivered_at))}. It has not been sent; open Gmail's drafts to send it.`));
  if (n.status === "sent")
    out.push(line(`Sent to the officer${via} at <span class="mono">${esc(n.delivered_to || "")}</span>
      · ${esc(day(n.delivered_at))}.`));
  if (n.status === "approved")
    out.push(line(`<strong>Not sent to the officer.</strong> ${esc(n.delivery_detail ||
      "Approved without sending it to the officer.")}`));
  const word = { sent: "sent", drafted: "Gmail draft made", rendered: "not sent",
                 error: "failed" };
  for (const s of (n.sends || []).filter((x) => x.role === "copy")) {
    out.push(line(`Copy ${esc(word[s.status] || s.status)} to <span class="mono">${esc(s.recipient)}</span>
      · ${esc(day(s.sent_at))}${s.sent_by ? ` · by ${esc(s.sent_by)}` : ""}${
      ["rendered", "error"].includes(s.status) && s.detail ? ` — ${esc(s.detail)}` : ""}`));
  }
  return out.join("");
}

const NOTICE_COPY_STORAGE = "foci.noticecopy";

function rememberedCopyTo() {
  let kept = "";
  try { kept = localStorage.getItem(NOTICE_COPY_STORAGE) || ""; } catch { return ""; }
  // One kept before only sent ones were: if it is no address, it is not offered.
  return /^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(kept) ? kept : "";
}

/* Who a notice goes to: the officer named on it, an address you choose, both,
 * or — when approving — nobody yet. What this site cannot do is shown, and why,
 * rather than left to fail. */
function sendChoice(n, d, approving) {
  const sending = d.sending || {};
  const name = `send-${n.notice_id}-${approving ? "approve" : "later"}`;
  const own = sending.mode === "own_mailbox";
  const officerWhy = !n.recipient ? "no contracting officer was resolved"
    : sending.mode === "render_only" ? "not switched on for this site (NOTICES_SEND)"
      : own ? "this site emails officials only for its own workspace; send yourself a "
              + "copy and forward it from your own mailbox"
        : !approving && n.status !== "approved" ? "already sent to the officer" : "";
  const copyWhy = sending.copies ? "" : "no mail service is connected";
  const pick = !officerWhy ? "officer" : !copyWhy ? "copy" : approving ? "none" : "";
  const opt = (value, label, why) => `<label class="check" style="display:block;margin:3px 0">
      <input type="radio" name="${esc(name)}" value="${value}" ${value === pick ? "checked" : ""}
        ${why ? "disabled" : ""}> <span>${label}${why
        ? ` <span class="muted">— ${esc(why)}</span>` : ""}</span></label>`;
  return `<div class="send-choice" style="margin:10px 0">
      <div class="decide-prompt">${approving ? "Once approved, send it to" : "Send it to"}</div>
      ${opt("officer", `the contracting officer${n.recipient
        ? ` · <span class="mono">${esc(n.recipient)}</span>` : ""}`, officerWhy)}
      ${opt("copy", own ? "me, or a colleague in my organisation" : "an address I choose",
            copyWhy)}
      ${opt("both", "both", officerWhy || copyWhy)}
      ${approving ? opt("none", "nobody yet — I will send it later", "") : ""}
      <input type="email" class="copy-to" placeholder="you@example.com" autocomplete="email"
        value="${esc(rememberedCopyTo() || (account ? account.email : ""))}"
        style="margin-top:6px;width:100%;max-width:340px"
        ${["copy", "both"].includes(pick) ? "" : "hidden"}>
      ${!officerWhy && !d.reply_to ? `<div class="muted" style="font-size:12px;margin-top:6px">
        Replies from the officer will go to the address this site sends from, which nobody
        reads, until ALERTS_REPLY_TO is set to one you do.</div>` : ""}
    </div>`;
}

function wireSendChoice(box) {
  const input = box.querySelector(".copy-to");
  if (!input) return;
  box.querySelectorAll('.send-choice input[type="radio"]').forEach((r) => {
    r.onchange = () => { input.hidden = !["copy", "both"].includes(r.value); };
  });
}

function readSendChoice(box) {
  const picked = box.querySelector('.send-choice input[type="radio"]:checked');
  const send_to = picked ? picked.value : "none";
  const copy_to = ["copy", "both"].includes(send_to)
    ? box.querySelector(".copy-to").value.trim() : "";
  return { send_to, copy_to };
}

/* The address a notice went to, offered next time. Only once the site has
 * sent to it: kept as typed, a mistyped one came back on every notice after
 * and was refused each time. */
function rememberCopyTo(choice) {
  if (!choice || !choice.copy_to) return;
  try { localStorage.setItem(NOTICE_COPY_STORAGE, choice.copy_to); } catch { /* not kept */ }
}

function plainDiff(lines) {
  return lines
    .map((l) => `<div class="dl-${esc(l.kind)}">${esc(l.text) || "&nbsp;"}</div>`)
    .join("");
}

/* Returns an error object on failure rather than rendering it, so the caller
 * can show it next to whatever the reviewer was typing. */
async function decide(id, action, note, bodyText, sendTo) {
  const payload = { note: note || "", ...(sendTo || {}) };
  if (bodyText) payload.body_text = bodyText;
  try {
    await apiPost(`/v1/notices/${encodeURIComponent(id)}/${action}`, payload);
    rememberCopyTo(sendTo);
    route();
    return null;
  } catch (e) {
    return e;
  }
}

async function downloadNotice(id) {
  // Needs the auth header, so a plain link will not do.
  const res = await fetch(`/v1/notices/${encodeURIComponent(id)}.eml`, {
    headers: { ...CLIENT_HEADER, ...(apiKey ? { Authorization: `Bearer ${apiKey}` } : {}) },
  });
  if (!res.ok) {
    alert("Could not download the notice.");
    return;
  }
  const url = URL.createObjectURL(await res.blob());
  const a = document.createElement("a");
  a.href = url;
  a.download = `notice_${id}.eml`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

/* --------------------------------------------------------------- portfolio */

/* The key is the portfolio. It is kept here only so the page reopens without
 * being re-pasted; the copy that matters is the one saved in a file, because
 * browser storage is per-browser, is cleared by the things that clear browser
 * storage, and is gone on the next machine. The UI says so rather than
 * letting someone discover it. */
const PORTFOLIO_STORAGE = "foci.portfolio";

/* Signed in, the portfolio is the account's: read from it, and saved to it
 * on every change, so it is there on the next computer. Signed out, it is
 * this browser's, as before. */
function savedPortfolioKey() {
  if (account) return account.portfolio_key || "";
  try {
    return localStorage.getItem(PORTFOLIO_STORAGE) || "";
  } catch {
    return "";
  }
}

/* Signed in, this saves to the open one of the account's portfolios — or,
 * with none open, starts a new one — and an empty key closes it, leaving it in
 * the list. Callers that redraw the list wait for it. */
async function rememberPortfolioKey(key) {
  if (account) {
    account.portfolio_key = key || "";
    if (!key) account.portfolio_id = "";
    try {
      const r = await apiSend("PUT", "/v1/me/portfolio", { portfolio_key: key || "" });
      if (r && r.account) account = r.account;
    } catch (e) {
      console.warn("could not save the portfolio to the account", e);
    }
    return;
  }
  try {
    if (key) localStorage.setItem(PORTFOLIO_STORAGE, key);
    else localStorage.removeItem(PORTFOLIO_STORAGE);
  } catch { /* private mode: the file is the copy that counts anyway */ }
}

/* After any change to the portfolio: keep the new key — on the account when
 * signed in — and bring its alert list along. Signed in, the server also moves
 * the list to the new key, so an edit made on another computer, which this
 * browser's memory of the list knows nothing about, still reaches it. */
async function portfolioChanged(key) {
  await rememberPortfolioKey(key);
  await syncAlertList(key);
}

/* Adding to the portfolio is a button on the page for the thing being added,
 * never a side effect of looking at it. Searching for a company, or reading
 * its page, does not start watching it — that is a decision, and it is made
 * here. */
function addToPortfolioButton(keys, label) {
  if (!keys.length) return "";
  const many = keys.length > 1;
  return `
    <div class="actions">
      <button id="pf-add" data-keys="${esc(keys.join("|"))}">
        ${many ? `Add ${num(keys.length)} contractors to portfolio` : "Add to portfolio"}
      </button>
      <span class="muted" id="pf-add-status" style="font-size:12.5px;align-self:center">
        ${esc(label || "")}</span>
    </div>`;
}

function wireAddToPortfolio() {
  const button = document.getElementById("pf-add");
  if (!button) return;
  const status = document.getElementById("pf-add-status");
  button.onclick = async () => {
    const keys = button.dataset.keys.split("|").filter(Boolean);
    button.disabled = true;
    try {
      const d = await apiPost("/v1/portfolio/edit", {
        key: savedPortfolioKey(), add: keys,
      });
      await portfolioChanged(d.key);
      status.innerHTML = `Added. Portfolio now holds ${num(d.companies)}
        compan${d.companies === 1 ? "y" : "ies"} —
        <a href="#/portfolio">open it</a>. Save the key to a file from there.`;
      button.textContent = "Added";
    } catch (e) {
      button.disabled = false;
      status.textContent = e.message || String(e);
    }
  };
}

/* A portfolio that is a whole office: how far its watch has got. */
function scopeProgressCard(d) {
  const s = d.scope;
  const t = d.totals;
  const watch = s.watch;
  const pct = t.companies ? Math.round((t.screened_here / t.companies) * 100) : 0;
  return `<div class="card">
    <h2>Every contractor at ${esc(s.label)}</h2>
    <p class="muted" style="font-size:13px">${esc(s.about || "")}</p>
    <p>${num(t.companies)} contractor${t.companies === 1 ? "" : "s"} found so far${
      s.months_read.length ? `, from ${num(s.months_read.length)} month${
        s.months_read.length === 1 ? "" : "s"} of awards read in full` : ""};
      <strong>${num(t.screened_here)} screened</strong> (${pct}%).</p>
    <div class="bar-track" style="max-width:420px"><div class="bar-fill"
      style="width:${pct}%;background:var(--accent)"></div></div>
    <p class="muted" style="font-size:12.5px;margin-top:10px">${watch
      ? `${watch.catching_up ? "Still catching up: its watch runs at each screening time, "
                               + "reading awards and screening dozens of contractors each run."
          // Up to date at its last run, and due again since: a month has
          // passed for some, or the screening rules changed for all. It said
          // "Caught up" beside "Screen all 523 now" (November 2026).
          : s.due > 0 ? `${num(s.due)} ${s.due === 1 ? "is" : "are"} due a screen again: the `
                        + "screening rules have changed since, or a month has passed. Its "
                        + "watch starts on them at its next run, dozens each run."
                      : "Caught up: its watch runs once a day for new awards and "
                        + "contractors, and screens each again every month."}
         ${s.screening && s.screening.next ? `Screens run at ${esc(s.screening.times)}; the
           next is at ${esc(s.screening.next)}.` : ""}
         ${watch.last_run_id ? `<a href="#/screens/${encodeURIComponent(watch.last_run_id)}">Its
           latest run</a>.` : ""}`
      : `Nobody is watching this office yet, so nothing new is read.
         <a href="#/scope/${encodeURIComponent(s.id)}">Start watching it</a>.`}
      Email alerts below go out when any of them is flagged.</p>
    ${screenAllControls(watch, s.due ?? (t.companies - t.screened_here), t.companies)}
  </div>`;
}

/* An admin need not wait for the screening times: this runs the watch over
 * and over, each run screening as many contractors as fit in it, until every
 * one is done — for as long as this page stays open. */
/* The loop in hand, if any: it carries on while the reader moves between
 * pages, and the button and line on whichever page shows them follow it. */
let screenAll = null;

/* `left`: how many are due a screen — never screened, or screened before the
 * rules last changed or a month ago. `total`: every contractor of the office.
 * With some up to date the button says so: "Screen all 123 now" beside 523
 * contractors read as if 400 had gone missing (November 2026). */
function screenAllControls(watch, left, total) {
  const s = authStatus && authStatus.screening;
  if (!watch || !s || !s.admin || left <= 0) return "";
  const some = total > left;
  return `<div class="actions"><button class="primary" id="screen-all"
      data-watch="${esc(watch.watchlist_id)}">${some
        ? `Screen the ${num(left)} still due now` : `Screen all ${num(left)} now`}</button></div>
    <p class="muted" id="screen-all-status" role="status" style="font-size:12.5px">${some
      ? `${num(total - left)} of ${num(total)} are up to date; ${num(left)}
         ${left === 1 ? "is" : "are"} due a screen. ` : ""}For admins:
      runs one batch after another — dozens of contractors every few minutes — until every
      one not yet screened, or screened before the rules last changed, is done. Keep this
      page open; stop at any time.</p>`;
}

function showScreenAll() {
  const button = document.getElementById("screen-all");
  const status = document.getElementById("screen-all-status");
  if (!button || !screenAll || button.dataset.watch !== screenAll.watch) return;
  button.textContent = !screenAll.running ? "Screen the rest now"
    : screenAll.stop ? "Stopping after this batch…" : "Stop";
  button.disabled = !!(screenAll.running && screenAll.stop);
  button.hidden = !!screenAll.done;
  if (status) status.textContent = screenAll.text;
}

function wireScreenAll(scopeId) {
  const button = document.getElementById("screen-all");
  if (!button) return;
  showScreenAll();
  button.onclick = async () => {
    if (screenAll && screenAll.running) {
      screenAll.stop = true;
      showScreenAll();
      return;
    }
    const run = { watch: button.dataset.watch, running: true, stop: false, done: false,
                  text: "" };
    screenAll = run;
    const say = (text) => { run.text = text; showScreenAll(); };
    let batch = 0;
    try {
      while (!run.stop) {
        batch += 1;
        say(`Batch ${batch}: screening…`);
        const r = await apiPost(`/v1/watchlists/${encodeURIComponent(run.watch)}/run`, {});
        if (r.status === "scheduled") {
          say(`The site did not take this as an admin's run, so it waits for the next `
            + `screening time, ${r.next}. Check the admin key at the top right.`);
          break;
        }
        if (r.execute) await apiPost(r.execute, {}).catch(() => null);
        else await waitForRun(r.run_id);
        const p = (await api(`/v1/scopes/lookup?q=${encodeURIComponent(scopeId)}`,
                             { background: true })).progress;
        const line = `${num(p.contractors - (p.due ?? 0))} of ${num(p.contractors)} up to `
          + `date after batch ${batch}.`;
        if (!p.watch || !p.watch.catching_up || p.due === 0) {
          run.done = true;
          say(`${line} All done.`);
          break;
        }
        say(run.stop ? `${line} Stopped; the screening times carry on from here.` : line);
      }
    } catch (e) {
      say(e.message || String(e));
    }
    run.running = false;
    showScreenAll();
  };
}

/* Where screens run on a queue rather than inside the request: wait for it. */
async function waitForRun(runId) {
  for (;;) {
    await new Promise((resolve) => setTimeout(resolve, 5000));
    const d = await api(`/v1/screens/${encodeURIComponent(runId)}`, { background: true });
    if (!["queued", "running", "scheduled"].includes(d.status)) return d;
  }
}

function scopePager(d) {
  const s = d.scope;
  if (!s.offset && !s.more) return "";
  const shown = d.companies.length;
  return `<div class="pager">
    <span class="muted">${num(s.offset + 1)}–${num(s.offset + shown)} of
      ${num(d.totals.companies)}</span>
    ${s.offset ? `<a href="#/portfolio?from=${Math.max(0, s.offset - s.page)}">Previous</a>` : ""}
    ${s.more ? `<a href="#/portfolio?from=${s.offset + s.page}">Next ${num(s.page)}</a>` : ""}
  </div>`;
}

/* An office or agency, and the one button that watches all of it: its awards
 * read, its contractors screened in turn, a portfolio that is the office, and
 * email alerts on it. */
async function viewScope(id) {
  setBusy("Looking it up…");
  const d = await api(`/v1/scopes/lookup?q=${encodeURIComponent(id)}`);
  const s = d.scope;
  const p = d.progress;
  view.innerHTML = `
    <div class="page-head">
      <h1>${esc(s.label)}</h1>
      <div class="sub">${esc(s.about || (s.source === "fpds"
        ? "A contracting office, from the federal procurement record (FPDS)."
        : "An agency, from USAspending."))}</div>
    </div>

    ${p.watch ? `<div class="card">
      <h2>Already watched</h2>
      <p>${num(p.contractors)} contractor${p.contractors === 1 ? "" : "s"} found so far;
        ${num(p.screened)} screened.</p>
      <div class="actions"><button id="scope-open">Open its portfolio</button></div>
      ${screenAllControls(p.watch, p.due ?? (p.contractors - p.screened), p.contractors)}
    </div>` : ""}

    <div class="card">
      <h2>Watch every contractor${p.watch ? " — and add people to its alerts" : ""}</h2>
      <p class="muted">One step does all of it:</p>
      <ol class="muted">
        <li><strong>Read its awards.</strong> Every contract ${s.source === "fpds"
          ? "and other transaction this office awarded" : "this agency awarded"} in the period
          you choose, from the ${s.source === "fpds" ? "federal procurement record (FPDS)"
          : "USAspending record"} — whoever won them.</li>
        <li><strong>Screen each contractor in turn.</strong> Dozens each run, several runs a
          day until all are done, then each again every month. With hundreds of companies
          this takes days, not minutes; the portfolio shows how far it has got.${
          p.screening && p.screening.next ? ` Screens run at ${esc(p.screening.times)}; the
          first starts then, at ${esc(p.screening.next)}.` : ""}</li>
        <li><strong>Keep a portfolio that is the office.</strong> New contractors join it as
          their awards appear.</li>
        <li><strong>Email alerts.</strong> Whoever you list hears when any of them is flagged.
          Each address is asked to confirm first, unless it is yours.</li>
      </ol>
      <label class="field" style="display:block;margin-top:12px" for="scope-emails">Email
        alerts to <span class="muted">(one or more addresses; leave empty for none yet)</span></label>
      <input id="scope-emails" type="text" class="text-input" autocomplete="email"
        value="${esc(account ? account.email : "")}" placeholder="name@agency.gov"
        style="width:100%;max-width:420px;display:block;margin-top:6px">
      <label class="field" style="display:block;margin-top:12px" for="scope-months">Awards
        from the last</label>
      <select id="scope-months" class="text-input" style="margin-top:6px">
        <option value="6">6 months</option><option value="12" selected>12 months</option>
        <option value="24">24 months</option></select>
      <div class="actions"><button class="primary" id="scope-watch">Watch every
        contractor</button></div>
      <p class="muted" id="scope-status" role="status" style="font-size:12.5px"></p>
    </div>`;

  const openPortfolio = async () => {
    if (account) {
      const r = await apiPost("/v1/me/portfolios", { portfolio_key: d.portfolio_key });
      account = r.account;
    } else {
      await rememberPortfolioKey(d.portfolio_key);
    }
    rememberAlertListId("");
    location.hash = "#/portfolio";
  };
  const open = document.getElementById("scope-open");
  if (open) open.onclick = openPortfolio;
  wireScreenAll(s.id);

  document.getElementById("scope-watch").onclick = async () => {
    const button = document.getElementById("scope-watch");
    const status = document.getElementById("scope-status");
    button.disabled = true;
    status.textContent = "Setting it up…";
    try {
      const r = await apiPost("/v1/scopes/watch", {
        scope: s.id,
        emails: document.getElementById("scope-emails").value.split(/[\s,;]+/).filter(Boolean),
        months_back: Number(document.getElementById("scope-months").value),
      });
      // Where screens run inside a request (Vercel), this page runs the first.
      runScreenInRequest(r.run);
      if (account && r.account) account = r.account;
      else await rememberPortfolioKey(r.portfolio_key);
      rememberWatchlist(r.watchlist_id);       // so a visitor's Watchlists page lists it
      if (r.alerts && r.alerts.subscription) rememberAlertListId(r.alerts.subscription.subscription_id);
      location.hash = "#/portfolio";
    } catch (e) {
      status.textContent = e.message || String(e);
      button.disabled = false;
    }
  };
}

/* A portfolio row: a company with no awards or finding here is not screened
 * here; any other is rated as everywhere else. */
function portfolioRating(r) {
  if (!r.screened_here) return '<span class="pill">not screened here</span>';
  return ratingTag(r);
}

function portfolioTable(companies, removable = true) {
  const contractors = companies.filter((r) => r.kind !== "adviser");
  const firms = companies.filter((r) => r.kind === "adviser");

  // What the contractor last told the SEC it raised privately (Form D). Blank
  // until someone picks its SEC record on its page — see formdPicker.
  const raise = (r) => {
    if (!r.cik) return '<span class="muted" title="Pick its SEC record on the contractor page">—</span>';
    if (!r.formd_checked) return '<span class="muted">not checked yet</span>';
    if (!r.latest_raise) return '<span class="muted">none filed</span>';
    const x = r.latest_raise;
    return `${x.amount_sold === null || x.amount_sold === undefined ? "—" : money(x.amount_sold)}
      <span class="muted" style="font-size:12px">· ${esc(x.filed)}</span>`;
  };

  // Investment funds named after the contractor, as last looked up on its
  // page. The second line is what decides whether anyone hears about the next
  // one, so it is always shown; the foreign share is the largest any manager
  // reports for one of the funds itself.
  const pooled = (r) => {
    const f = r.funds;
    if (!f) return '<span class="muted" title="Look them up on the contractor page">not looked up</span>';
    if (!f.funds) return `none found <div class="muted" style="font-size:12px">${f.watching ? "alerts on" : "alerts off"}</div>`;
    return `${f.at_least ? "at least " : ""}${num(f.funds)}${f.read ? ` · ${money(f.raised)}` : ""}
      <div class="muted" style="font-size:12px">${f.watching ? "alerts on" : "alerts off"}${
        f.highest_non_us === null || f.highest_non_us === undefined ? ""
          : ` · <span title="The largest share owned outside the U.S. that a managing firm reports for any one of these funds, out of the ${num(f.with_figure)} with a figure">highest
              for one fund: <strong>${num(f.highest_non_us)}%</strong> owned outside the U.S.</span>`}${
        f.abroad ? ` · ${num(f.abroad)} based or run abroad` : ""}</div>`;
  };

  const contractorRows = contractors.map((r) => `
    <tr>
      <td>${linkEntity(r.page_key || r.entity_key, r.entity_name)}</td>
      <td>${portfolioRating(r)}</td>
      <td class="num">${r.contract_count ? num(r.contract_count) : "—"}</td>
      <td class="num">${r.obligated ? money(r.obligated) : "—"}</td>
      <td>${raise(r)}</td>
      <td>${pooled(r)}</td>
      <td>${r.last_screened ? day(r.last_screened) : "—"}</td>
      ${removable ? `<td><button class="linkish pf-remove" data-key="${esc(r.entity_key)}"
        data-name="${esc(r.entity_name)}" title="Take it off this portfolio">Remove</button></td>`
        : ""}
    </tr>`).join("");

  const firmRows = firms.map((r) => `
    <tr>
      <td><a href="#/adviser/${encodeURIComponent(r.crd)}">${esc(r.entity_name)}</a></td>
      <td>${r.adv_filing_date ? esc(r.adv_filing_date) : '<span class="pill">not read yet</span>'}</td>
      <td class="num">${r.screened_here ? num(r.fund_count) : "—"}</td>
      <td class="num">${r.fund_assets ? money(r.fund_assets) : "—"}</td>
      <td class="num">${r.foreign_owners === null || r.foreign_owners === undefined ? "—"
        : r.foreign_owners ? `<span class="pill warn">${num(r.foreign_owners)}</span>` : "none"}</td>
      <td><button class="linkish pf-remove" data-key="${esc(r.entity_key)}"
        data-name="${esc(r.entity_name)}" title="Take it off this portfolio">Remove</button></td>
    </tr>`).join("");

  return `
    ${contractors.length ? `<div class="table-wrap"><table>
      <thead><tr><th>Contractor</th><th>Latest rating</th><th class="num">Awards</th>
        <th class="num">Obligated</th><th title="From the company's latest SEC Form D">Latest private raise</th>
        <th title="Investment funds named after the company, and the money their latest notices report. Looked up on the contractor's page.">Funds named after it</th>
        <th>Screened</th>${removable ? "<th></th>" : ""}</tr></thead>
      <tbody>${contractorRows}</tbody></table></div>` : ""}
    ${firms.length ? `<h3 style="margin-top:${contractors.length ? "18px" : "0"}">Investment firms</h3>
      <div class="table-wrap"><table>
      <thead><tr><th>Firm</th><th>Latest Form ADV</th><th class="num">Private funds</th>
        <th class="num">Money in those funds</th>
        <th class="num" title="Owners of the firm that its Form ADV marks as companies based outside the United States">Owners outside the U.S.</th><th></th></tr></thead>
      <tbody>${firmRows}</tbody></table></div>` : ""}`;
}

/* ------------------------------------------------------ investment firms */

/* Form ADV is filed by investment firms — private equity, venture capital,
 * hedge fund managers — not by contractors. The firms that own or back a
 * contractor are the ones whose filings say when money is raised and how much
 * of it comes from outside the U.S., so they are added to a portfolio by name
 * and watched alongside the contractors. */
function advisersCard() {
  return `
    <div class="card">
      <h2>Watch an investment firm</h2>
      <p class="muted">Private equity, venture capital and other investment firms
      file a public form with the SEC — <strong>Form ADV</strong> — listing the funds
      they run, how much money is in each, how many investors, and how much of each
      is owned by investors outside the United States. Add the firms that own or back
      your contractors, and you will be told when they raise a new fund or when that
      foreign share changes. Contractors themselves do not file this form.</p>
      <div style="display:flex;gap:8px;flex-wrap:wrap">
        <input id="adv-q" placeholder="Firm name, e.g. Arlington Capital"
          style="flex:1;min-width:220px;padding:8px;border:1px solid var(--border);
          border-radius:8px;background:var(--surface-2);color:var(--text)">
        <button id="adv-search">Search</button>
      </div>
      <div id="adv-results" style="margin-top:10px"></div>
    </div>`;
}

function wireAdvisers() {
  const button = document.getElementById("adv-search");
  if (!button) return;
  const input = document.getElementById("adv-q");
  const out = document.getElementById("adv-results");
  const search = async () => {
    const q = input.value.trim();
    if (q.length < 2) return;
    out.textContent = "Searching the SEC's adviser database…";
    try {
      const d = await api(`/v1/advisers/search?q=${encodeURIComponent(q)}`);
      if (!d.firms.length) {
        out.textContent = d.detail || "No registered investment firm by that name.";
        return;
      }
      out.innerHTML = `<table><tbody>${d.firms.map((f) => `
        <tr><td><strong>${esc(f.name)}</strong>
          <span class="muted" style="font-size:12px"> · CRD ${esc(f.crd)}
          ${f.status ? " · " + esc(f.status.toLowerCase()) : ""}</span></td>
        <td style="text-align:right">
          <button class="adv-add" data-crd="${esc(f.crd)}" data-name="${esc(f.name)}">Watch</button>
        </td></tr>`).join("")}</tbody></table>`;
      out.querySelectorAll(".adv-add").forEach((b) => {
        b.onclick = async () => {
          b.disabled = true;
          b.textContent = "Adding…";
          const key = `CRD:${b.dataset.crd}`;
          try {
            const r = await apiPost("/v1/portfolio/edit", {
              key: savedPortfolioKey(), add: [key], names: { [key]: b.dataset.name },
            });
            await portfolioChanged(r.key);
            viewPortfolio();
          } catch (e) {
            b.disabled = false;
            b.textContent = "Watch";
            out.insertAdjacentHTML("beforeend",
              `<p class="muted">${esc(e.message || String(e))}</p>`);
          }
        };
      });
    } catch (e) {
      out.textContent = e.message || String(e);
    }
  };
  button.onclick = search;
  input.onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); search(); } };
}

/* ------------------------------------------------------------ email alerts */

const ALERT_LIST_STORAGE = "foci.alertlist";

function savedAlertListId() {
  try { return localStorage.getItem(ALERT_LIST_STORAGE) || ""; } catch { return ""; }
}

function rememberAlertListId(id) {
  try {
    if (id) localStorage.setItem(ALERT_LIST_STORAGE, id);
    else localStorage.removeItem(ALERT_LIST_STORAGE);
  } catch { /* the list still exists on the server */ }
}

/* When the portfolio changes, the alert list follows it — otherwise a firm
 * added today would quietly never be watched. */
async function syncAlertList(newKey) {
  const id = savedAlertListId();
  if (!id || !newKey) return;
  try {
    const d = await api("/v1/alerts", { background: true });
    const list = d.subscriptions.find((s) => s.subscription_id === id);
    if (!list) return;
    // Shown masked to a visitor of a public site, so not sent back: the
    // server keeps the addresses it has.
    await apiPost("/v1/alerts/subscriptions", {
      subscription_id: id, name: list.name,
      emails: list.can_edit_addresses === false ? [] : list.emails,
      portfolio_key: newKey, active: list.active,
    });
  } catch { /* shown as out of date on the portfolio page instead */ }
}

/* What saving the list did, carried across the redraw that follows it. */
let alertSaveNote = "";

function recipientRows(list) {
  const word = {
    confirmed: "gets alerts",
    pending: "not confirmed yet; nothing is sent until they do",
  };
  if (!(list.recipients || []).length) return "";
  return `<ul style="margin:6px 0 10px;padding-left:18px;font-size:13px">
    ${list.recipients.map((r) => `<li>${esc(r.email)}
      <span class="muted">· ${esc(word[r.status] || r.status)}</span></li>`).join("")}</ul>`;
}

/* The requests to confirm that saving sent, held back, or could not send. */
function consentNote(c) {
  if (!c) return "";
  const parts = [];
  if (c.asked.length) {
    parts.push(`Emailed ${c.asked.join(", ")} asking to confirm. Alerts start for each `
      + "address once it does; the email can take a minute, and may land in spam.");
  }
  if (c.waiting.length) parts.push(`${c.waiting.join(", ")} already had a request to confirm today.`);
  if (c.held.length) {
    parts.push(`The site has sent its day's requests to confirm, so ${c.held.join(", ")} `
      + "will be asked when the list is next saved, from tomorrow.");
  }
  for (const n of c.not_sent || []) {
    parts.push(`Could not email ${n.email} asking to confirm: ${n.detail}`);
  }
  return parts.join(" ");
}

function deliveryRows(deliveries) {
  if (!deliveries.length) {
    return '<p class="muted" style="font-size:12.5px">No alerts yet. The first one is sent when something changes after the list is saved.</p>';
  }
  const label = { sent: "sent", drafted: "written, not sent", failed: "failed",
                  partial: "sent to some" };
  return deliveries.map((d) => `
    <details style="margin:6px 0">
      <summary style="cursor:pointer;font-size:13px">
        <span class="pill${["failed", "partial"].includes(d.status) ? " warn" : ""}">${esc(label[d.status] || d.status)}</span>
        ${esc(d.subject)} <span class="muted">· ${esc(day(d.created_at))}
        · to ${esc(d.recipients.join(", "))}</span></summary>
      ${d.detail ? `<p class="muted" style="font-size:12px">${esc(d.detail)}</p>` : ""}
      <div class="notice-body" style="font-size:12.5px">${noticeBodyHtml(d.body_text)}</div>
    </details>`).join("");
}

async function alertsCard(key, portfolioName) {
  let d;
  try {
    d = await api("/v1/alerts");
  } catch (e) {
    return `<div class="card"><h2>Email alerts</h2><p class="muted">${esc(e.message || String(e))}</p></div>`;
  }
  const id = savedAlertListId();
  // Which list is "this one" is remembered by the browser, per website
  // address. On a new address — the site moved hosts, or a colleague opened
  // the same portfolio key — nothing is remembered, and offering "Start email
  // alerts" would create a second list for the same portfolio and email
  // everyone on it twice. A list already saved for this exact portfolio is
  // this portfolio's list.
  let list = d.subscriptions.find((s) => s.subscription_id === id);
  if (!list) {
    list = d.subscriptions.find((s) => s.portfolio_key === key);
    if (list) rememberAlertListId(list.subscription_id);
  }
  const deliveries = list ? d.deliveries.filter((x) => x.subscription_id === list.subscription_id) : [];
  const outOfDate = list && list.portfolio_key !== key;
  const mode = d.sending.mode;
  // A visitor to a public site adds people; the addresses already on the
  // list are shown masked and are taken off by their own link, or by
  // someone holding the admin key.
  const editable = list ? list.can_edit_addresses !== false : d.can_edit_addresses !== false;
  const note = alertSaveNote;
  alertSaveNote = "";

  return `
    <div class="card" id="alerts-card">
      <h2>Email alerts</h2>
      <p class="muted">Anyone on this list gets an email when something rated
      <strong>HIGH or CRITICAL</strong> happens to a company in this portfolio: a
      contractor flagged that seriously, foreign owners arriving at an investment firm or
      a fund's foreign share rising, a contractor raising money or moving abroad (Form D),
      or a fund named after a contractor set up abroad. Lower-rated changes — a new fund,
      a raise at home, a MEDIUM or LOW flag — are not emailed; they are on the
      contractor's or firm's page. Each email says <strong>what changed and where to
      look</strong>. It does not judge what the change means; that is left to the person
      reading it.</p>
      <p class="muted" style="font-size:12.5px">Two of these are switched on per contractor,
      on its page: fundraising notices once its SEC record has been picked under
      "${FORMD_TITLE}", and funds named after it once someone has looked them up under
      "${VEHICLES_TITLE}" and asked to be alerted.</p>

      <div class="${mode === "send" ? "muted" : "error"}" style="font-size:12.5px;margin:8px 0">
        ${esc(d.sending.explanation)}</div>

      ${list ? recipientRows(list) : ""}
      <label class="field" style="display:block">${list && !editable
        ? "Add people (one or more addresses)" : "Send to (one or more addresses)"}
        <textarea id="alert-emails" rows="2" style="width:100%;margin-top:4px"
          placeholder="name@agency.gov, colleague@example.com">${esc(list && editable ? list.emails.join(", ") : "")}</textarea>
      </label>
      ${!editable || (account && !account.vouched) ? `<p class="muted"
        style="font-size:12.5px">Each new address${account && !account.vouched
          ? ", apart from your own once you have confirmed it," : ""} is first
        sent an email asking it to confirm. Nothing else is sent to it until it does, and
        every alert ends with a link to unsubscribe.</p>` : ""}
      ${list && (list.opted_out || []).length ? `<p class="muted" style="font-size:12.5px">
        Unsubscribed themselves, from the link in an alert:
        ${list.opted_out.map((o) => `<span class="mono">${esc(o.email)}</span>
          (${esc(day(o.at))})`).join(", ")}.
        They are not emailed again, even if added back here; they can rejoin from that
        same link.</p>` : ""}
      ${list && (list.bounced || []).length ? `<div class="error" style="font-size:12.5px;margin:6px 0">
        <strong>Not being emailed:</strong>
        ${list.bounced.map((b) => `<div style="margin-top:4px">${esc(b.description)}
          ${b.kind === "complaint" || !editable ? "" : `<button class="ghost bounce-clear"
            data-email="${esc(b.email)}" style="margin-left:6px">Mail again</button>`}</div>`).join("")}
        ${editable ? `<div class="muted" style="margin-top:4px">If an address was mistyped,
          correct it in the box above. “Mail again” is for an address that has started working
          again.</div>` : ""}
      </div>` : ""}
      ${list && mode === "send" && !d.bounce_reports ? `<p class="muted" style="font-size:12px">
        This site is not told when an alert bounces, so a dead address goes on being sent to
        unnoticed. DEPLOY.md, “Hearing about bounces”, has the steps.</p>` : ""}
      ${outOfDate ? `<p class="muted" style="font-size:12.5px">This portfolio has changed
        since the list was saved. Save again to watch the new companies.</p>` : ""}
      <div class="actions">
        <button class="primary" id="alert-save">${list ? (editable ? "Update list" : "Add to list") : "Start email alerts"}</button>
        ${list ? `<button id="alert-run">Check now</button>
                  <button id="alert-test">Send a test email</button>
                  ${editable ? '<button class="ghost" id="alert-delete">Stop alerts</button>' : ""}` : ""}
      </div>
      ${note ? `<p style="font-size:12.5px;margin-top:8px">${esc(note)}</p>` : ""}
      <p class="muted" id="alert-status" style="font-size:12.5px;margin-top:8px">
        ${list && list.last_run_at ? `Last checked ${esc(day(list.last_run_at))}.` : ""}</p>
      ${list ? `<p class="muted" style="font-size:12px">A check runs when this page is
        opened and the last one was most of a day ago, and once a day on its own if the
        daily schedule has been set up. “Check now” runs one immediately.</p>` : ""}

      ${list ? `<h3 style="margin-top:14px">Recent alerts</h3>${deliveryRows(deliveries)}` : ""}
    </div>`;
}

/* What a check did, for the line under the buttons. */
const CHECK_NOT_RUN = ["already running", "paused", "recently checked"];

function describeCheck(r, portfolioName) {
  if (CHECK_NOT_RUN.includes(r.status)) return r.detail;
  const mine = (r.emails || []).find((e) => e.subscription === portfolioName) || {};
  const funds = r.funds || {};
  const checked = `Checked ${r.firms_checked} investment firm(s) and `
    + `${r.companies_checked || 0} contractor(s) with an SEC record`
    + (funds.watched ? `, and looked for new funds named after ${funds.watched} contractor(s)` : "")
    + (r.managers_checked ? ` and at the ${r.managers_checked} firm(s) managing those funds` : "")
    + (funds.error ? ". The list of new fund filings could not be read this time" : "") + ".";
  if (mine.status === "nothing new" || !mine.status) {
    return `${checked} Nothing new since the last alert${mine.below_bar
      ? ` rated HIGH or CRITICAL; ${num(mine.below_bar)} lower-rated update(s) are on the
         site, not emailed` : ""}.`;
  }
  const outcome = {
    sent: "emailed to this list",
    drafted: "written but not sent",
    partial: "emailed to some of this list — see Recent alerts",
    failed: "could not be sent, and will be tried again — see Recent alerts",
    "waiting for confirmation": "kept until someone on the list confirms their address",
    "nobody to send to": "not sent: nobody on this list can be emailed",
  }[mine.status] || mine.status;
  return `${checked} ${mine.items || 0} update(s), ${outcome}.`;
}

/* A free instance has no clock of its own to run a daily check, so opening the
 * portfolio asks for one. The server runs it only if this list has gone most
 * of a day without, and the page does not wait: the answer, when it comes,
 * updates the line under the buttons. */
let dueCheckAsked = 0;
function checkIfDue(portfolioName) {
  if (Date.now() - dueCheckAsked < 10 * 60 * 1000) return;   // once per visit, not per redraw
  dueCheckAsked = Date.now();
  apiPost("/v1/alerts/run?only_if_due=true", {}).then((r) => {
    if (r.status !== "checked") return;
    const status = document.getElementById("alert-status");
    if (!status) return;                // the reader has moved to another page
    const changed = (r.emails || []).some((e) => e.status !== "nothing new");
    if (changed) viewPortfolio();       // new entries under Recent alerts
    else status.textContent = describeCheck(r, portfolioName);
  }).catch(() => { /* the daily schedule and "Check now" remain */ });
}

function wireAlerts(key, portfolioName) {
  const status = document.getElementById("alert-status");
  const save = document.getElementById("alert-save");
  if (!save) return;
  if (document.getElementById("alert-run")) checkIfDue(portfolioName);
  document.querySelectorAll(".bounce-clear").forEach((btn) => {
    btn.onclick = async () => {
      btn.disabled = true;
      try {
        await apiSend("DELETE", `/v1/alerts/bounces/${encodeURIComponent(btn.dataset.email)}`);
        viewPortfolio();
      } catch (e) {
        btn.disabled = false;
        status.textContent = e.message || String(e);
      }
    };
  });
  save.onclick = async () => {
    save.disabled = true;
    try {
      const r = await apiPost("/v1/alerts/subscriptions", {
        subscription_id: savedAlertListId(),
        name: portfolioName || "Portfolio",
        emails: [document.getElementById("alert-emails").value],
        portfolio_key: key,
      });
      rememberAlertListId(r.subscription.subscription_id);
      alertSaveNote = [
        (r.declined || []).length ? `Not added: ${r.declined.join(", ")} unsubscribed `
          + "themselves, and can rejoin from the link in their last alert." : "",
        consentNote(r.consent)].filter(Boolean).join(" ");
      viewPortfolio();
    } catch (e) {
      save.disabled = false;
      status.textContent = e.message || String(e);
    }
  };

  const run = document.getElementById("alert-run");
  if (run) {
    run.onclick = async () => {
      run.disabled = true;
      status.textContent = "Checking every firm and contractor in the portfolio…";
      try {
        const r = await apiPost("/v1/alerts/run", {});
        status.textContent = describeCheck(r, portfolioName);
        if (CHECK_NOT_RUN.includes(r.status)) {
          run.disabled = false;
          return;
        }
        setTimeout(viewPortfolio, 2500);
      } catch (e) {
        run.disabled = false;
        status.textContent = e.message || String(e);
      }
    };
    document.getElementById("alert-test").onclick = async () => {
      status.textContent = "Sending a test…";
      try {
        const r = await apiPost(`/v1/alerts/subscriptions/${encodeURIComponent(savedAlertListId())}/test`, {});
        status.textContent = {
          sent: `Test sent to ${r.recipients.join(", ")}. It can take a minute to arrive; check spam too.`,
          drafted: `Test written but not sent: ${r.detail}`,
          partial: `Test sent to some addresses only. ${r.detail}`,
          failed: `Test not sent. ${r.detail}`,
          waiting: `Test not sent. ${r.detail}`,
        }[r.status] || `Test ${r.status}: ${r.detail}`;
        if (r.status !== "waiting") setTimeout(viewPortfolio, 4000);
      } catch (e) {
        status.textContent = e.message || String(e);
      }
    };
    const stop = document.getElementById("alert-delete");
    if (stop) {
      stop.onclick = async () => {
        try {
          await apiSend("DELETE", `/v1/alerts/subscriptions/${encodeURIComponent(savedAlertListId())}`);
        } catch (e) {
          status.textContent = e.message || String(e);
          return;
        }
        rememberAlertListId("");
        viewPortfolio();
      };
    }
  }
}

/* ------------------------------------------------------------ one firm */

/* Who owns the investment firm itself: Schedule A (direct owners and top
 * executives) and Schedule B (who owns those owners). The form marks each
 * owner as a person, a U.S. company or a foreign company and stops there — no
 * country, and nothing about a person's nationality — so the page says exactly
 * that much and no more. */
function ownersCard(s, links) {
  const title = "Who owns and runs this firm";
  if (!s.owners_read) {
    return `<div class="card" id="owners-card"><h2>${title}</h2>
      <p class="muted">The ownership pages of this filing could not be read here. They
      are Schedule A and Schedule B of the full form:
      <a class="linkish" href="${esc(links.form)}" target="_blank" rel="noopener noreferrer">open it →</a></p></div>`;
  }
  const owners = s.owners || [];
  const direct = owners.filter((o) => !o.indirect);
  const indirect = owners.filter((o) => o.indirect);
  const foreign = owners.filter((o) => o.foreign);
  const what = (o) => ({
    I: "Person", DE: "U.S. company",
    FE: '<span class="pill warn">company outside the U.S.</span>',
  }[o.kind] || "—");
  const yes = (v) => (v ? "Yes" : "No");
  const share = (o) => (o.code === "F" ? "General partner, trustee or manager"
    : o.code === "NA" && !o.indirect ? "Under 5%, or none" : esc(o.share || "—"));

  // People are filed "Last, First, Middle" and shown first-name-first; the
  // tooltip keeps the filed form, since not every filer follows the order.
  const name = (o) => `<span title="As filed: ${esc(o.name)}">${esc(o.display)}</span>`;

  return `<div class="card" id="owners-card">
    <h2>${title}</h2>
    <p class="muted">From the firm's own filing. The form marks each owner as a person, a
    U.S. company, or a company based outside the United States. It does not say which
    country, and it does not record the nationality of people. “Control” is the form's
    word for the power to direct the firm's management or policies.</p>
    <p>${foreign.length
      ? `<strong>${num(foreign.length)} of the ${num(owners.length)}</strong> names listed
         ${foreign.length === 1 ? "is a company" : "are companies"} based outside the United States:
         ${foreign.map((o) => esc(o.display)).join(", ")}.`
      : `None of the ${num(owners.length)} names listed is marked as a company based outside
         the United States.`}</p>

    <h3>Direct owners and top executives <span class="muted" style="font-weight:400">· Schedule A</span></h3>
    ${direct.length ? `<table>
      <thead><tr><th>Name</th><th>What it is</th><th>Role</th><th>Since</th>
        <th>Owns</th><th>Has control</th></tr></thead>
      <tbody>${direct.map((o) => `<tr>
        <td>${name(o)}</td><td>${what(o)}</td>
        <td>${esc((o.title || "—").toLowerCase())}</td><td>${esc(o.since || "—")}</td>
        <td>${share(o)}</td><td>${yes(o.control)}</td></tr>`).join("")}</tbody></table>`
      : '<p class="muted">None listed.</p>'}

    <h3 style="margin-top:16px">Who owns those owners <span class="muted" style="font-weight:400">· Schedule B</span></h3>
    ${indirect.length ? `<p class="muted" style="font-size:12.5px">Each row is one step up
      the chain: the name on the left owns the share shown of the name in the “Of” column.</p>
      <table>
      <thead><tr><th>Name</th><th>What it is</th><th>Owns</th><th>Of</th><th>Since</th>
        <th>Has control</th></tr></thead>
      <tbody>${indirect.map((o) => `<tr>
        <td>${name(o)}</td><td>${what(o)}</td><td>${share(o)}</td>
        <td>${esc(o.through || "—")}</td><td>${esc(o.since || "—")}</td>
        <td>${yes(o.control)}</td></tr>`).join("")}</tbody></table>`
      : `<p class="muted">The firm lists no owners behind its owners. That is usual when
         every direct owner is a person.</p>`}
  </div>`;
}

async function viewAdviser(crd) {
  setBusy("Reading this firm's Form ADV from the SEC — the first time takes a few seconds…");
  const d = await api(`/v1/advisers/${encodeURIComponent(crd)}`);
  const s = d.snapshot || {};
  // Highest foreign share first: on a firm with dozens of funds that is the
  // column a reader came for, and alphabetical order buried it.
  const funds = [...(s.funds || [])].sort((a, b) =>
    (b.owned_by_non_us_pct ?? -1) - (a.owned_by_non_us_pct ?? -1)
    || (b.gross_asset_value || 0) - (a.gross_asset_value || 0));
  const pct = (v) => (v === null || v === undefined ? "—" : `${v}%`);
  const mostlyForeign = funds.filter((f) => (f.owned_by_non_us_pct ?? 0) > 50).length;
  const abroad = funds.filter((f) => f.country && !/^united states$/i.test(f.country)).length;
  const foreignOwners = (s.owners || []).filter((o) => o.foreign).length;

  view.innerHTML = `
    <div class="breadcrumb"><a href="#/portfolio">Portfolio</a> › Investment firm</div>
    <div class="page-head">
      <h1>${esc(s.name || "CRD " + crd)}</h1>
      <div class="sub">CRD ${esc(crd)} · ${esc(s.office || "")}
        · latest Form ADV ${esc(s.filing_date || "unknown")}
        ${s.filing_kind ? "(" + esc(s.filing_kind.toLowerCase()) + ")" : ""}</div>
    </div>

    <div class="grid cols-4">
      ${statCard("Private funds", s.funds_read ? num(funds.length) : "—")}
      ${statCard("Funds more than half owned outside the U.S.", s.funds_read ? num(mostlyForeign) : "—")}
      ${statCard("Funds set up outside the U.S.", s.funds_read ? num(abroad) : "—")}
      ${statCard("Owners of the firm based outside the U.S.", s.owners_read ? num(foreignOwners) : "—")}
    </div>

    <div class="card">
      <h2>Private funds this firm runs</h2>
      <p class="muted">From the firm's own filing — <strong>Schedule D, Section 7.B.(1)</strong>
      of Form ADV. A private fund is a pool of money collected from investors and invested
      on their behalf, often by buying companies. The last column is the share of each fund
      owned by people or organisations based <strong>outside the United States</strong>;
      funds are listed with the highest share first. Who owns the firm itself is
      <a href="#" id="to-owners">further down</a>.</p>
      ${s.funds_read ? (funds.length ? `<table>
        <thead><tr><th>Fund</th><th class="num">Money in the fund</th>
          <th class="num">Investors</th><th>Set up in</th>
          <th class="num">Owned outside the U.S.</th></tr></thead>
        <tbody>${funds.map((f) => `<tr>
          <td>${esc(f.name)}<div class="muted" style="font-size:11.5px">${esc(f.fund_id)}</div>
            ${((d.named_after || {})[f.fund_id] || []).map((c) => `<div style="font-size:12px;
              margin-top:4px;padding-left:8px;border-left:2px solid var(--accent)">Named after
              <a href="#/entity/${encodeURIComponent(c.entity_key)}">${esc(c.phrase)}</a>, a
              contractor whose funds were looked up here. The link is the name only.</div>`).join("")}</td>
          <td class="num">${f.gross_asset_value === null || f.gross_asset_value === undefined
            ? "—" : money(f.gross_asset_value)}</td>
          <td class="num">${f.investors === null ? "—" : num(f.investors)}</td>
          <td>${esc([f.state, f.country].filter(Boolean).join(", ") || "—")}</td>
          <td class="num"><strong>${pct(f.owned_by_non_us_pct)}</strong></td>
        </tr>`).join("")}</tbody></table>`
        : '<p class="muted">This firm reports no private funds.</p>')
        : '<p class="muted">The funds section could not be read from this filing. The links below open it directly.</p>'}
      <div class="actions">
        <a class="linkish" href="${esc(d.links.summary)}" target="_blank" rel="noopener noreferrer">Firm summary on the SEC's adviser site →</a>
        <a class="linkish" href="${esc(d.links.form)}" target="_blank" rel="noopener noreferrer">Full Form ADV (PDF) →</a>
      </div>
    </div>

    ${ownersCard(s, d.links)}

    ${(s.related_firms || []).length ? `<div class="card">
      <h2>Related firms</h2>
      <p class="muted">Firms often set up a separate partnership to run each fund. A new
      one appearing here often comes with a new fund.</p>
      <ul style="margin:0;padding-left:20px">${s.related_firms.map((n) => `<li>${esc(n)}</li>`).join("")}</ul>
    </div>` : ""}

    <div class="card">
      <h2>Changes seen</h2>
      ${d.changes.length ? d.changes.map((c) => `
        <div style="border-left:3px solid var(--accent);padding:4px 12px;margin:10px 0">
          <div><strong>${esc(c.headline)}</strong> <span class="muted" style="font-size:12px">· ${esc(day(c.detected_at))}</span></div>
          ${c.detail ? `<div>${esc(c.detail)}</div>` : ""}
          <div class="muted" style="font-size:12.5px"><em>What this is:</em> ${esc(c.explainer)}</div>
          <div class="muted" style="font-size:12.5px"><em>Where to look:</em> ${esc(c.where)}</div>
        </div>`).join("")
        : `<p class="muted">None yet. The first reading is the starting point; changes are
           reported from the next filing on.</p>`}
      <div class="actions"><button id="adv-refresh">Check for a new filing now</button></div>
    </div>`;

  document.getElementById("to-owners").onclick = (e) => {
    e.preventDefault();     // the page routes on the hash, so no #anchor links
    document.getElementById("owners-card")?.scrollIntoView({ behavior: "smooth" });
  };
  document.getElementById("adv-refresh").onclick = async () => {
    setBusy("Checking the SEC for a new filing…");
    await api(`/v1/advisers/${encodeURIComponent(crd)}?refresh=true`);
    viewAdviser(crd);
  };
}

async function viewPortfolio(params) {
  const key = savedPortfolioKey();
  const from = params ? Math.max(0, Number(params.get("from")) || 0) : 0;
  const mine = await myPortfolios();
  if (!key) {
    view.innerHTML = portfolioEmpty("", "", mine);
    wirePortfolio(null);
    wireMyPortfolios();
    wireAdvisers();
    return;
  }
  setBusy("Opening portfolio…");
  let d;
  try {
    d = await apiPost("/v1/portfolio", { key, offset: from }, { page: true });
  } catch (e) {
    if (e && e.navigatedAway) throw e;
    // A stored key that no longer loads must not trap the page: show the
    // reason and the form, with the key still in the box to be corrected.
    view.innerHTML = portfolioEmpty(key, e.message || String(e), mine);
    wirePortfolio(null);
    wireMyPortfolios();
    wireAdvisers();
    return;
  }

  const unscreened = d.companies.filter((c) => !c.screened_here && c.kind !== "adviser").length;
  const alertsHtml = await alertsCard(key, d.name);
  view.innerHTML = `
    <div class="page-head">
      <h1>${esc(d.name)}</h1>
      <div class="sub">${num(d.totals.companies)} compan${d.totals.companies === 1 ? "y" : "ies"}
        · ${d.scope ? "every contractor its awards name, as far as read"
                    : `saved ${day(d.created_at)}`}${mine && mine.portfolios.length > 1
          ? ` · <button type="button" class="linkish" id="pf-mine-jump">one of
              ${num(mine.portfolios.length)} in your account</button>` : ""}</div>
    </div>

    <div class="grid cols-4">
      ${statCard("Obligated", money(d.totals.obligated))}
      ${statCard("Awards", num(d.totals.contracts))}
      ${statCard("Companies", num(d.totals.companies))}
      ${statCard("Screened here", num(d.totals.screened_here))}
    </div>

    ${Object.keys(d.ratings || d.severity || {}).length ? `
    <div class="card">
      <h2>By latest rating</h2>
      ${severityChart(d.severity, d.ratings)}
    </div>` : ""}

    ${d.scope ? scopeProgressCard(d) : ""}

    <div class="card">
      <h2>Companies</h2>
      ${unscreened && !d.scope ? `<div class="muted" style="font-size:12px;margin-bottom:10px">
        ${num(unscreened)} of these ${unscreened === 1 ? "has" : "have"} not been
        screened on this deployment. They are listed because that is the useful
        half of the answer — it is what to screen next, and leaving them out
        would make the portfolio look complete when it is not.</div>` : ""}
      ${portfolioTable(d.companies, !d.scope)}
      ${d.scope ? scopePager(d) : ""}
    </div>

    ${alertsHtml}

    ${emailCard()}

    ${advisersCard()}

    ${myPortfoliosCard(mine)}

    <div class="card">
      <h2>Your key</h2>
      <div class="muted" style="font-size:12px;margin-bottom:10px">
        This portfolio <strong>is</strong> this text. Keep it in a file: it opens
        the same dashboard in another browser, on another machine, or against a
        database that has been rebuilt from nothing. It is not a password — it
        holds the company names and nothing else — but anyone you send it to can
        open the same list.</div>
      <div class="code" id="portfolio-key" style="white-space:pre-wrap;word-break:break-all">${esc(key)}</div>
      <div class="actions">
        <button class="primary" id="pf-save">Save to a file</button>
        <button id="pf-copy">Copy</button>
        <button class="ghost" id="pf-forget"
          title="${account ? "It stays in your account's portfolios" : ""}">${
          account ? "Close this portfolio" : "Forget on this browser"}</button>
      </div>
    </div>`;
  wirePortfolio(d.name);
  wireMyPortfolios();
  if (d.scope) wireScreenAll(d.scope.id);
  wireAlerts(key, d.name);
  wireEmail(key);
  wireRemove(key);
  wireAdvisers();
}

/* The account's portfolios — one per client, say — each opening on any
 * computer its owner signs in from. Null when signed out, or if the list
 * could not be read; the open portfolio still works without it. */
async function myPortfolios() {
  if (!account) return null;
  try {
    return await api("/v1/me/portfolios");
  } catch {
    return null;
  }
}

function myPortfoliosCard(mine) {
  if (!mine) return "";
  const rows = mine.portfolios.map((p) => {
    const open = p.portfolio_id === mine.open;
    return `<tr>
      <td>${open ? `<strong>${esc(p.name)}</strong> <span class="pill">open</span>` : esc(p.name)}</td>
      <td class="num">${p.scope ? "whole office" : p.companies === null ? "—"
        : num(p.companies)}</td>
      <td>${day(p.updated_at)}</td>
      <td>${open ? "" : `<button class="linkish pf-mine-open"
          data-id="${esc(p.portfolio_id)}">Open</button> · `}<button class="linkish pf-mine-remove"
          data-id="${esc(p.portfolio_id)}" data-name="${esc(p.name)}">Remove</button></td>
    </tr>`;
  }).join("");
  return `<div class="card" id="pf-mine">
    <h2>Your portfolios</h2>
    <p class="muted" style="font-size:12.5px">Saved to your account, so each opens on any
      computer you sign in from. Keep one per client, or per programme; each has its own
      alert list.</p>
    ${rows ? `<div class="table-wrap"><table>
      <thead><tr><th>Portfolio</th><th class="num">Companies</th><th>Changed</th><th></th></tr></thead>
      <tbody>${rows}</tbody></table></div>` : '<p class="muted">None yet.</p>'}
    ${mine.open ? `<div class="actions"><button id="pf-mine-new">Start another</button></div>` : ""}
    <p class="muted" id="pf-mine-status" style="font-size:12.5px"></p>
  </div>`;
}

function wireMyPortfolios() {
  const jump = document.getElementById("pf-mine-jump");
  if (jump) jump.onclick = () => document.getElementById("pf-mine").scrollIntoView({ behavior: "smooth" });
  const status = document.getElementById("pf-mine-status");
  const fail = (e) => { if (status) status.textContent = e.message || String(e); };
  document.querySelectorAll(".pf-mine-open").forEach((b) => {
    b.onclick = async () => {
      b.disabled = true;
      try {
        const r = await apiPost(`/v1/me/portfolios/${encodeURIComponent(b.dataset.id)}/open`, {});
        account = r.account;
        // Each portfolio's alert list is found again by its key.
        rememberAlertListId("");
        viewPortfolio();
        window.scrollTo(0, 0);
      } catch (e) { b.disabled = false; fail(e); }
    };
  });
  document.querySelectorAll(".pf-mine-remove").forEach((b) => {
    b.onclick = async () => {
      if (!confirm(`Take “${b.dataset.name}” out of your account? Save its key first if `
                   + "you may want it again. Its alert list, if it has one, keeps going: "
                   + "the people on it chose to be.")) return;
      b.disabled = true;
      try {
        await apiSend("DELETE", `/v1/me/portfolios/${encodeURIComponent(b.dataset.id)}`);
        if (account && account.portfolio_id === b.dataset.id) {
          account.portfolio_id = "";
          account.portfolio_key = "";
          rememberAlertListId("");
        }
        viewPortfolio();
      } catch (e) { b.disabled = false; fail(e); }
    };
  });
  const fresh = document.getElementById("pf-mine-new");
  if (fresh) {
    fresh.onclick = async () => {
      await rememberPortfolioKey("");
      rememberAlertListId("");
      viewPortfolio();
      window.scrollTo(0, 0);
    };
  }
}

/* Emailing the portfolio: its companies, their latest severity, a link that
 * opens it, and its key. Only signed in, because the email says who sent it. */
function emailCard() {
  if (!account) return "";
  return `<div class="card">
    <h2>Email this portfolio</h2>
    <p class="muted" style="font-size:12.5px">Sends the companies, the latest severity of
      each, a link that opens this portfolio, and its key. To someone else it says it came
      from you, and their replies come to you. Up to 10 addresses at a time.${account.vouched
        ? "" : ` From an account made by signing up it goes to you, and to colleagues in
        your organisation who have confirmed their address${account.email_verified ? ""
          : " — once you have confirmed yours"}. To share it with anyone else, copy the
        key below and send it yourself.`}</p>
    <label class="field" style="display:block">To
      <input id="pf-mail-to" type="text" value="${esc(account.email)}" autocomplete="email"
        style="width:100%;margin-top:4px"></label>
    <label class="field" style="display:block;margin-top:8px">A note (optional)
      <textarea id="pf-mail-note" rows="2" style="width:100%;margin-top:4px"></textarea></label>
    <div class="actions"><button class="primary" id="pf-mail-send">Send</button></div>
    <p class="muted" id="pf-mail-status" style="font-size:12.5px"></p>
  </div>`;
}

function wireEmail(key) {
  const send = document.getElementById("pf-mail-send");
  if (!send) return;
  const status = document.getElementById("pf-mail-status");
  send.onclick = async () => {
    send.disabled = true;
    status.textContent = "Sending…";
    try {
      const r = await apiPost("/v1/portfolio/email", {
        key, to: [document.getElementById("pf-mail-to").value],
        note: document.getElementById("pf-mail-note").value,
      });
      status.textContent = {
        sent: `Sent to ${r.recipients.join(", ")}. It can take a minute; check spam too.`,
        partial: `Sent to some only. ${r.detail}`,
        drafted: `Not sent. ${r.detail}`,
        failed: `Not sent. ${r.detail}`,
      }[r.status] || `${r.status}: ${r.detail}`;
    } catch (e) {
      status.textContent = e.message || String(e);
    }
    send.disabled = false;
  };
}

/* Taking a company off the portfolio. Asked first: the alert list following
 * the portfolio stops watching it too. */
function wireRemove(key) {
  document.querySelectorAll(".pf-remove").forEach((b) => {
    b.onclick = async () => {
      if (!confirm(`Take ${b.dataset.name} off this portfolio? Its alert list, if it has `
                   + "one, stops watching it too.")) return;
      b.disabled = true;
      try {
        const d = await apiPost("/v1/portfolio/edit", { key, remove: [b.dataset.key] });
        if (!d.key) {
          alert("A portfolio needs at least one company. To start again, use "
                + "“Forget on this browser”.");
          b.disabled = false;
          return;
        }
        await portfolioChanged(d.key);
        viewPortfolio();
      } catch (e) {
        b.disabled = false;
        alert(e.message || String(e));
      }
    };
  });
}

/* A portfolio sent by email: the link carries its key. Opening it replaces the
 * portfolio open in this browser, so the page says so first. */
async function viewOpenPortfolio(key) {
  setBusy("Reading the portfolio…");
  let d;
  try {
    d = await apiPost("/v1/portfolio", { key });
  } catch (e) {
    showError({ title: "That portfolio link did not open", message: e.message || String(e) });
    return;
  }
  const here = savedPortfolioKey();
  const replacing = here && here !== key;
  view.innerHTML = `
    <div class="page-head">
      <h1>${esc(d.name)}</h1>
      <div class="sub">A portfolio of ${num(d.totals.companies)}
        compan${d.totals.companies === 1 ? "y" : "ies"}, sent by email.</div>
    </div>
    <div class="card">
      <p>${account
        ? "Opening it adds it to your account's portfolios. Any you have already stay there."
        : replacing
          ? "Opening it replaces the portfolio open in this browser. Save that one's key first if you want it back."
          : "Open it to see the dashboard."}</p>
      <div class="actions">
        <button class="primary" id="po-open">Open it</button>
        <a href="#/portfolio" class="ghost" style="align-self:center">Cancel</a>
      </div>
      <p class="muted" id="po-status" style="font-size:12.5px"></p>
    </div>`;
  document.getElementById("po-open").onclick = async () => {
    if (account) {
      try {
        const r = await apiPost("/v1/me/portfolios", { portfolio_key: key });
        account = r.account;
      } catch (e) {
        document.getElementById("po-status").textContent = e.message || String(e);
        return;
      }
    } else {
      await rememberPortfolioKey(key);
    }
    rememberAlertListId("");
    location.hash = "#/portfolio";
  };
}

function portfolioEmpty(key = "", error = "", mine = null) {
  return `
    <div class="page-head">
      <h1>Portfolio</h1>
      <div class="sub">A saved dashboard of the companies you watch.</div>
    </div>

    ${error ? `<div class="error"><strong>That key did not open</strong>
      <div class="muted" style="margin-top:6px">${esc(error)}</div></div>` : ""}

    ${mine && mine.portfolios.length ? myPortfoliosCard(mine) : ""}

    <div class="card">
      <h2>Open a saved portfolio</h2>
      <p class="muted">Paste the key you saved. Line breaks from a text file are
      fine.</p>
      <textarea id="pf-key-input" rows="4" placeholder="FOCI-PORTFOLIO-1.…"
        style="width:100%;font-family:var(--mono);font-size:12.5px">${esc(key)}</textarea>
      <div class="actions"><button class="primary" id="pf-open">Open</button></div>
    </div>

    <div class="card">
      <h2>Build a new portfolio</h2>
      <p class="muted">One company per line — a UEI, or the name as it appears on
      an award. You will get a key back to save.</p>
      <input id="pf-name" placeholder="Name this portfolio" style="width:100%;
        padding:8px;border:1px solid var(--border);border-radius:8px;
        background:var(--surface-2);color:var(--text);margin-bottom:8px">
      <textarea id="pf-companies" rows="6" placeholder="UEI123456789&#10;LOCKHEED MARTIN CORPORATION"
        style="width:100%;font-family:var(--mono);font-size:12.5px"></textarea>
      <div class="actions">
        <button class="primary" id="pf-build">Build key</button>
        <button id="pf-build-screened">Use everything screened here</button>
      </div>
    </div>

    ${advisersCard()}`;
}

function downloadPortfolioKey(key, name) {
  const safe = (name || "portfolio").replace(/[^a-z0-9]+/gi, "-").toLowerCase();
  const body =
    `# foci-screen portfolio key\n` +
    `# Keep this file. Paste the line below into the Portfolio page to reopen\n` +
    `# this dashboard — on any machine, against any deployment.\n\n${key}\n`;
  const url = URL.createObjectURL(new Blob([body], { type: "text/plain" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = `${safe}.foci-key.txt`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

function wirePortfolio(loadedName) {
  const open = document.getElementById("pf-open");
  if (open) {
    open.onclick = async () => {
      const typed = document.getElementById("pf-key-input").value.trim();
      if (!typed) return;
      await rememberPortfolioKey(typed);
      rememberAlertListId("");
      viewPortfolio();
    };
  }

  const build = document.getElementById("pf-build");
  if (build) {
    const mint = async (companies) => {
      if (!companies.length) {
        showError({ title: "Nothing to build",
                    message: "Add at least one company, one per line." });
        return;
      }
      try {
        const d = await apiPost("/v1/portfolio/key", {
          name: document.getElementById("pf-name").value.trim() || "Portfolio",
          companies,
        });
        await rememberPortfolioKey(d.key);
        rememberAlertListId("");
        viewPortfolio();
      } catch (e) {
        showError(e);
      }
    };
    build.onclick = () => mint(
      document.getElementById("pf-companies").value
        .split("\n").map((s) => s.trim()).filter(Boolean));

    document.getElementById("pf-build-screened").onclick = async () => {
      const d = await api("/v1/search?q=&kind=entity&limit=100");
      await mint((d.entities || []).map((e) => e.entity_key));
    };
  }

  const save = document.getElementById("pf-save");
  if (save) {
    save.onclick = () => downloadPortfolioKey(savedPortfolioKey(), loadedName);
    document.getElementById("pf-copy").onclick = async () => {
      const button = document.getElementById("pf-copy");
      try {
        await navigator.clipboard.writeText(savedPortfolioKey());
        button.textContent = "Copied";
      } catch {
        // Clipboard access is refused in plenty of ordinary situations.
        button.textContent = "Select the key above to copy";
      }
      setTimeout(() => { button.textContent = "Copy"; }, 2500);
    };
    document.getElementById("pf-forget").onclick = async () => {
      await rememberPortfolioKey("");
      rememberAlertListId("");
      viewPortfolio();
    };
  }
}

/* --------------------------------------------------------------- screening */

/* What this tenant screens for, and what it wants to be told about. Every
 * label comes from the server's catalogue, so the page cannot offer a choice
 * the engine does not understand. Saving is explicit, and the preview runs
 * the real decision over past findings before anything changes — choosing a
 * notice threshold without seeing what it does is guessing. */
/* An option's key as its name, in sentence case like the words beside it:
 * "first_seen" is "First seen", "IP_COLLATERAL" is "IP collateral". */
const OPTION_ACRONYMS = new Set(["FOCI", "IP", "SEC", "SAM", "USPTO"]);
function optionName(key) {
  const words = String(key || "").split("_").filter(Boolean).map((w) =>
    (OPTION_ACRONYMS.has(w.toUpperCase()) ? w.toUpperCase() : w.toLowerCase()));
  const text = words.join(" ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function checkboxes(name, options, selected, hint = {}) {
  return Object.entries(options).map(([value, label]) => `
    <label class="check">
      <input type="checkbox" name="${esc(name)}" value="${esc(value)}"
        ${selected.includes(value) ? "checked" : ""}>
      <span><strong>${esc(optionName(value))}</strong>
        <span class="muted"> — ${esc(typeof label === "string" ? label : label.label)}</span>
        ${hint[value] ? `<span class="muted" style="font-size:11.5px"> (${esc(hint[value])})</span>` : ""}
      </span>
    </label>`).join("");
}

function readPolicyForm(root) {
  const picked = (name) => [...root.querySelectorAll(`input[name="${name}"]:checked`)]
    .map((i) => i.value);
  return {
    categories: picked("categories"),
    release_kinds: picked("release_kinds"),
    notice_min_severity: root.querySelector("#notice-severity").value,
    notice_mode: (root.querySelector('input[name="notice_mode"]:checked') || {}).value,
    notice_categories: picked("notice_categories"),
    notice_always: picked("notice_always"),
  };
}

function policyNotes(notes) {
  if (!notes || !notes.length) return "";
  return `<div class="card" style="border-left:3px solid var(--medium)">
    <h2>Adjusted when saved</h2>
    <ul class="muted" style="font-size:13px;margin:0;padding-left:20px">
      ${notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul></div>`;
}

async function viewScreening(notes) {
  setBusy("Loading screening settings…");
  const d = await api("/v1/policy");
  const p = d.policy;
  const cat = d.catalogue;

  const eventHints = Object.fromEntries(Object.entries(cat.events).map(
    ([k, e]) => [k, e.requires_new ? "only when newly published" : "once, whenever found"]));

  view.innerHTML = `
    <div class="page-head">
      <h1>Screening</h1>
      <div class="sub">What this deployment looks for, and what it asks a reviewer
        to look at. ${d.is_default ? "Currently the defaults." : "Customised."}
        Changes take effect on the next screen.</div>
    </div>

    ${policyNotes(notes || d.notes)}

    <form id="policy-form">
    <div class="card">
      <h2>Screening options</h2>
      <p class="muted">A category switched off is dropped before anything is
      scored, so it cannot raise a finding or combine with another into one.
      For individual rules and their weights, see <a href="#/rules">Rules</a>.</p>
      <div class="checks">${checkboxes("categories", cat.categories, p.categories)}</div>

      <h3 style="margin-top:18px">Company release options</h3>
      <p class="muted">From release feeds and saved alert emails. A kind switched
      off is not read at all, so it builds no history either.</p>
      <div class="checks">${checkboxes("release_kinds", cat.release_kinds, p.release_kinds)}</div>
    </div>

    <div class="card">
      <h2>Notice options</h2>
      <p class="muted">A notice is a draft for a person to read, edit and approve
      — nothing here sends anything. <strong>Each piece of evidence notifies
      once</strong>: after that it has been said, and a rejected notice counts, so
      a reviewer's "no" is not overruled by the next screen.</p>

      <label class="field">Notify when a flag is rated at or above
        <select id="notice-severity">
          ${cat.notice_severities.map((s) =>
            `<option value="${s}" ${s === p.notice_min_severity ? "selected" : ""}>${s}</option>`).join("")}
        </select>
      </label>
      <p class="muted">At least one flag must reach it on its own. Lower-rated
      flags that add up to it rank a contractor higher on the site but do not
      raise a notice.</p>

      <h3 style="margin-top:14px">When</h3>
      <div class="checks">
        ${Object.entries(cat.notice_modes).map(([k, label]) => `
          <label class="check"><input type="radio" name="notice_mode" value="${esc(k)}"
            ${k === p.notice_mode ? "checked" : ""}>
            <span><strong>${esc(optionName(k))}</strong>
              <span class="muted"> — ${esc(label)}</span></span></label>`).join("")}
      </div>

      <h3 style="margin-top:14px">Categories that may raise a notice</h3>
      <div class="checks">${checkboxes("notice_categories",
        Object.fromEntries(Object.entries(cat.categories).filter(([k]) => k !== "DISCLOSURE")),
        p.notice_categories)}</div>

      <h3 style="margin-top:14px">Always notify me when...</h3>
      <p class="muted">Regardless of the threshold above — still once each.</p>
      <div class="checks">${checkboxes("notice_always", cat.events, p.notice_always, eventHints)}</div>
    </div>

    <div class="card">
      <h2>Try it first</h2>
      <p class="muted">Runs these settings over each contractor's latest finding,
      remembering what has already been notified. Nothing is saved or queued.</p>
      <div class="actions"><button type="button" id="policy-preview">Preview</button></div>
      <div id="policy-preview-out" style="margin-top:10px"></div>
    </div>

    <div class="actions">
      <button type="submit" class="primary">Save</button>
      <button type="button" class="ghost" id="policy-reset">Reset to defaults</button>
    </div>
    </form>`;

  const form = document.getElementById("policy-form");

  document.getElementById("policy-preview").onclick = async () => {
    const out = document.getElementById("policy-preview-out");
    out.textContent = "Running…";
    try {
      const r = await apiPost("/v1/policy/preview", readPolicyForm(form));
      out.innerHTML = `
        <p><strong>${num(r.would_raise)}</strong> of ${num(r.contractors)} contractor(s)
        would get a new notice.</p>
        ${r.examples.length ? `<table><thead><tr><th>Contractor</th><th>Severity</th>
          <th>Why</th></tr></thead><tbody>${r.examples.map((e) => `
          <tr><td>${linkEntity(e.entity_key, e.entity_name)}</td><td>${sevTag(e.severity)}</td>
          <td class="muted" style="font-size:12.5px">${esc(e.reason)}</td></tr>`).join("")}
          </tbody></table>` : ""}
        ${r.held.length ? `<p class="muted" style="margin-top:10px">Held back:</p>
          <ul class="muted" style="font-size:12.5px;padding-left:20px">
          ${r.held.map((h) => `<li>${num(h.count)} — ${esc(h.reason)}</li>`).join("")}</ul>` : ""}
        ${(r.notes || []).length ? `<p class="muted" style="font-size:12.5px">
          ${r.notes.map(esc).join(" ")}</p>` : ""}`;
    } catch (e) {
      out.textContent = e.message || String(e);
    }
  };

  form.onsubmit = async (e) => {
    e.preventDefault();
    try {
      const r = await apiSend("PUT", "/v1/policy", readPolicyForm(form));
      viewScreening(r.notes);
    } catch (err) {
      showError(err);
    }
  };

  document.getElementById("policy-reset").onclick = async () => {
    await apiSend("DELETE", "/v1/policy");
    viewScreening([]);
  };
}

/* ------------------------------------------------------------ system check */

/* Whether this site can do its job, and what it holds. Made for moving between
 * hosts: a new site that draws its pages can still be unable to write to its
 * database, reach the SEC, or reach itself — and the row counts, read on the
 * old site and the new, are how to tell that everything was copied. */
async function viewSystem() {
  setBusy("Trying each thing this site depends on — a few seconds…");
  const d = await api("/v1/system/check");
  const mark = (ok) => ok === true ? '<span class="pill">✓ working</span>'
    : ok === false ? '<span class="pill warn">✗ not working</span>'
      : '<span class="muted">note</span>';
  const failing = d.checks.filter((c) => c.ok === false).length;
  const tables = Object.entries(d.tables);
  // One line that can be pasted next to the other site's, to compare by eye
  // or in a text editor.
  const fingerprint = tables.map(([t, n]) => `${t}=${n}`).join(" ");

  view.innerHTML = `
    <div class="page-head">
      <h1>System check</h1>
      <div class="sub">${esc(d.host)}${d.revision ? " · " + esc(d.revision) : ""}
        · version ${esc(d.version)} · ${esc(d.database)} · checked ${esc(day(d.checked_at))}</div>
    </div>

    <div class="card">
      <h2>${failing ? `${num(failing)} thing${failing === 1 ? "" : "s"} not working`
        : "Everything this site depends on is working"}</h2>
      <p class="muted">Each line was tried just now, for real: a row written to the database
      and read back, a request sent to each source. A “note” is worth knowing and is not a
      fault.</p>
      <table>
        <tbody>${d.checks.map((c) => `<tr>
          <td style="white-space:nowrap"><strong>${esc(c.name)}</strong></td>
          <td style="white-space:nowrap">${mark(c.ok)}</td>
          <td>${esc(c.detail)}${c.fix ? `<div style="margin-top:4px"><strong>To fix:</strong>
            ${esc(c.fix)}</div>` : ""}</td></tr>`).join("")}</tbody>
      </table>
      <div class="actions"><button id="sys-again">Check again</button></div>
    </div>

    <div class="card">
      <h2>What is stored here</h2>
      <p class="muted"><strong>${num(d.rows)}</strong> rows in ${num(tables.length)} tables.
      When moving the site, open this page on the old site and on the new one: the same
      numbers on both mean everything was copied, and a different number names the table
      to look at.</p>
      <table>
        <thead><tr><th>Table</th><th class="num">Rows</th></tr></thead>
        <tbody>${tables.map(([t, n]) => `<tr><td class="mono">${esc(t)}</td>
          <td class="num">${n < 0 ? '<span class="pill warn">could not be counted</span>'
            : num(n)}</td></tr>`).join("")}</tbody>
      </table>
      <p class="muted" style="font-size:12.5px;margin-top:10px">The same, as one line to
      paste beside the other site's:</p>
      <textarea id="sys-fingerprint" readonly rows="3"
        style="width:100%;font-size:12px">${esc(fingerprint)}</textarea>
    </div>

    <div class="card">
      <h2>Settings in use</h2>
      <p class="muted">By name only; values are never shown. A new site needs each of the
      first group set to the same value as the old one.</p>
      <p><strong>To carry to a new site:</strong>
        ${d.settings.carry.length ? d.settings.carry.map((s) =>
          `<span class="mono">${esc(s)}</span>`).join(", ") : "none"}</p>
      <p class="muted"><strong>About this host only</strong> (expected to differ):
        ${d.settings.this_host.length ? d.settings.this_host.map((s) =>
          `<span class="mono">${esc(s)}</span>`).join(", ") : "none"}</p>
    </div>`;
  document.getElementById("sys-again").onclick = () => viewSystem();
  // Wired here, not as an onclick attribute: the site's Content-Security-Policy
  // runs no script written into the page.
  document.getElementById("sys-fingerprint").onclick = (ev) => ev.target.select();
}

/* -------------------------------------------------------------- watchlists
 *
 * Screens that re-run on the nightly sweep. Each can carry its own policy —
 * only the settings it changes from the Screening page — so a short list of
 * high-priority primes can raise notices at "low" while an agency sweep stays
 * quiet. "Follow Screening settings" means not overriding that setting at
 * all, so a later change on the Screening page reaches this watchlist too. */

function watchlistSubject(p) {
  const what = p.recipient ? `Contractor ${p.recipient}`
    : [p.agency, p.sub_agency].filter(Boolean).join(" › ") || "—";
  const scope = `${num(p.months_back ?? 12)} months · up to ${num(p.max_entities ?? 5)}` +
    ` contractor(s)` +
    (p.max_subaward_entities ? ` + ${num(p.max_subaward_entities)} subcontractor(s)` : "");
  return `${esc(what)}<div class="muted" style="font-size:12px">${esc(scope)}</div>`;
}

function watchlistPolicySummary(override) {
  const o = override || {};
  const parts = [];
  if (o.notice_min_severity) parts.push(`notices at ${o.notice_min_severity}`);
  if (o.notice_mode) parts.push(o.notice_mode.replace(/_/g, " "));
  if (o.categories) parts.push(`screens ${o.categories.length ? o.categories.join(", ") : "nothing"}`);
  const other = Object.keys(o).filter(
    (k) => !["notice_min_severity", "notice_mode", "categories"].includes(k));
  if (other.length) parts.push(`${other.length} other setting(s)`);
  return parts.length ? esc(parts.join(" · "))
    : '<span class="muted">Follows Screening settings</span>';
}

function watchlistPolicyForm(w, cat) {
  const o = w.policy_override || {};
  const sev = ["", ...cat.notice_severities].map((s) =>
    `<option value="${s}" ${s === (o.notice_min_severity || "") ? "selected" : ""}>${
      s || "Follow Screening settings"}</option>`).join("");
  const mode = ["", ...Object.keys(cat.notice_modes)].map((m) =>
    `<option value="${m}" ${m === (o.notice_mode || "") ? "selected" : ""}>${
      m ? optionName(m) : "Follow Screening settings"}</option>`).join("");
  const ownCats = Array.isArray(o.categories);
  return `
    <form class="wl-policy" data-id="${esc(w.watchlist_id)}" hidden>
      <label class="field">Notify for findings at or above
        <select name="notice_min_severity">${sev}</select></label>
      <label class="field" style="margin-top:8px">When
        <select name="notice_mode">${mode}</select></label>
      <label class="check" style="margin-top:8px">
        <input type="checkbox" name="own_categories" ${ownCats ? "checked" : ""}>
        <span>Screen a different set of categories from the Screening page</span></label>
      <div class="checks wl-cats" ${ownCats ? "" : "hidden"}>
        ${checkboxes("categories", cat.categories,
                     ownCats ? o.categories : w.policy.categories)}</div>
      <div class="actions">
        <button type="submit" class="primary">Save</button>
        <button type="button" class="ghost wl-cancel">Cancel</button>
      </div>
    </form>`;
}

function readWatchlistPolicy(form) {
  const override = {};
  const sev = form.querySelector('[name="notice_min_severity"]').value;
  const mode = form.querySelector('[name="notice_mode"]').value;
  if (sev) override.notice_min_severity = sev;
  if (mode) override.notice_mode = mode;
  if (form.querySelector('[name="own_categories"]').checked) {
    override.categories = [...form.querySelectorAll('input[name="categories"]:checked')]
      .map((i) => i.value);
  }
  return override;
}

/* The watchlists this browser made, for a visitor with no account: the site
 * shows a visitor only the ones whose ids they hold, so someone who has never
 * been here finds the page empty rather than listing the site owner's. An
 * account or the admin key is shown its workspace's whatever is kept here. */
const WATCHLISTS_STORAGE = "foci.watchlists";

function myWatchlistIds() {
  try {
    const kept = JSON.parse(localStorage.getItem(WATCHLISTS_STORAGE) || "[]");
    return Array.isArray(kept) ? kept.filter((i) => /^[0-9a-f]{6,32}$/.test(i)) : [];
  } catch { return []; }
}

function rememberWatchlist(id) {
  if (!id) return;
  try {
    const kept = [...new Set([id, ...myWatchlistIds()])].slice(0, 50);
    localStorage.setItem(WATCHLISTS_STORAGE, JSON.stringify(kept));
  } catch { /* it still exists on the site; an account keeps it in view */ }
}

/* "Sign in or make an account" inside a page's text: opens the account dialog. */
function wireOpenAccount() {
  view.querySelectorAll("a.open-account").forEach((a) => {
    a.onclick = (e) => { e.preventDefault(); openAccountDialog(); };
  });
}

async function viewWatchlists(notes) {
  setBusy("Loading watchlists…");
  const mine = myWatchlistIds();
  const [d, pol] = await Promise.all([
    api(`/v1/watchlists${mine.length ? `?mine=${mine.join(",")}` : ""}`), api("/v1/policy")]);
  const cat = pol.catalogue;
  const lists = d.watchlists || [];

  const rows = lists.map((w) => `
    <tr class="${w.active ? "" : "rule-off"}">
      <td><strong>${esc(w.name)}</strong>
        ${w.active ? "" : '<div class="muted" style="font-size:12px">paused</div>'}</td>
      <td>${watchlistSubject(w.params || {})}</td>
      <td>${w.last_run_id
        ? `<a href="#/screens/${encodeURIComponent(w.last_run_id)}">${day(w.last_run_at)}</a>`
        : '<span class="muted">never</span>'}</td>
      <td>${watchlistPolicySummary(w.policy_override)}
        ${watchlistPolicyForm(w, cat)}</td>
      <td class="wl-actions">
        <button type="button" class="linkish" data-act="run" data-id="${esc(w.watchlist_id)}">Run now</button>
        <button type="button" class="linkish" data-act="policy" data-id="${esc(w.watchlist_id)}">Policy</button>
        <button type="button" class="linkish" data-act="${w.active ? "pause" : "resume"}"
          data-id="${esc(w.watchlist_id)}">${w.active ? "Pause" : "Resume"}</button>
      </td>
    </tr>`).join("");

  view.innerHTML = `
    <div class="page-head">
      <h1>Watchlists</h1>
      <div class="sub">Screens that re-run at the day's screening times: an agency's
        largest awards, one contractor, or every contractor at an office or agency (set up
        from that office's or agency's page). Each can raise notices on its own terms;
        anything it does not set follows the <a href="#/screening">Screening</a> page.</div>
    </div>
    ${rerunNote()}

    ${policyNotes(notes)}

    <div class="card">
      ${lists.length ? `<table>
        <thead><tr><th>Name</th><th>Screens</th><th>Last run</th><th>Policy</th><th></th></tr></thead>
        <tbody>${rows}</tbody></table>`
        : `<div class="empty">No watchlists yet. Add one below and it joins the
           nightly sweep.${d.visitor ? ` Without an account, the ones you add are
           kept in view by this browser; <a href="#" class="open-account">sign in or
           make an account</a> to keep them anywhere.` : ""}</div>`}
    </div>

    <form id="wl-new" class="card">
      <h2>New watchlist</h2>
      <div class="form-grid">
        <label>Name <input name="name" required maxlength="120"
          placeholder="Navy primes"></label>
        <label>Agency <input name="agency" placeholder="Department of Defense"></label>
        <label>Sub-agency <input name="sub_agency" placeholder="Department of the Navy (optional)"></label>
        <label>Or one contractor <input name="recipient"
          placeholder="Name or UEI — instead of an agency"></label>
        <label>Months to look back <input name="months_back" type="number" min="1" max="60" value="12"></label>
        <label>Awards to read <input name="max_awards" type="number" min="1" max="500" value="25"></label>
        <label>Contractors to screen <input name="max_entities" type="number" min="1" max="100" value="5"></label>
        <label>Screen subcontractors
          <select name="screen_subcontractors">
            <option value="no" selected>No</option>
            <option value="yes">Yes</option>
          </select></label>
        <label>Notify at or above
          <select name="notice_min_severity">
            <option value="">Follow Screening settings</option>
            ${cat.notice_severities.map((s) => `<option value="${s}">${s}</option>`).join("")}
          </select></label>
      </div>
      <div class="actions"><button type="submit" class="primary">Add watchlist</button></div>
    </form>`;

  wireOpenAccount();
  view.querySelectorAll(".wl-actions button").forEach((b) => {
    b.onclick = async () => {
      const id = b.dataset.id;
      try {
        if (b.dataset.act === "run") {
          const r = await apiPost(`/v1/watchlists/${encodeURIComponent(id)}/run`, {});
          runScreenInRequest(r);
          location.hash = `#/screens/${encodeURIComponent(r.run_id)}`;
        } else if (b.dataset.act === "pause") {
          await apiSend("DELETE", `/v1/watchlists/${encodeURIComponent(id)}`);
          viewWatchlists();
        } else if (b.dataset.act === "resume") {
          await apiPost(`/v1/watchlists/${encodeURIComponent(id)}/resume`, {});
          viewWatchlists();
        } else {
          const form = view.querySelector(`form.wl-policy[data-id="${CSS.escape(id)}"]`);
          form.hidden = !form.hidden;
        }
      } catch (err) {
        showError(err);
      }
    };
  });

  view.querySelectorAll("form.wl-policy").forEach((form) => {
    const own = form.querySelector('[name="own_categories"]');
    own.onchange = () => { form.querySelector(".wl-cats").hidden = !own.checked; };
    form.querySelector(".wl-cancel").onclick = () => { form.hidden = true; };
    form.onsubmit = async (e) => {
      e.preventDefault();
      const id = encodeURIComponent(form.dataset.id);
      const override = readWatchlistPolicy(form);
      try {
        const r = Object.keys(override).length
          ? await apiSend("PUT", `/v1/watchlists/${id}/policy`, override)
          : await apiSend("DELETE", `/v1/watchlists/${id}/policy`);
        viewWatchlists(r.notes);
      } catch (err) {
        showError(err);
      }
    };
  });

  document.getElementById("wl-new").onsubmit = async (e) => {
    e.preventDefault();
    const f = new FormData(e.target);
    const text = (k) => String(f.get(k) || "").trim();
    const int = (k) => parseInt(f.get(k), 10);
    if (!text("agency") && !text("recipient")) {
      showError({ title: "Nothing to screen", message: "Give an agency or a contractor." });
      return;
    }
    // Yes screens as many subcontractors as contractors (the screen takes at
    // most 50); No, none.
    const subcontractors = text("screen_subcontractors") === "yes"
      ? Math.min(50, int("max_entities") || 0) : 0;
    const body = {
      name: text("name"),
      screen: {
        agency: text("agency"), sub_agency: text("sub_agency"), recipient: text("recipient"),
        months_back: int("months_back"), max_awards: int("max_awards"),
        max_entities: int("max_entities"), max_subaward_entities: subcontractors,
      },
    };
    if (text("notice_min_severity")) {
      body.policy = { notice_min_severity: text("notice_min_severity") };
    }
    try {
      const r = await apiPost("/v1/watchlists", body);
      rememberWatchlist(r.watchlist_id);
      viewWatchlists(r.notes);
    } catch (err) {
      showError(err);
    }
  };
}

/* ------------------------------------------------------------------ router */

const ROUTES = [
  [/^\/?$/, () => viewOverview()],
  [/^\/reset\/([\w-]+)$/, (t) => viewResetPassword(t)],
  [/^\/join\/([\w-]+)$/, (t) => viewJoin(t)],
  [/^\/organisation$/, () => viewOrganisation()],
  [/^\/search\/([^/]*)(?:\/([^/]*))?(?:\/(\d+))?$/,
   (q, k, off) => viewSearch(decodeURIComponent(q), k, off)],
  [/^\/entity\/(.+)$/, (k, params) => viewEntity(decodeURIComponent(k), params)],
  [/^\/officer\/(.+)$/, (e, params) => viewOfficer(decodeURIComponent(e), params)],
  [/^\/agency\/(.+)$/, (n, params) => viewAgency(decodeURIComponent(n), params)],
  [/^\/contract\/(.+)$/, (c) => viewContract(decodeURIComponent(c))],
  [/^\/diff\/([^/]+)\/([^/]+)(?:\/([^/]+))?$/,
   (s, k, from, params) => viewDiff(decodeURIComponent(s), decodeURIComponent(k),
                                    from ? decodeURIComponent(from) : "",
                                    (params && params.get("entity")) || "")],
  [/^\/notices$/, () => viewNotices()],
  [/^\/rules$/, () => viewRules()],
  [/^\/portfolio$/, (params) => viewPortfolio(params)],
  [/^\/scope\/(.+)$/, (s) => viewScope(decodeURIComponent(s))],
  [/^\/screening$/, () => viewScreening()],
  [/^\/watchlists$/, () => viewWatchlists()],
  [/^\/portfolio\/open\/(.+)$/, (k) => viewOpenPortfolio(decodeURIComponent(k))],
  [/^\/adviser\/(\d+)$/, (crd) => viewAdviser(crd)],
  [/^\/screens\/(.+)$/, (id) => viewScreen(decodeURIComponent(id))],
  [/^\/system$/, () => viewSystem()],
];

async function route() {
  // The screen view polls itself. Left running, it would redraw its own page
  // over whatever the reader navigated to.
  if (screenPollTimer) {
    clearTimeout(screenPollTimer);
    screenPollTimer = null;
  }
  routeSeq += 1;          // answers still on their way for the last page are dropped
  const raw = location.hash.replace(/^#/, "") || "/";
  // Split the query off before matching: otherwise `?entity=…` lands inside
  // the last path segment and every key gains a suffix.
  const [path, queryString] = raw.split("?");
  const params = new URLSearchParams(queryString || "");

  for (const [re, handler] of ROUTES) {
    const m = path.match(re);
    if (m) {
      try {
        await handler(...m.slice(1), params);
      } catch (e) {
        if (e && e.navigatedAway) return;      // the next page is being drawn
        showError(e);
        if (e && e.signIn) openAccountDialog();
      }
      refreshBadge();
      return;
    }
  }
  showError({ title: "Not found", message: `No view for ${path}` });
}

/* Configuration that loses data is silent by design: the service answers, the
 * dashboard renders, and nothing on it says the disk is about to be discarded.
 * /health needs no key, so this shows even while the API is closed. */
/* Whether this deployment can keep what it is given. Read by the empty state:
 * "nothing has been screened" and "what was screened has been thrown away"
 * look identical from here, and only one of them is the reader's fault. */
let storageIsEphemeral = false;

/* On a site open to anyone, nobody needs a key to use it; the key the
 * button asks for is the one for the few actions kept for whoever looks
 * after the site. */
function showPublicKeyLabels() {
  publicSite = true;
  labelKeyButton();
  document.getElementById("key-title").textContent = "Admin key";
  document.getElementById("key-explain").textContent =
    "Nobody needs a key to use this site. The admin key is only for deleting a "
    + "screen or an alert list, changing the screening rules, and "
    + "approving or rejecting a notice. It is kept in this browser's local storage; "
    + "treat it like a password, and leave it off a shared computer.";
}

async function refreshHealth() {
  const banner = document.getElementById("config-banner");
  if (!banner) return;
  let health;
  try {
    const res = await fetch("/health");
    if (!res.ok) return;
    health = await res.json();
  } catch {
    return;   // unreachable server; the view's own error already says so
  }
  storageIsEphemeral = health.ephemeral_storage === true;
  if (health.public) showPublicKeyLabels();
  const warnings = health.warnings || [];
  if (!warnings.length) {
    banner.hidden = true;
    banner.innerHTML = "";
    return;
  }
  banner.innerHTML = `<strong>Check this deployment's configuration</strong>
    <ul>${warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>`;
  banner.hidden = false;
}

async function refreshBadge() {
  const badge = document.getElementById("notice-badge");
  try {
    const d = await api("/v1/notices?status=pending&limit=200", { background: true });
    const n = d.notices.length;
    badge.textContent = n;
    badge.hidden = n === 0;
  } catch {
    badge.hidden = true;
  }
}

/* ------------------------------------------------------------------- wiring */

/* ------------------------------------------------------------- type-ahead */

/* Suggestions while typing, from two places that mean different things: what
 * this database has screened, and contractors that exist in federal
 * contracting but have never been screened here.
 *
 * Nothing here screens anything. A screen takes minutes and walks half a dozen
 * government APIs; firing one per keystroke would be absurd and rude. Picking
 * an unscreened name offers a screen — it does not start one.
 *
 * The remote half is best effort by necessity. USAspending's autocomplete is
 * fast on a long prefix and times out on a short one, which is the opposite of
 * what a type-ahead wants, so it is debounced, capped, cached per prefix on
 * the server, and allowed to come back empty. The box never waits on it. */
const SUGGEST_DEBOUNCE_MS = 220;
const RECENT_MAX_AGE_MS = 30000;

let suggestTimer = null;
let blurTimer = null;
let suggestSeq = 0;
let suggestItems = [];
let suggestActive = -1;
let recentCache = null;          // { at, items } — this account's recent searches
let recentAt = 0;

const searchInput = document.getElementById("search-input");
const suggestBox = document.getElementById("suggest-box");
const suggestStatus = document.getElementById("suggest-status");

/* Said aloud by a screen reader, without moving focus: how many suggestions
 * there are, or that there are none. */
function announce(text) {
  if (!suggestStatus) return;
  suggestStatus.textContent = "";
  // A change after a tick, so the same message twice is still read.
  setTimeout(() => { suggestStatus.textContent = text; }, 30);
}

function hideSuggestions() {
  suggestItems = [];
  suggestActive = -1;
  if (suggestBox) {
    suggestBox.hidden = true;
    suggestBox.innerHTML = "";
  }
  if (searchInput) {
    searchInput.setAttribute("aria-expanded", "false");
    searchInput.removeAttribute("aria-activedescendant");
  }
}

/* The typed words marked in a suggestion, so the eye finds why it matched. */
function markMatches(label, query) {
  const text = label || "";
  const lower = text.toLowerCase();
  const ranges = [];
  for (const word of (query || "").toLowerCase().split(/[\s,;]+/).filter((w) => w.length > 1)) {
    let at = lower.indexOf(word);
    while (at >= 0) {
      ranges.push([at, at + word.length]);
      at = lower.indexOf(word, at + word.length);
    }
  }
  if (!ranges.length) return esc(text);
  ranges.sort((a, b) => a[0] - b[0]);
  const merged = [ranges[0]];
  for (const r of ranges.slice(1)) {
    const last = merged[merged.length - 1];
    if (r[0] <= last[1]) last[1] = Math.max(last[1], r[1]);
    else merged.push(r);
  }
  let out = "";
  let pos = 0;
  for (const [a, b] of merged) {
    out += esc(text.slice(pos, a)) + `<mark>${esc(text.slice(a, b))}</mark>`;
    pos = b;
  }
  return out + esc(text.slice(pos));
}

const SUGGEST_KIND = { entity: "contractor", officer: "contracting officer", agency: "agency",
                       unscreened: "not screened yet", recent: "recent search",
                       scope: "whole office" };
const SUGGEST_GROUPS = [
  ["recent", "You searched for and opened lately"],
  ["scope", "Every contractor at an office"],
  ["local", "Screened here"],
  ["remote", "Not screened here yet — choose one to screen it"],
];

/* `groups` maps a group name above to its items. The list is an ARIA listbox
 * the search box points at: arrow keys move through it while focus stays in
 * the box, and the highlighted option is the box's active descendant, so a
 * screen reader reads each one as it is reached. */
function renderSuggestions(groups, query) {
  const items = [];
  let html = "";
  for (const [name, title] of SUGGEST_GROUPS) {
    const list = groups[name] || [];
    if (!list.length) continue;
    html += `<div role="group" aria-labelledby="suggest-h-${name}">
      <div class="suggest-group" id="suggest-h-${name}" role="presentation">${esc(title)}</div>`;
    for (const item of list) {
      const i = items.length;
      items.push(item);
      const kind = SUGGEST_KIND[item.kind] || item.kind;
      const spoken = [item.label, kind, item.detail].filter(Boolean).join(", ");
      html += `<div class="suggest-row" id="suggest-opt-${i}" role="option"
          aria-selected="false" data-i="${i}" aria-label="${esc(spoken)}">
        <span class="suggest-label">${item.kind === "recent" ? esc(item.label)
          : markMatches(item.label, query)}</span>
        <span class="suggest-kind">${esc(kind)}</span>
        ${item.detail ? `<span class="suggest-detail">${esc(item.detail)}</span>` : ""}
      </div>`;
    }
    html += "</div>";
  }
  suggestItems = items;
  suggestActive = -1;
  if (!items.length) {
    hideSuggestions();
    if (query) announce("No suggestions. Press Enter to search.");
    return;
  }
  suggestBox.innerHTML = html + (query
    ? `<div class="suggest-foot muted" aria-hidden="true">Enter searches for “${esc(query)}”</div>`
    : "");
  suggestBox.hidden = false;
  searchInput.setAttribute("aria-expanded", "true");
  searchInput.removeAttribute("aria-activedescendant");
  announce(`${items.length} suggestion${items.length === 1 ? "" : "s"}. `
           + "Use the up and down arrows to choose.");

  suggestBox.querySelectorAll(".suggest-row").forEach((row) => {
    const i = Number(row.dataset.i);
    // Mousedown would take focus from the box and close the list first.
    row.onmousedown = (e) => e.preventDefault();
    row.onclick = () => chooseSuggestion(i);
    row.onmousemove = () => { if (suggestActive !== i) highlightSuggestion(i); };
  });
}

function highlightSuggestion(next) {
  const rows = suggestBox.querySelectorAll(".suggest-row");
  if (!rows.length) return;
  suggestActive = (next + rows.length) % rows.length;
  rows.forEach((r, i) => {
    const on = i === suggestActive;
    r.classList.toggle("active", on);
    r.setAttribute("aria-selected", on ? "true" : "false");
    if (on) r.scrollIntoView({ block: "nearest" });
  });
  searchInput.setAttribute("aria-activedescendant", `suggest-opt-${suggestActive}`);
}

function chooseSuggestion(index) {
  const item = suggestItems[index];
  if (!item) return;
  hideSuggestions();
  searchInput.value = item.label;
  if (item.kind === "entity") location.hash = `#/entity/${encodeURIComponent(item.key)}`;
  else if (item.kind === "officer") location.hash = `#/officer/${encodeURIComponent(item.key)}`;
  else if (item.kind === "agency") location.hash = `#/agency/${encodeURIComponent(item.key)}`;
  else if (item.kind === "scope") location.hash = `#/scope/${encodeURIComponent(item.key)}`;
  // A recent search runs again; an unscreened contractor goes to the search
  // page, which is where the offer to screen it lives. Still a choice, not a
  // screen.
  else location.hash = `#/search/${encodeURIComponent(item.key)}`;
}

/* Signed in, an empty box offers what this account searched for and opened
 * lately: most searches are a return to something. */
async function showRecent() {
  if (!account) return;
  const seq = ++suggestSeq;
  if (!recentCache || Date.now() - recentAt > RECENT_MAX_AGE_MS) {
    try {
      const d = await api("/v1/me/activity", { background: true });
      recentCache = [
        ...d.searches.slice(0, 5).map((s) => ({ kind: "recent", label: s.query, key: s.query })),
        ...d.companies.slice(0, 3).map((c) => ({ kind: "entity", label: c.name, key: c.key,
                                                 detail: "you opened this" })),
      ];
      recentAt = Date.now();
    } catch {
      return;
    }
  }
  if (seq !== suggestSeq || searchInput.value.trim().length >= 2
      || document.activeElement !== searchInput) return;
  renderSuggestions({ recent: recentCache }, "");
}

async function fetchSuggestions(q) {
  const seq = ++suggestSeq;
  try {
    const d = await api(`/v1/suggest?q=${encodeURIComponent(q)}`, { background: true });
    // A slower earlier request must not overwrite a newer answer.
    if (seq !== suggestSeq) return;
    const local = d.local || [];
    renderSuggestions({ scope: local.filter((i) => i.kind === "scope"),
                        local: local.filter((i) => i.kind !== "scope"),
                        remote: d.remote || [] }, q);
  } catch {
    if (seq === suggestSeq) hideSuggestions();
  }
}

if (searchInput && suggestBox) {
  searchInput.setAttribute("autocomplete", "off");
  searchInput.oninput = () => {
    const q = searchInput.value.trim();
    if (suggestTimer) clearTimeout(suggestTimer);
    if (q.length < 2) {
      hideSuggestions();
      if (!q) showRecent();
      return;
    }
    suggestTimer = setTimeout(() => fetchSuggestions(q), SUGGEST_DEBOUNCE_MS);
  };
  searchInput.onfocus = () => {
    clearTimeout(blurTimer);        // back before the list closed: keep it
    if (searchInput.value.trim().length < 2) showRecent();
  };

  searchInput.onkeydown = (e) => {
    if (suggestBox.hidden) {
      if (e.key === "ArrowDown") {
        const q = searchInput.value.trim();
        e.preventDefault();
        if (q.length >= 2) fetchSuggestions(q);
        else showRecent();
      } else if (e.key === "Escape" && searchInput.value) {
        searchInput.value = "";
      }
      return;
    }
    if (e.key === "ArrowDown") { e.preventDefault(); highlightSuggestion(suggestActive + 1); }
    else if (e.key === "ArrowUp") { e.preventDefault(); highlightSuggestion(suggestActive - 1); }
    else if (e.key === "Escape") { e.preventDefault(); hideSuggestions(); }
    else if (e.key === "Enter" && suggestActive >= 0) {
      e.preventDefault();
      chooseSuggestion(suggestActive);
    }
  };

  searchInput.onblur = () => { blurTimer = setTimeout(hideSuggestions, 120); };
}

document.getElementById("search-form").onsubmit = (e) => {
  e.preventDefault();
  if (suggestActive >= 0 && !suggestBox.hidden) {
    chooseSuggestion(suggestActive);
    return;
  }
  hideSuggestions();
  recentCache = null;              // this search is now the most recent
  const q = document.getElementById("search-input").value.trim();
  location.hash = `#/search/${encodeURIComponent(q)}`;
};

/* The frozen header's height, as --header-h, for what has to fit beneath it
 * (the dashboard's globe column). It changes when the links wrap. */
(() => {
  const topbar = document.querySelector(".topbar");
  if (!topbar) return;
  const note = () => document.documentElement.style.setProperty(
    "--header-h", `${topbar.offsetHeight}px`);
  note();
  if (window.ResizeObserver) new ResizeObserver(note).observe(topbar);
  else window.addEventListener("resize", note);
})();

/* -------------------------------------------------------------- the theme */

/* Light, dark, or whatever the device is set to, remembered in this browser.
 * The page head applies a saved choice before anything is drawn; this keeps the
 * button's label in step and changes it. */
const THEME_STORAGE = "foci.theme";
const THEMES = ["", "light", "dark"];
const THEME_NAME = { "": "Auto", light: "Light", dark: "Dark" };
const THEME_MARK = { "": "◐", light: "☀", dark: "☾" };
let colourTheme = (() => {
  try {
    const t = localStorage.getItem(THEME_STORAGE) || "";
    return THEMES.includes(t) ? t : "";
  } catch {
    return "";
  }
})();

function applyTheme() {
  if (colourTheme) document.documentElement.dataset.theme = colourTheme;
  else delete document.documentElement.dataset.theme;
  const button = document.getElementById("theme-button");
  if (button) {
    button.innerHTML = `<span aria-hidden="true">${THEME_MARK[colourTheme]}</span>
      <span class="sr-only">Colour theme: </span>${THEME_NAME[colourTheme]}`;
  }
}

document.getElementById("theme-button").onclick = () => {
  colourTheme = THEMES[(THEMES.indexOf(colourTheme) + 1) % THEMES.length];
  try {
    if (colourTheme) localStorage.setItem(THEME_STORAGE, colourTheme);
    else localStorage.removeItem(THEME_STORAGE);
  } catch { /* not remembered; this page still changes */ }
  applyTheme();
};
applyTheme();

function openKeyDialog(note = "") {
  document.getElementById("key-input").value = apiKey;
  const status = document.getElementById("key-status");
  status.textContent = note;
  status.hidden = !note;
  // Escape keeps the last returnValue; without this it would save again.
  keyDialog.returnValue = "";
  keyDialog.showModal();
}

document.getElementById("key-button").onclick = () => openKeyDialog();

/* Save keeps the key in this browser and asks the site again with it, so the
 * page at once offers what an admin may do — or says the key is not one the
 * site knows. Saving an empty box forgets the key. */
keyDialog.addEventListener("close", async () => {
  if (keyDialog.returnValue !== "save") return;
  apiKey = document.getElementById("key-input").value.trim();
  try {
    if (apiKey) localStorage.setItem(KEY_STORAGE, apiKey);
    else localStorage.removeItem(KEY_STORAGE);
  } catch { /* storage blocked: the key lasts as long as this page */ }
  await refreshAccount();
  route();
  if (apiKey && authStatus && authStatus.key_accepted === false) {
    openKeyDialog("The site did not accept that key. Check it against the key part of "
      + "FOCI_API_KEYS in Vercel — the text after the colon.");
  }
});

window.addEventListener("hashchange", route);
wireAccountDialog();
refreshAccount().finally(() => {
  route();
  refreshHealth();
});
