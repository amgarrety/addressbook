"""Confirm an address exists and get its USPS standard form with ZIP+4, through Google's Address
Validation API in USPS CASS mode (set GOOGLE_MAPS_API_KEY; 5,000 free requests a month).

The module keeps the name "usps" because the answer is USPS data (DPV codes Y/D/S/N) and the database
columns are named after it. Every call goes through one limiter, results are cached, and the background
checker only uses what scans leave unused.
"""
import asyncio
import json
import logging
import os
import re
import time
from collections import deque
from datetime import datetime

import httpx

from . import google_addr
from .addrparse import nice_case
from .db import get_db, meta_get, meta_set

log = logging.getLogger("people.usps")

HOURLY_LIMIT = int(os.environ.get("ADDRESS_HOURLY_LIMIT", "600"))
BACKGROUND_SHARE = 0.75  # the background checker stops at 75% of the hourly limit; scans get the rest
KEEP_UPPERCASE = os.environ.get("USPS_UPPERCASE", "0") == "1"  # USPS data comes in capitals; default is to tidy them

DPV_MEANING = {
    "Y": "Verified: the post office delivers to this address.",
    "D": "The building was found, but it needs an apartment or unit number.",
    "S": "The building was found, but not this apartment or unit number.",
    "N": "The street was found, but not this house number.",
}


def configured() -> bool:
    return google_addr.configured()


class RateLimited(Exception):
    pass


class USPSError(Exception):
    pass


class _Limiter:
    def __init__(self):
        self.calls: deque[float] = deque()

    def used(self) -> int:
        cutoff = time.time() - 3600
        while self.calls and self.calls[0] < cutoff:
            self.calls.popleft()
        return len(self.calls)

    def take(self, background=False):
        cap = int(HOURLY_LIMIT * BACKGROUND_SHARE) if background else HOURLY_LIMIT
        if self.used() >= cap:
            raise RateLimited()
        self.calls.append(time.time())


limiter = _Limiter()


def _client() -> httpx.Client:
    return httpx.Client(timeout=15)


def _key(f: dict) -> str:
    parts = [f.get(k) or "" for k in ("line1", "line2", "city", "state", "postal_code")]
    return "|".join(re.sub(r"\s+", " ", p).strip().upper() for p in parts)


def _tidy(s: str) -> str:
    return s if KEEP_UPPERCASE else nice_case(s or "")


def lookup(fields: dict, background: bool = False, client: httpx.Client | None = None) -> dict:
    """Returns {status, message, fields?}. status is a DPV code (Y/D/S/N), 'none' or 'error'.
    Raises RateLimited when the hourly or monthly budget is used up (nothing is cached in that case)."""
    if not configured():
        return {"status": "off", "message": "Address verification isn't set up."}
    key = _key(fields)
    with get_db() as db:
        row = db.execute("SELECT response FROM usps_cache WHERE key = ?", (key,)).fetchone()
    if row:
        return json.loads(row["response"])
    zip5 = (fields.get("postal_code") or "")[:5]
    if not fields.get("line1") or not ((fields.get("state") or "").strip() or re.fullmatch(r"\d{5}", zip5)):
        return {"status": "error", "message": "Needs at least a street and a state or ZIP to check."}

    limiter.take(background)
    own = client is None
    client = client or _client()
    try:
        status, body = google_addr.request(fields, client)
    except google_addr.MonthlyLimit:
        log.warning("Google monthly limit reached (%s); checks pause until next month", google_addr.MONTHLY_LIMIT)
        raise RateLimited()
    except httpx.HTTPError as e:
        raise USPSError(f"Couldn't reach Google: {e.__class__.__name__}")
    finally:
        if own:
            client.close()
    if status == 429:
        raise RateLimited()
    if status != 200:
        raise USPSError(google_addr.error_text(status, body))
    res = google_addr.parse(body)
    if res["status"] == "error":
        return res                     # not cached: worth trying again later
    if res["status"] == "none":
        result = {"status": "none", "message": "This address couldn't be found."}
    else:
        std = {k: (v if k in ("state", "postal_code") else _tidy(v)) for k, v in res["fields"].items()}
        result = {"status": res["status"], "message": DPV_MEANING[res["status"]], "fields": std}
    with get_db() as db:
        db.execute("INSERT OR REPLACE INTO usps_cache(key, response) VALUES (?, ?)", (key, json.dumps(result)))
    return result


def differs(saved: dict, std: dict) -> bool:
    """True when USPS's version is different in substance, not just capitalization or spacing."""
    def n(v):
        return re.sub(r"[\s.,#]", "", (v or "").upper())
    return any(n(saved.get(k)) != n(std.get(k)) for k in ("line1", "line2", "city", "state", "postal_code"))


