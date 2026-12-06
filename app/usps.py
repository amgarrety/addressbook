"""Confirm an address exists and get its USPS standard form with ZIP+4.

Two providers give the same answer (a USPS DPV code):
- Google Address Validation API in USPS CASS mode, when GOOGLE_MAPS_API_KEY is set (5,000 free a month).
- USPS Addresses API v3, when USPS_CLIENT_ID / USPS_CLIENT_SECRET are set. Since August 2026 USPS requires
  a signed Addresses API license, and new apps get 60 requests an hour.
Google wins when both are set; ADDRESS_PROVIDER=usps or =google overrides that.

Every call goes through one limiter, results are cached, and the background checker only uses what
scans leave unused.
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

CLIENT_ID = os.environ.get("USPS_CLIENT_ID")
CLIENT_SECRET = os.environ.get("USPS_CLIENT_SECRET")
API_BASE = os.environ.get("USPS_API_BASE", "https://apis.usps.com").rstrip("/")


def _provider() -> str | None:
    want = os.environ.get("ADDRESS_PROVIDER", "").lower()
    usps_ok, google_ok = bool(CLIENT_ID and CLIENT_SECRET), google_addr.configured()
    if want == "usps" and usps_ok:
        return "usps"
    if want == "google" and google_ok:
        return "google"
    return "google" if google_ok else ("usps" if usps_ok else None)


PROVIDER = _provider()
HOURLY_LIMIT = int(os.environ.get("USPS_HOURLY_LIMIT", "600" if PROVIDER == "google" else "60"))
BACKGROUND_SHARE = 0.75  # the background checker stops at 75% of the hourly limit; scans get the rest
KEEP_UPPERCASE = os.environ.get("USPS_UPPERCASE", "0") == "1"  # USPS returns capitals; default is to tidy them

DPV_MEANING = {
    "Y": "USPS confirmed this address.",
    "D": "USPS found the building, but it needs an apartment or unit number.",
    "S": "USPS found the building, but not this apartment or unit number.",
    "N": "USPS found the street, but not this house number.",
}


def configured() -> bool:
    return PROVIDER is not None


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
_token = {"value": None, "expires": 0.0}


def _client() -> httpx.Client:
    return httpx.Client(timeout=15)


def _get_token(client: httpx.Client) -> str:
    if _token["value"] and time.time() < _token["expires"] - 60:
        return _token["value"]
    r = client.post(f"{API_BASE}/oauth2/v3/token", json={
        "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "grant_type": "client_credentials"})
    if r.status_code != 200:
        raise USPSError(f"USPS sign-in failed ({r.status_code}). Check USPS_CLIENT_ID and USPS_CLIENT_SECRET.")
    body = r.json()
    _token["value"] = body["access_token"]
    _token["expires"] = time.time() + float(body.get("expires_in", 3600))
    return _token["value"]


def _key(f: dict) -> str:
    parts = [f.get(k) or "" for k in ("line1", "line2", "city", "state", "postal_code")]
    return "|".join(re.sub(r"\s+", " ", p).strip().upper() for p in parts)


def _tidy(s: str) -> str:
    return s if KEEP_UPPERCASE else nice_case(s or "")


def lookup(fields: dict, background: bool = False, client: httpx.Client | None = None) -> dict:
    """Returns {status, message, fields?}. status is a DPV code (Y/D/S/N), 'none' or 'error'.
    Raises RateLimited when the hourly budget is used up (nothing is cached in that case)."""
    if not configured():
        return {"status": "off", "message": "USPS checking isn't set up."}
    key = _key(fields)
    with get_db() as db:
        row = db.execute("SELECT response FROM usps_cache WHERE key = ?", (key,)).fetchone()
    if row:
        return json.loads(row["response"])

    zip5 = (fields.get("postal_code") or "")[:5]
    params = {"streetAddress": fields.get("line1") or "", "state": (fields.get("state") or "").upper()[:2]}
    if fields.get("line2"):
        params["secondaryAddress"] = fields["line2"]
    if fields.get("city"):
        params["city"] = fields["city"]
    if re.fullmatch(r"\d{5}", zip5):
        params["ZIPCode"] = zip5
    if not params["streetAddress"] or not (params["state"] or "ZIPCode" in params):
        return {"status": "error", "message": "Needs at least a street and a state or ZIP to check."}

    limiter.take(background)
    if PROVIDER == "google":
        result = _lookup_google(fields, client)
        if result["status"] != "error":
            with get_db() as db:
                db.execute("INSERT OR REPLACE INTO usps_cache(key, response) VALUES (?, ?)",
                           (key, json.dumps(result)))
        return result
    own = client is None
    client = client or _client()
    try:
        token = _get_token(client)
        r = client.get(f"{API_BASE}/addresses/v3/address", params=params,
                       headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    except httpx.HTTPError as e:
        raise USPSError(f"Couldn't reach USPS: {e.__class__.__name__}")
    finally:
        if own:
            client.close()

    if r.status_code == 429:
        raise RateLimited()
    if r.status_code in (400, 404):
        result = {"status": "none", "message": "USPS couldn't find this address."}
    elif r.status_code != 200:
        raise USPSError(f"USPS returned an error ({r.status_code}). Try again later.")
    else:
        body = r.json()
        a, info = body.get("address", {}), body.get("additionalInfo", {})
        dpv = info.get("DPVConfirmation") or "none"
        z = a.get("ZIPCode", "")
        std = {
            "line1": _tidy(a.get("streetAddress", "")),
            "line2": _tidy(a.get("secondaryAddress", "")),
            "city": _tidy(a.get("city", "")),
            "state": a.get("state", ""),
            "postal_code": f"{z}-{a['ZIPPlus4']}" if z and a.get("ZIPPlus4") else z,
        }
        result = {"status": dpv, "message": DPV_MEANING.get(dpv, "USPS couldn't confirm this address."),
                  "fields": std}
    with get_db() as db:
        db.execute("INSERT OR REPLACE INTO usps_cache(key, response) VALUES (?, ?)", (key, json.dumps(result)))
    return result


def _lookup_google(fields: dict, client: httpx.Client | None) -> dict:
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
    if res["status"] == "none":
        return {"status": "none", "message": "USPS couldn't find this address."}
    if res["status"] == "error":
        return res
    std = {k: (v if k in ("state", "postal_code") else _tidy(v)) for k, v in res["fields"].items()}
    return {"status": res["status"], "message": DPV_MEANING[res["status"]], "fields": std}


def differs(saved: dict, std: dict) -> bool:
    """True when USPS's version is different in substance, not just capitalization or spacing."""
    def n(v):
        return re.sub(r"[\s.,#]", "", (v or "").upper())
    return any(n(saved.get(k)) != n(std.get(k)) for k in ("line1", "line2", "city", "state", "postal_code"))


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
        log.warning("USPS check failed for address %s: %s", address_id, e)
        res = {"status": "error", "message": str(e)}
    suggestion = None
    if res.get("fields") and res["status"] in ("Y", "D", "S") and differs(saved, res["fields"]):
        suggestion = json.dumps(res["fields"])
    with get_db() as db:
        db.execute("""UPDATE addresses SET usps_status = ?, usps_checked_at = ?, usps_suggestion = ?, usps_queued = 0
                      WHERE id = ?""",
                   (res["status"], datetime.now().isoformat(timespec="seconds"), suggestion, address_id))
    return res["status"]


