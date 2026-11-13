"""How an alert email sets out what it found: one line per flag, then the
detail under it.

    [HIGH] FLAG 1: ACME LLC — Russia named beside ownership language in an SEC
     filing (SEC EDGAR, FPDS)
         What the screen found:
           • [HIGH] Russia nexus beside ownership language
             Found: "…the Company entered into a share purchase agreement with…"
             Why it counts: …
             Document: Form 8-K filed 2026-10-02 — https://www.sec.gov/…
         …

Each line says how serious it is, what was found, where, and which sources
said so. Under it: the evidence word for word, why the rule counts it, the
document to open, the contractor's awards, and what could not be checked —
so a clean source and an unread one are never confused. Severity is the
screen's own (CRITICAL to LOW); a change to a filing that the screen does not
rate is an UPDATE, marked INFO. None of it is a determination: the reader
decides, from the sources.
"""
from __future__ import annotations

import html as html_lib
import re

from ..policy import site_only

SEVERITIES = ["critical", "high", "medium", "low", "info"]
LABEL = {"critical": "CRITICAL", "high": "HIGH", "medium": "MEDIUM", "low": "LOW",
         "info": "INFO"}
COLOUR = {"critical": ("#7b1414", "#ffffff"), "high": ("#b03a2e", "#ffffff"),
          "medium": ("#c8a24a", "#1c1c1c"), "low": ("#5d6d7e", "#ffffff"),
          "info": ("#d5d8dc", "#1c1c1c")}

# A source as the reader knows it: (in a sentence, in a list of sources).
SOURCES = {
    "sec_edgar": ("an SEC filing", "SEC EDGAR"),
    "web": ("the company's website", "company website"),
    "feed": ("a company release", "company releases"),
    "email_alert": ("a saved release email", "release emails"),
    "fpds": ("the federal procurement record", "FPDS"),
    "usaspending": ("USAspending", "USAspending"),
    "usaspending/fpds": ("the award record", "USAspending, FPDS"),
    "iapd": ("the SEC's adviser register", "IAPD"),
    "ofac": ("Treasury's sanctions list", "OFAC"),
    "screening_lists": ("a U.S. screening list", "U.S. screening lists"),
    "uspto": ("USPTO assignment records", "USPTO"),
    "uspto_dataset": ("the USPTO assignment dataset", "USPTO"),
    "sam_exclusions": ("SAM.gov's exclusion list", "SAM.gov exclusions"),
    "samgov": ("the SAM.gov registration", "SAM.gov"),
    "correlation": ("", ""),
}
_SOURCE_WORD = re.compile(r"\b(?:in|on) (" + "|".join(
    re.escape(k) for k in SOURCES if k != "correlation") + r") document\b")

# What a kind of finding is, in a few words, for the flag line.
CATEGORY = {"FOCI": "foreign ownership or influence",
            "IP_COLLATERAL": "IP pledged as collateral",
            "IP_TRANSFER": "IP transfer or distress",
            "SANCTIONS": "sanctions or exclusions",
            "STRUCTURE": "corporate structure"}
# A trailing "(SAM.gov)" in a rule's title says what the source list says.
_SOURCE_NOTE = re.compile(r"\s*\((?:SAM\.gov|SEC|FPDS|USAspending|OFAC|USPTO)\)$")

INDENT = " " * 5
POINTS_SHOWN = 5


def rank(severity: str) -> int:
    return SEVERITIES.index(severity) if severity in SEVERITIES else len(SEVERITIES)


def from_importance(importance: int) -> str:
    """A rating for a filing change the screen does not score itself, from
    the order its reader gives it (see the `importance` of each change)."""
    if importance >= 6:
        return "high"
    if importance >= 4:
        return "medium"
    if importance >= 2:
        return "low"
    return "info"


def readable(title: str) -> str:
    """A rule's title, with its source's code name in words ("in sec_edgar
    document" -> "in an SEC filing")."""
    return _SOURCE_WORD.sub(lambda m: "in " + SOURCES[m.group(1)][0], title or "")


def source_label(signal: dict) -> str:
    source = signal.get("source", "")
    if source in ("screening_lists", "ofac"):
        listed = re.match(r"Name on the (.+?):", signal.get("title", ""))
        if listed:
            return listed.group(1)
    return SOURCES.get(source, ("", source))[1]