def zip4_only(saved: dict, std: dict) -> str | None:
    """The ZIP+4 to add when the post office's version is the saved address exactly (extra spaces and
    the state's capitals aside) plus a ZIP+4. None when anything else would change, including an
    abbreviation or capitalization, so that still waits for approval."""
    def n(v, upper=False):
        v = " ".join((v or "").split())
        return v.upper() if upper else v
    if any(n(saved.get(k)) != n(std.get(k)) for k in ("line1", "line2", "city")) or \
            n(saved.get("state"), True) != n(std.get("state"), True):
        return None
    have, new = (saved.get("postal_code") or "").strip(), (std.get("postal_code") or "").strip()
    if re.fullmatch(r"\d{5}-\d{4}", new) and (have in ("", new[:5])):
        return new
    return None


def apply_zip4_suggestions(db) -> int:
    """Adds the ZIP+4 to saved addresses whose only pending suggestion is the ZIP+4 (run at start-up for
    suggestions made before this rule)."""
    n = 0
    for a in db.execute("SELECT * FROM addresses WHERE usps_suggestion IS NOT NULL").fetchall():
        z = zip4_only(dict(a), json.loads(a["usps_suggestion"]))
        if z:
            db.execute("UPDATE addresses SET postal_code = ?, usps_suggestion = NULL WHERE id = ?", (z, a["id"]))
            n += 1
    return n


# ---------- saved addresses: background checking ----------

def check_saved(address_id: int, background: bool = True) -> str:
    with get_db() as db:
        a = db.execute("SELECT * FROM addresses WHERE id = ?", (address_id,)).fetchone()
    if not a:
        return "gone"
    saved = {k: a[k] for k in ("line1", "line2", "city", "state", "postal_code")}
    try:
        res = lookup(saved, background=background)
    except RateLimited:
        return "rate-limited"
    except USPSError as e:
        log.warning("Address check failed for address %s: %s", address_id, e)
        res = {"status": "error", "message": str(e)}
    suggestion = None
    zip4 = None
    if res.get("fields") and res["status"] in ("Y", "D", "S") and differs(saved, res["fields"]):
        zip4 = zip4_only(saved, res["fields"])
        if not zip4:                       # anything beyond adding the ZIP+4 needs approval
            suggestion = json.dumps(res["fields"])
    with get_db() as db:
        if zip4:
            db.execute("UPDATE addresses SET postal_code = ? WHERE id = ?", (zip4, address_id))
        db.execute("""UPDATE addresses SET usps_status = ?, usps_checked_at = ?, usps_suggestion = ?, usps_queued = 0
                      WHERE id = ?""",
                   (res["status"], datetime.now().isoformat(timespec="seconds"), suggestion, address_id))
    return res["status"]


def auto_on(db=None) -> bool:
    """Whether new and changed addresses are verified without being asked."""
    if db is None:
        with get_db() as db:
            return meta_get(db, "usps_auto", "1") == "1"
    return meta_get(db, "usps_auto", "1") == "1"


def set_auto(db, on: bool):
    meta_set(db, "usps_auto", "1" if on else "0")


def stop(db) -> int:
    """Empty the waiting list. A lookup already sent (about a second) still finishes."""
    return db.execute("UPDATE addresses SET usps_queued = 0 WHERE usps_queued = 1").rowcount


def queue(db, address_id: int, force: bool = False):
    """Line an address up for the background check: always when asked for (force), otherwise only while
    automatic checking is on."""
    if configured() and (force or auto_on(db)):
        db.execute("UPDATE addresses SET usps_queued = 1, usps_status = NULL, usps_suggestion = NULL WHERE id = ?",
                   (address_id,))


def queue_all(db) -> int:
    if not configured():
        return 0
    cur = db.execute("""UPDATE addresses SET usps_queued = 1 WHERE is_current = 1 AND line1 IS NOT NULL
                        AND (usps_status IS NULL OR usps_status IN ('error'))""")
    return cur.rowcount


def queued_count() -> int:
    with get_db() as db:
        return db.execute("SELECT COUNT(*) FROM addresses WHERE usps_queued = 1").fetchone()[0]


INTERVAL = 5.0  # seconds between background checks


async def worker(interval: float = INTERVAL):
    """One saved address at a time, pausing whenever the hourly budget is short."""
    if not configured():
        log.info("GOOGLE_MAPS_API_KEY not set; address verification is off")
        return
    log.info("Address verification uses Google Address Validation (USPS CASS)")
    with get_db() as db:
        if n := apply_zip4_suggestions(db):
            log.info("Added the ZIP+4 to %s addresses that needed nothing else", n)
    while True:
        with get_db() as db:
            row = db.execute("SELECT id FROM addresses WHERE usps_queued = 1 ORDER BY id LIMIT 1").fetchone()
        if row:
            await asyncio.to_thread(check_saved, row["id"])
        await asyncio.sleep(interval)