def auto_on(db=None) -> bool:
    """Whether new and changed addresses are sent to USPS without being asked."""
    if db is None:
        with get_db() as db:
            return meta_get(db, "usps_auto", "1") == "1"
    return meta_get(db, "usps_auto", "1") == "1"


def set_auto(db, on: bool):
    meta_set(db, "usps_auto", "1" if on else "0")


def stop(db) -> int:
    """Empty the waiting list. A lookup already on its way to USPS (about a second) still finishes."""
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


async def worker(interval: float | None = None):
    """One saved address at a time: every 75 seconds with USPS (48 an hour), every 5 seconds with Google.
    Pauses whenever the hourly budget is short."""
    if not configured():
        log.info("No GOOGLE_MAPS_API_KEY or USPS_CLIENT_ID / USPS_CLIENT_SECRET set; address checking disabled")
        return
    if interval is None:
        interval = 5.0 if PROVIDER == "google" else 75.0
    log.info("Address checking uses %s", "Google Address Validation (USPS CASS)" if PROVIDER == "google" else "USPS")
    while True:
        with get_db() as db:
            row = db.execute("SELECT id FROM addresses WHERE usps_queued = 1 ORDER BY id LIMIT 1").fetchone()
        if row:
            await asyncio.to_thread(check_saved, row["id"])
        await asyncio.sleep(interval)