def excerpt(text: str, limit: int = 320) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[:limit].rsplit(" ", 1)[0] + "…"


# An exclusion record is a list of fields; these say what it is.
EXCLUSION_FIELDS = ("Name", "Unique Entity ID", "CAGE", "Excluding Agency",
                    "Exclusion Type", "Active Date", "Termination Date",
                    "Additional Comments")


def found_text(signal: dict, limit: int = 320) -> str:
    """The evidence to quote. A SAM.gov exclusion record is summed up by the
    fields that say who is excluded, by whom and until when — pasted whole,
    its first lines are the extract's file name and the street address."""
    evidence = signal.get("evidence", "")
    if signal.get("source") == "sam_exclusions":
        fields = dict(line.split(": ", 1) for line in evidence.splitlines()
                      if ": " in line)
        picked = [f"{k}: {fields[k].strip()}" for k in EXCLUSION_FIELDS
                  if fields.get(k, "").strip()]
        if picked:
            return excerpt("; ".join(picked), limit + 200)
    if signal.get("rule_id", "").startswith(PASSAGE_RULES):
        evidence = clipped(evidence)
    return excerpt(evidence, limit)


# Rules whose evidence is a window cut from a document's prose, so its ends
# fall mid-word. Every other rule's evidence is a record the screen wrote whole.
PASSAGE_RULES = ("IPCOL-01", "IPXFER-01", "FOCI-JURIS-", "FOCI-MENTION-")


def clipped(text: str) -> str:
    """A passage cut from a longer text, without the half-words at its ends:
    "…Agreement Exhibit E …" rather than "ercreditor Agreement Exhibit E …".

    Only for a window the rules cut (about 100 characters either side of the
    match): a shorter text is a whole sentence. Done here, when quoting, and
    not to the evidence itself, whose text is part of each signal's id."""
    flat = " ".join((text or "").split())
    if len(flat) < 150:
        return flat
    if flat[0].islower() and " " in flat:
        flat = "…" + flat.split(" ", 1)[1]
    if flat[-1].isalnum() and " " in flat:
        flat = flat.rsplit(" ", 1)[0] + "…"
    return flat


# -------------------------------------------------------------- the items

def notice_parts(notice: dict, finding: dict | None, titles: dict[str, str],
                 base_url: str, first_screen: bool = False) -> dict:
    """What a flagged contractor's item says, in the order it is read: a
    summary (how much was found and how serious, what changed, the awards),
    the action items, then the detail of each finding."""
    company = notice.get("entity_name", "")
    # Flags that stay on the site (the company's people) are in no email.
    signals = sorted([s for s in (finding or {}).get("signals") or [] if not site_only(s)],
                     key=lambda s: (rank(s.get("severity", "")), -float(s.get("score") or 0)))
    shown = [s for s in signals if s.get("severity") != "info"] or signals
    # One point per kind of evidence: the same rule finding the same thing in
    # three passages, or three filings, is one thing found in three places.
    # Grouped by what a title says before it names its document ("… found
    # in an exhibit to a Form 8-K filed …"), so the document does not split it.
    distinct: dict[tuple, list[dict]] = {}
    for s in shown:
        distinct.setdefault(kind_of(s), []).append(s)
    if distinct:
        first = next(iter(distinct))
        others = list(dict.fromkeys(
            short_label(group[0]) for key, group in distinct.items() if key != first))
        others = [o for o in others if o]
        more = len(shown) - len(distinct[first])
        flag = f"{company} — {title_of(distinct[first][0]).rstrip('.')}"
        if more:
            flag += (f", and {more} more finding{'s' if more != 1 else ''}"
                     + (f": {', '.join(others)}" if others else ""))
    else:
        flag = f"{company} was flagged"
    sources = list(dict.fromkeys(x for x in (source_label(s) for s in shown) if x))
    points = []
    for group in list(distinct.values())[:POINTS_SHOWN]:
        s = group[0]
        key = s.get("document_key", "")
        points.append({
            "severity": s.get("severity", ""),
            "title": title_of(s),
            "summary": s.get("summary", ""),
            "found": found_text(s),
            "change": next((x.get("change") for x in group if x.get("change")), ""),
            "why": excerpt(s.get("rationale", ""), 600),
            "document": titles.get(key, ""),
            "url": s.get("source_url", ""),
            "new": any(x.get("is_new") for x in group),
            "also": len(group) - 1,
        })

    summary = []
    if shown:
        tally: dict[str, int] = {}
        for s in shown:
            tally[s.get("severity", "")] = tally.get(s.get("severity", ""), 0) + 1
        summary.append(f"{len(shown)} finding{'s' if len(shown) != 1 else ''}: "
                       + ", ".join(f"{n} {sev}" for sev, n in
                                   sorted(tally.items(), key=lambda x: rank(x[0]))) + ".")
    summary.append(_what_changed(points, first_screen))
    contracts = (finding or {}).get("contracts") or []
    if contracts:
        total = sum(float(c.get("award_amount") or 0) for c in contracts)
        agencies = sorted({c.get("awarding_sub_agency") or c.get("awarding_agency") or ""
                           for c in contracts} - {""})
        summary.append(f"{len(contracts)} award{'s' if len(contracts) != 1 else ''} looked "
                       f"at, {_money(total)} in all"
                       + (f", from {', '.join(agencies[:3])}" if agencies else "") + ".")
    entity = (finding or {}).get("entity") or {}
    if entity.get("sec_note"):
        summary.append(entity["sec_note"])
    facts = []
    if entity.get("uei"):
        facts.append(f"UEI {entity['uei']}"
                     + (f"; parent {entity['parent_name']}" if entity.get("parent_name")
                        and entity.get("parent_name") != company else "") + ".")
    checks = next_steps({s.get("category", "") for s in shown},
                        {s.get("rule_id", "") for s in shown}, brief=True)
    coverage = [f"{label}: {said}" for label, said in
                ((finding or {}).get("coverage") or {}).items() if said != "checked"]
    key = notice.get("entity_key", "")
    links = [("Open the contractor in Contract Screener",
              f"{base_url.rstrip('/')}/#/entity/{key}")] if base_url and key else []
    return {"flag": flag, "sources": sources, "summary": summary, "points": points,
            "facts": facts, "checks": checks, "coverage": coverage, "links": links,
            "more": sum(len(g) for g in list(distinct.values())[POINTS_SHOWN:])}


