"""Request bodies for the API.

Responses are returned as plain dicts: a Finding's payload is already a
serialised dataclass tree, and re-declaring that shape in Pydantic would create
two definitions of the same thing that drift apart.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator


class ScreenRequest(BaseModel):
    """Either an agency or a named contractor. Both is allowed and narrows.

    `agency` was required, which meant the only way into the database was to
    screen a department and take whoever turned up in it. A contractor
    somebody already had in mind could not be reached at all.
    """
    agency: str = Field("", examples=["Department of Defense"])
    recipient: str = Field("", max_length=200,
                           examples=["LOCKHEED MARTIN CORPORATION"])
    sub_agency: str = ""
    months_back: int = Field(12, ge=1, le=60)
    max_awards: int = Field(25, ge=1, le=500)
    max_entities: int = Field(5, ge=1, le=100)
    keyword: str = ""
    include_idv: bool = False
    # Subcontractors to screen as well, newest subaward first. Subaward values
    # are self-reported by the prime and unreliable, so these are never ranked
    # by dollars and any notice goes to the prime's contracting officer.
    max_subaward_entities: int = Field(0, ge=0, le=50)
    # entity name -> domain, for the pages a company publishes itself
    domains: dict[str, str] = Field(default_factory=dict)
    fetch_filing_bodies: bool = True
    min_severity: str = Field("low", pattern="^(info|low|medium|high|critical)$")
    skip_web: bool = False
    # A whole office or agency (scopes.py), read and screened over many runs.
    scope: str = Field("", max_length=300)

    @model_validator(mode="after")
    def needs_a_subject(self) -> ScreenRequest:
        agency = (self.agency or "").strip()
        recipient = (self.recipient or "").strip()
        if self.scope:
            from ..scopes import ScopeError, parse
            try:
                self.scope = parse(self.scope).id
            except ScopeError as exc:
                raise ValueError(str(exc)) from exc
            self.agency, self.recipient = agency, recipient
            return self
        if not agency and not recipient:
            raise ValueError(
                "Name an agency to screen its awards, or a recipient to screen "
                "one contractor wherever its awards come from.")
        if agency and len(agency) < 2:
            raise ValueError("That agency name is too short to match anything.")
        if recipient and len(recipient) < 2:
            raise ValueError("That contractor name is too short to match anything.")
        self.agency, self.recipient = agency, recipient
        return self

    @model_validator(mode="after")
    def websites_are_public(self) -> ScreenRequest:
        """A contractor's website must be on the public internet. The server
        fetches it, so an internal address here would have the server read
        its own network for whoever asked (netguard.py, which checks again
        with DNS before each fetch)."""
        from ..netguard import refusal_for_domain

        if len(self.domains) > 100:
            raise ValueError("Give websites for at most 100 contractors.")
        for name, domain in self.domains.items():
            if len(domain) > 300:
                raise ValueError(f"The website given for {name} is too long.")
            reason = refusal_for_domain(domain)
            if reason:
                raise ValueError(f"The website given for {name} cannot be used: {reason}.")
        return self


class WatchlistRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    screen: ScreenRequest
    # Screening-policy settings this watchlist changes, e.g.
    # {"notice_min_severity": "low"}. Anything not named follows the tenant.
    policy: dict | None = None


class PortfolioRequest(BaseModel):
    """Companies to mint a portfolio key for. Entity keys, or bare names."""
    name: str = Field("Portfolio", max_length=120)
    companies: list[str] = Field(..., min_length=1, max_length=500)


class PortfolioKey(BaseModel):
    key: str = Field(..., min_length=1, max_length=64_000)
    # A portfolio of a whole office lists its contractors a page at a time.
    offset: int = Field(0, ge=0, le=1_000_000)


class ScopeWatch(BaseModel):
    """Watch every contractor in an office or agency, with alerts, in one go."""
    scope: str = Field(..., min_length=2, max_length=300)
    # Who is emailed when one of them changes. Empty: no alert list yet.
    emails: list[str] = Field(default_factory=list, max_length=25)
    months_back: int = Field(12, ge=1, le=36)


EMAIL_RX = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"
MAX_ALERT_RECIPIENTS = 25


class AlertSubscriptionRequest(BaseModel):
    """Who to email about a portfolio. Companies come from the portfolio key."""
    subscription_id: str = Field("", max_length=40)
    name: str = Field("Portfolio", max_length=120)
    # May be empty when updating a list: a visitor to a public site adds to
    # the addresses already on it rather than restating them (they are not
    # shown in full). The route refuses a list that would end up with none.
    emails: list[str] = Field(default_factory=list, max_length=MAX_ALERT_RECIPIENTS)
    portfolio_key: str = Field(..., min_length=1, max_length=64_000)
    active: bool = True

    @model_validator(mode="after")
    def clean_emails(self) -> AlertSubscriptionRequest:
        import re

        cleaned, bad = [], []
        for raw in self.emails:
            for part in re.split(r"[,;\s]+", raw or ""):
                if not part:
                    continue
                (cleaned if re.match(EMAIL_RX, part) else bad).append(part.lower())
        if bad:
            raise ValueError(f"Not an email address: {', '.join(bad[:5])}")
        self.emails = list(dict.fromkeys(cleaned))[:MAX_ALERT_RECIPIENTS]
        return self


class VehicleRequest(BaseModel):
    """One change to how investment funds named after a contractor are followed.

    `look` and `more` go to EDGAR; the others only record a decision.
    """
    phrase: str = Field("", max_length=120)
    # Ask EDGAR which filers are named after `phrase`. Names only.
    look: bool = False
    # Read what the next few funds found have filed.
    more: bool = False
    # Email the portfolio's alert list when a matching fund files from now on.
    watching: bool | None = None
    # A fund's SEC number, to mark it as not connected to this contractor —
    # or, in `related`, to undo that.
    unrelated: str = Field("", pattern=r"^\d{0,10}$")
    related: str = Field("", pattern=r"^\d{0,10}$")


class ManagerRequest(BaseModel):
    """One step of finding which investment firms manage a contractor's funds.

    `find` asks the SEC's adviser database which firms are worth reading;
    `check` reads one firm's Form ADV. Separate requests, because reading a
    firm is a download of up to 40 MB and there may be a dozen.
    """
    find: bool = False
    check: str = Field("", pattern=r"^\d{0,10}$")


class PortfolioEdit(BaseModel):
    """Add or drop companies, returning a new key.

    An empty `key` starts a portfolio, so the first "add to portfolio" on a
    contractor page does not need the reader to have built one first.
    """
    key: str = Field("", max_length=64_000)
    # Empty keeps the name the portfolio has. A default of "Portfolio" here
    # renamed every portfolio that had a company added or removed.
    name: str = Field("", max_length=120)
    add: list[str] = Field(default_factory=list, max_length=500)
    remove: list[str] = Field(default_factory=list, max_length=500)
    # Display names for what is being added, when the database cannot supply
    # one — an investment firm added by CRD has never been screened here.
    names: dict[str, str] = Field(default_factory=dict)


class NoticeSend(BaseModel):
    """Who an approved notice goes to: the contracting officer on it, an address
    the reviewer chooses (`copy_to`), both, or — on approval — nobody yet."""
    send_to: Literal["officer", "copy", "both", "none"] = "officer"
    copy_to: str = Field("", max_length=254)

    @model_validator(mode="after")
    def clean_copy_to(self) -> NoticeSend:
        import re

        self.copy_to = self.copy_to.strip().lower()
        if self.send_to in ("copy", "both"):
            if not self.copy_to:
                raise ValueError("Give the address to send the notice to.")
            if not re.match(EMAIL_RX, self.copy_to):
                raise ValueError(f"Not an email address: {self.copy_to}")
        else:
            self.copy_to = ""
        return self

    @property
    def to_officer(self) -> bool:
        return self.send_to in ("officer", "both")


class NoticeDecision(NoticeSend):
    """An approve or reject. `body_text` lets a reviewer correct wording first.

    On approval, the notice is then sent as `send_to` says — to the officer
    unless told otherwise, as approving always has. A reject sends nothing.
    """
    note: str = ""
    body_text: str = ""
    decided_by: str = ""


MAX_PORTFOLIO_RECIPIENTS = 10


class PortfolioEmailRequest(BaseModel):
    """Email a portfolio to yourself, or to colleagues."""
    key: str = Field(..., min_length=1, max_length=64_000)
    to: list[str] = Field(..., min_length=1, max_length=MAX_PORTFOLIO_RECIPIENTS)
    note: str = Field("", max_length=1000)

    @model_validator(mode="after")
    def clean_to(self) -> PortfolioEmailRequest:
        import re

        cleaned, bad = [], []
        for raw in self.to:
            for part in re.split(r"[,;\s]+", raw or ""):
                if part:
                    (cleaned if re.match(EMAIL_RX, part) else bad).append(part.lower())
        if bad:
            raise ValueError(f"Not an email address: {', '.join(bad[:5])}")
        if not cleaned:
            raise ValueError("Add at least one email address.")
        if len(set(cleaned)) > MAX_PORTFOLIO_RECIPIENTS:
            raise ValueError(f"At most {MAX_PORTFOLIO_RECIPIENTS} addresses at a time.")
        self.to = list(dict.fromkeys(cleaned))
        self.note = self.note.strip()
        return self


class RuleSetting(BaseModel):
    """A tenant's override for one rule.

    `weight` scales the rule's score; the severity band is recomputed from the
    result, so a rule scored down cannot keep a label it no longer earns.
    """
    enabled: bool = True
    weight: float = Field(1.0, ge=0.0, le=5.0)
    note: str = ""
    decided_by: str = ""


class IdentityDecision(BaseModel):
    """A human verdict on which SEC registrant a contractor is.

    `rejected` means no registrant has been identified, and the screen stops
    attributing filings to this contractor — not merely "unconfirmed".
    """
    status: Literal["auto", "confirmed", "rejected"]
    # 10 digits, zero-padded, as EDGAR returns them.
    cik: str | None = Field(None, pattern=r"^\d{10}$")
    matched_title: str = ""
    note: str = ""
    decided_by: str = ""


class SignalDisposition(BaseModel):
    """A reviewer's verdict on one signal — the tool's only labelled data."""
    signal_id: str = Field(..., min_length=4, max_length=64)
    entity_key: str = Field(..., min_length=1, max_length=128)
    rule_id: str = Field(..., min_length=1, max_length=64)
    verdict: Literal["true_positive", "false_positive", "unclear"]
    category: str = ""
    severity: str = ""
    note: str = ""
    decided_by: str = ""
    run_id: str = ""


class Credentials(BaseModel):
    """Email and password, for signing up or in. Checked in accounts.py."""
    email: str = Field(..., max_length=254)
    password: str = Field(..., max_length=1024)
    # Signing up only: what to call the new organisation. Defaults to the
    # address's domain.
    organisation: str = Field("", max_length=120)
    # Signing up only, and optional: what the site's emails call them.
    name: str = Field("", max_length=120)


class PasswordChange(BaseModel):
    current_password: str = Field(..., max_length=1024)
    new_password: str = Field(..., max_length=1024)


class AccountPortfolio(BaseModel):
    """The portfolio key kept on the account; empty clears it."""
    portfolio_key: str = Field("", max_length=64_000)


class EmailOnly(BaseModel):
    email: str = Field(..., max_length=254)


class TokenPassword(BaseModel):
    """A link's token, and the password chosen on the page it opened."""
    token: str = Field(..., min_length=10, max_length=200)
    password: str = Field(..., max_length=1024)
    # Joining by invitation only, and optional: what the site's emails call them.
    name: str = Field("", max_length=120)


class NameChange(BaseModel):
    name: str = Field("", max_length=120)


class InviteRequest(BaseModel):
    email: str = Field(..., max_length=254)
    role: Literal["member", "owner"] = "member"


class OrganisationRename(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
