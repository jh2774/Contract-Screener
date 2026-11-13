"""Limits on costly work for visitors without an account, on a public site.

Anyone can open a public site and screen any company or office, and a first
screen starts at once. Each one reads from the SEC, FPDS, USAspending and
others for up to four minutes, and those sources ask to be used gently (the
SEC blocks a host that asks too often). With nothing to stop it, one script
could screen all day, spend the site's hosting allowance and get it blocked.

So visitors who are neither signed in nor holding a key have a ration, by
the hour and by the day; and screens by all of them together, a daily cap,
which keeps the sources' fair-use limits out of reach. Signed-in accounts and
key holders are not counted at all (the site's owner asked for that, November
2026). Lookups — search suggestions, the SEC's fund records — have a generous
hourly ration of their own.

A visitor is known by a hash of the address their requests come from (on
Vercel, the client's own address, which it does not let a request set), never
the address itself.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, Request

# bucket -> {period: how many}. "site day" is every visitor without an
# account, together.
LIMITS = {
    "screens": {"hour": 6, "day": 20, "site day": 200},
    "lookups": {"hour": 300},
}
WORDS = {"screens": ("screens", "started"), "lookups": ("lookups", "made")}


def visitor(request: Request) -> str:
    """Who is asking, as a hash of their address."""
    forwarded = (request.headers.get("x-vercel-forwarded-for")
                 or request.headers.get("x-forwarded-for") or "")
    address = (forwarded.split(",")[0].strip() or request.headers.get("x-real-ip", "")
               or (request.client.host if request.client else ""))
    return hashlib.sha256(f"contract-screener|{address}".encode()).hexdigest()[:24]


def _periods(now: datetime) -> dict[str, str]:
    return {"hour": now.strftime("%Y-%m-%dT%H"), "day": now.strftime("%Y-%m-%d"),
            "site day": now.strftime("%Y-%m-%d")}


def check(store, bucket: str, request: Request, now: datetime | None = None) -> None:
    """Count one more of `bucket` for this visitor, or refuse it (429) with
    what to do instead."""
    now = now or datetime.now(timezone.utc)
    who = visitor(request)
    periods = _periods(now)
    limits = LIMITS[bucket]
    word, done = WORDS[bucket]
    for period, limit in limits.items():
        key = "*" if period == "site day" else who
        if store.rate_count(bucket, key, periods[period]) < limit:
            continue
        if period == "site day":
            detail = (f"Visitors without an account have {done} {limit} {word} on this site "
                      f"today, as many as it takes from them in a day. Sign in, or create an "
                      f"account, to carry on today; or try again tomorrow.")
        else:
            each, again = (("an hour", "in the next hour") if period == "hour"
                           else ("a day", "tomorrow"))
            detail = (f"Without an account, {limit} {word} {each} can be {done} from one "
                      f"connection, and this one has reached that. Sign in, or create an "
                      f"account, to carry on without a limit; or try again {again}.")
        raise HTTPException(429, detail,
                            headers={"Retry-After": str(_retry_after(period, now))})
    counts = [("*" if period == "site day" else who, periods[period]) for period in limits]
    store.rate_add(bucket, counts, prune_before=(now - timedelta(days=2)).strftime("%Y-%m-%d"))


def _retry_after(period: str, now: datetime) -> int:
    if period == "hour":
        return 3600 - now.minute * 60 - now.second
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return int((tomorrow - now).total_seconds())