def _what_changed(points: list[dict], first_screen: bool) -> str:
    if first_screen:
        return ("What changed: this is the first screen of this contractor, so everything "
                "below is what it found.")
    new = [p for p in points if p.get("new") or p.get("change")]
    if not new:
        return ("What changed: nothing in it is new since the last screen; it had not been "
                "raised before.")
    named = "; ".join(p["title"] for p in new[:3])
    return (f"What changed since the last screen: {named}"
            + (f"; and {len(new) - 3} more" if len(new) > 3 else "") + ".")


# The kind of finding, for the flag line's "and N more findings: …". By rule
# where the category would say more than the rule found: an 8-K reporting a
# material agreement is not "IP pledged as collateral", only a reason to look.
SHORT_LABELS = (
    ("PERSON-", "the company's people"),
    ("FIN-", "the company's finances"),
    ("EDGAR-8K", "8-K filings"),
    ("STRUCT-FOREIGN-FUNDING", "foreign funds on an award"),
    ("STRUCT-", "the award record"),
    ("CHANGE-", "changes to the award record"),
    ("EXCL-SAM", "SAM.gov exclusions"),
    ("SANCTION", "sanctions and export lists"),
    ("FOCI-MENTION", "countries named"),
    ("FOCI-IAPD", "foreign investors"),
    ("FOCI-OWN", "foreign investors"),
    ("RELEASE-", "company releases"),
    ("COMPOUND", "foreign ties with an IP encumbrance"),
)


def short_label(signal: dict) -> str:
    rule = signal.get("rule_id", "")
    for prefix, label in SHORT_LABELS:
        if rule.startswith(prefix):
            return label
    return CATEGORY.get(signal.get("category", ""), "")


def title_of(signal: dict) -> str:
    """A signal's title for a reader, without a source name the source list
    already gives ("… (SAM.gov)")."""
    return _SOURCE_NOTE.sub("", readable(signal.get("title", "")))


def kind_of(signal: dict) -> tuple:
    """What a signal found, apart from where: its rule, its country, and its
    title up to the document it names."""
    head = re.split(r" (?:in|appears in|is named in|found in) (?:an? |the )",
                    title_of(signal), maxsplit=1)[0]
    return (signal.get("rule_id", ""), signal.get("jurisdiction", ""), head)


def next_steps(cats: set[str], rules: set[str] = frozenset(),
               brief: bool = False) -> list[str]:
    """How to check findings of these categories (and rules), most direct
    first. `brief`: the first step for each kind of finding, at most three —
    what fits under a flag in an email."""
    groups: list[list[str]] = []
    if any(r.startswith("EXCL-SAM") for r in rules):
        groups.append([
            "Read the SAM.gov exclusion record to see how it applies: while it is "
            "active, FAR subpart 9.4 bars new awards to the excluded party, and contracts "
            "already in place may continue unless the agency decides otherwise."])
    if any(r.startswith("SANCTION") for r in rules) or (
            "SANCTIONS" in cats and not any(r.startswith("EXCL-SAM") for r in rules)):
        groups.append([
            "Adjudicate the sanctions name match against identifiers before taking any "
            "action; name similarity alone is not a hit."])
    if {"FOCI", "STRUCTURE"} & cats:
        groups.append([
            "Confirm the contractor's current ownership chain in SAM.gov (immediate and "
            "highest-level owner) against the entity's own disclosures.",
            "Ask the cognisant security office (DCSA) whether a FOCI mitigation "
            "instrument is on file and whether it covers the transaction identified "
            "above.",
            "Verify whether a change-of-ownership notification under 32 CFR Part 117 "
            "(NISPOM) was submitted."])
    if {"IP_COLLATERAL", "IP_TRANSFER"} & cats:
        groups.append([
            "Confirm that Government data and software rights asserted under the award "
            "survive any security interest, and that any assertion list on file remains "
            "accurate.",
            "Search USPTO assignment records for recorded security interests against "
            "patents used in performance (https://assignment.uspto.gov/patent/index.html)."])
    closing = ("If a novation, change of name, or change of control has occurred, "
               "confirm FAR Subpart 42.12 documentation is complete.")
    if brief:
        return [g[0] for g in groups][:3] or [closing]
    return [step for g in groups for step in g] + [closing]


def _money(value: float) -> str:
    if value >= 1_000_000_000:
        return f"${value / 1_000_000_000:.1f}B"
    if value >= 1_000_000:
        return f"${value / 1_000_000:.1f}M"
    return f"${value:,.0f}"


# ---------------------------------------------------------------- the email

def heading(item: dict, number: int) -> str:
    severity = item.get("severity", "info")
    what = "UPDATE" if severity == "info" else "FLAG"
    sources = item.get("sources") or []
    return (f"[{LABEL.get(severity, severity.upper())}] {what} {number}: {item['flag']}"
            + (f" ({', '.join(sources)})" if sources else ""))


def _wrap(text: str, indent: str, hang: str = "") -> list[str]:
    """One line, indented. Not wrapped by hand: a mail program wraps it to
    the reader's window, and a sentence or a link broken across lines can no
    longer be searched for or followed."""
    return [indent + " ".join((text or "").split())]


def summary_of(item: dict) -> list[str]:
    """The Summary section: what a flagged contractor's item sums up, or a
    filing change's own detail."""
    lines = list(item.get("summary") or [])
    if item.get("detail"):
        lines.append(item["detail"])
    return lines


def actions_of(item: dict) -> list[str]:
    """The Action items section: what to check, or where in the filing to
    look."""
    if item.get("checks"):
        return list(item["checks"])
    return [f"Where to look: {item['where']}"] if item.get("where") else []


def detail_lines(item: dict) -> list[str]:
    """Under a flag, as plain text: Summary, Action items, then Details."""
    out: list[str] = []
    bullet, under = INDENT + "  ", INDENT + "    "
    summary, actions = summary_of(item), actions_of(item)
    if summary:
        out.append(f"{INDENT}Summary:")
        out += [line for s in summary for line in _wrap(f"• {s}", bullet)]
    if actions:
        out.append(f"{INDENT}Action items:")
        out += [line for a in actions for line in _wrap(f"• {a}", bullet)]
    out.append(f"{INDENT}Details:")
    for p in item.get("points") or []:
        label = LABEL.get(p["severity"], p["severity"].upper())
        out += _wrap(f"• [{label}] {p['title']}", bullet)
        if p.get("summary"):
            out += _wrap(p["summary"], under)
        if p.get("found"):
            out += _wrap(f'Found: "{p["found"]}"', under)
        if p.get("change"):
            out += _wrap(f"What changed: {p['change']}", under)
        if p.get("why"):
            out += _wrap(f"Why it counts: {p['why']}", under)
        if p.get("document") or p.get("url"):
            out += _wrap("Document: " + " — ".join(x for x in (p.get("document"),
                                                              p.get("url")) if x), under)
        if p.get("also"):
            out += _wrap(f"Also found in {p['also']} other passage"
                         f"{'s' if p['also'] != 1 else ''}; all are on the "
                         f"contractor's page.", under)
    if item.get("more"):
        out.append(f"{bullet}…and {item['more']} more on the contractor's page.")
    for fact in item.get("facts") or []:
        out += _wrap(fact, bullet)
    if item.get("explainer"):
        out += _wrap(f"What this is: {item['explainer']}", bullet)
    if item.get("coverage"):
        out.append(f"{bullet}Not fully checked:")
        out += [line for c in item["coverage"] for line in _wrap(f"• {c}", under)]
    for label, url in item.get("links") or []:
        out += _wrap(f"{label}: {url}", bullet)
    if out and out[-1] == f"{INDENT}Details:":
        out.pop()
    return out


def counts(items: list[dict]) -> str:
    flags = sum(1 for i in items if i.get("severity") != "info")
    updates = len(items) - flags
    parts = []
    if flags:
        parts.append(f"{flags} flag{'s' if flags != 1 else ''}")
    if updates:
        parts.append(f"{updates} update{'s' if updates != 1 else ''}")
    return " and ".join(parts)


def by_severity(items: list[dict]) -> str:
    tally = {}
    for i in items:
        if i.get("severity") != "info":
            tally[i["severity"]] = tally.get(i["severity"], 0) + 1
    return ", ".join(f"{n} {s}" for s, n in sorted(tally.items(), key=lambda x: rank(x[0])))


def worst(items: list[dict]) -> str:
    return min((i.get("severity", "info") for i in items), key=rank, default="info")


INTRO = ("Each flag is a lead to check, not a finding of wrongdoing. Under each one: a "
         "summary, the action items, then the details — what was found, word for word "
         "where there is text, what changed, why it counts, and the document to open.")

# What the ratings mean, for a reader who has not met the screen before.
RATINGS = ("Ratings: CRITICAL and HIGH — strong evidence, worth checking soon; "
           "MEDIUM — worth a look; LOW — kept on the record, usually nothing to do; "
           "INFO — a routine change, for information.")


def text_body(name: str, items: list[dict], footer: str) -> str:
    tally = by_severity(items)
    lines = [f"Contract Screener found {counts(items)} for the companies in \"{name}\""
             + (f": {tally}." if tally else "."), ""]
    # Headings stay on one line each, as a list to scan: a mail program wraps
    # them. The detail under each is wrapped, to keep its indent.
    if len(items) > 1:
        lines += [heading(item, n) for n, item in enumerate(items, 1)]
        lines.append("")
    lines += [INTRO, RATINGS, "", "—" * 24, ""]
    for n, item in enumerate(items, 1):
        lines.append(heading(item, n))
        lines += detail_lines(item)
        lines.append("")
    lines += ["—", footer]
    return "\n".join(lines)


def _pill(severity: str) -> str:
    bg, fg = COLOUR.get(severity, COLOUR["info"])
    return (f'<span style="display:inline-block;background:{bg};color:{fg};'
            f'font-size:11.5px;font-weight:bold;letter-spacing:.04em;padding:1px 7px;'
            f'border-radius:3px">{LABEL.get(severity, severity.upper())}</span>')


def _heading_html(item: dict, number: int, anchor: bool = False) -> str:
    e = html_lib.escape
    severity = item.get("severity", "info")
    what = "UPDATE" if severity == "info" else "FLAG"
    sources = item.get("sources") or []
    title = f"{what} {number}: {e(item['flag'])}"
    if anchor:
        title = f'<a href="#flag-{number}" style="color:#1c1c1c">{title}</a>'
    return (f"{_pill(severity)} <strong>{title}</strong>"
            + (f' <span style="color:#555">({e(", ".join(sources))})</span>'
               if sources else ""))


def html_body(name: str, items: list[dict], footer_html: str) -> str:
    e = html_lib.escape
    tally = by_severity(items)
    parts = ['<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;'
             'line-height:1.5;color:#1c1c1c;max-width:680px">',
             f"<p>Contract Screener found <strong>{e(counts(items))}</strong> for the "
             f"companies in <strong>{e(name)}</strong>"
             + (f": {e(tally)}." if tally else ".") + "</p>"]
    if len(items) > 1:
        parts.append('<ul style="list-style:none;padding:0;margin:0 0 14px">'
                     + "".join(f'<li style="margin:4px 0">{_heading_html(i, n, True)}</li>'
                               for n, i in enumerate(items, 1)) + "</ul>")
    parts.append(f'<p style="color:#555;font-size:13.5px">{e(INTRO)}<br>{e(RATINGS)}</p>')
    for n, item in enumerate(items, 1):
        parts.append(f'<div id="flag-{n}" style="margin:20px 0 0">'
                     f"<div>{_heading_html(item, n)}</div>"
                     '<div style="border-left:3px solid #c8a24a;margin:6px 0 0 4px;'
                     'padding:2px 0 2px 14px;font-size:14px">' + _details_html(item)
                     + "</div></div>")
    parts.append(f'<p style="color:#777;font-size:12.5px;margin-top:24px">{footer_html}'
                 "</p></div>")
    return "".join(parts)


def _section_html(title: str, body: str) -> str:
    return ('<div style="margin:8px 0 2px;font-size:12px;font-weight:bold;'
            f'letter-spacing:.05em;text-transform:uppercase;color:#555">{title}</div>'
            + body)


def _bullets_html(lines: list[str]) -> str:
    e = html_lib.escape
    return ('<ul style="margin:0 0 6px;padding-left:18px">'
            + "".join(f'<li style="margin:3px 0">{e(x)}</li>' for x in lines) + "</ul>")


def _details_html(item: dict) -> str:
    """Under a flag, as HTML: Summary, Action items, then Details."""
    e = html_lib.escape
    out = []
    summary, actions = summary_of(item), actions_of(item)
    if summary:
        out.append(_section_html("Summary", _bullets_html(summary)))
    if actions:
        out.append(_section_html("Action items", _bullets_html(actions)))
    details = []
    if item.get("points"):
        details.append('<ul style="margin:0 0 6px;padding-left:18px">')
        for p in item["points"]:
            doc = " — ".join(x for x in (e(p.get("document") or ""),
                                         (f'<a href="{e(p["url"])}">{e(p["url"])}</a>'
                                          if p.get("url") else "")) if x)
            details.append(
                '<li style="margin:6px 0">' + _pill(p["severity"]) + f" {e(p['title'])}"
                + (f'<div style="color:#1c1c1c;font-weight:bold">{e(p["summary"])}</div>'
                   if p.get("summary") else "")
                + (f'<div style="color:#333">Found: &ldquo;{e(p["found"])}&rdquo;</div>'
                   if p.get("found") else "")
                + (f'<div style="color:#333"><strong>What changed:</strong> '
                   f'{e(p["change"])}</div>' if p.get("change") else "")
                + (f'<div style="color:#555">Why it counts: {e(p["why"])}</div>'
                   if p.get("why") else "")
                + (f'<div style="font-size:13px">Document: {doc}</div>' if doc else "")
                + (f'<div style="font-size:13px;color:#555">Also found in {p["also"]} '
                   f'other passage{"s" if p["also"] != 1 else ""}; all are on the '
                   "contractor's page.</div>" if p.get("also") else "")
                + "</li>")
        details.append("</ul>")
    if item.get("more"):
        details.append(f'<div style="color:#555">…and {item["more"]} more on the '
                       "contractor's page.</div>")
    for fact in item.get("facts") or []:
        details.append(f"<div>{e(fact)}</div>")
    if item.get("explainer"):
        details.append(f'<div style="color:#555;font-size:13.5px"><em>What this is:</em> '
                       f"{e(item['explainer'])}</div>")
    if item.get("coverage"):
        details.append('<div style="margin-top:4px;font-size:13.5px"><em>Not fully '
                       'checked:</em>' + _bullets_html(item["coverage"]) + "</div>")
    links = " · ".join(f'<a href="{e(url)}">{e(label)}</a>'
                       for label, url in item.get("links") or [])
    if links:
        details.append(f'<div style="font-size:13.5px;margin-top:4px">{links}</div>')
    if details:
        out.append(_section_html("Details", "".join(details)))
    return "".join(out)
