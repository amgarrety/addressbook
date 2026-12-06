"""Google Address Validation API with USPS CASS mode: the same DPV answer USPS gives, without a USPS license.

Google gives 5,000 free Address Validation Pro requests a month, then charges per request. A monthly
counter here stops before the free allowance runs out (GOOGLE_MONTHLY_LIMIT, default 4,500). Also set a
daily quota on the API in the Google Cloud console as a hard stop that doesn't depend on this code.
"""
import logging
import os
import re
from datetime import datetime, timezone

import httpx

from .db import get_db, meta_get, meta_set

log = logging.getLogger("people.google")

API_KEY = os.environ.get("GOOGLE_MAPS_API_KEY")
API_URL = os.environ.get("GOOGLE_ADDRESS_VALIDATION_URL",
                         "https://addressvalidation.googleapis.com/v1:validateAddress")
MONTHLY_LIMIT = int(os.environ.get("GOOGLE_MONTHLY_LIMIT", "4500"))

# USPS puts the unit on the first line ("12 MAIN ST APT 4"); the app keeps it in line2.
_UNIT = re.compile(r"^(.*?\S)\s+((?:APT|STE|UNIT|BLDG|FL|RM|LOT|SPC|TRLR|DEPT|PH|BSMT|FRNT|REAR|LOWR|UPPR|OFC)"
                   r"\b.*|#\s*\S.*)$", re.I)


class MonthlyLimit(Exception):
    pass


def configured() -> bool:
    return bool(API_KEY)


def _month() -> str:
    # Google bills by calendar month in Pacific time; UTC is close enough given the margin below the free 5,000.
    return datetime.now(timezone.utc).strftime("%Y-%m")


def used_this_month() -> int:
    with get_db() as db:
        v = meta_get(db, "google_av_usage", "")
    month, _, n = v.partition(" ")
    return int(n) if month == _month() and n.isdigit() else 0


def _count_one():
    with get_db() as db:
        v = meta_get(db, "google_av_usage", "")
        month, _, n = v.partition(" ")
        n = int(n) + 1 if month == _month() and n.isdigit() else 1
        meta_set(db, "google_av_usage", f"{_month()} {n}")


def split_unit(line: str) -> tuple[str, str]:
    m = _UNIT.match(line or "")
    return (m.group(1), m.group(2)) if m else (line or "", "")


def request(fields: dict, client: httpx.Client) -> tuple[int, dict]:
    """Calls Google once. Returns (HTTP status, parsed body). Raises MonthlyLimit before calling if the cap is hit."""
    if used_this_month() >= MONTHLY_LIMIT:
        raise MonthlyLimit()
    address = {"regionCode": "US",
               "addressLines": [l for l in (fields.get("line1"), fields.get("line2")) if l]}
    if fields.get("city"):
        address["locality"] = fields["city"]
    if fields.get("state"):
        address["administrativeArea"] = fields["state"].upper()[:2]
    if fields.get("postal_code"):
        address["postalCode"] = fields["postal_code"]
    r = client.post(API_URL, params={"key": API_KEY},
                    json={"address": address, "enableUspsCass": True})
    _count_one()  # count every request that reached Google, billed or not, to stay on the safe side
    try:
        body = r.json()
    except ValueError:
        body = {}
    return r.status_code, body


def error_text(status: int, body: dict) -> str:
    msg = (body.get("error") or {}).get("message", "")
    if status in (400, 403) and ("API key" in msg or "API_KEY" in msg):
        return "Google rejected the API key. Check GOOGLE_MAPS_API_KEY."
    if status == 403:
        return ("Google refused the request (403). Make sure the Address Validation API is enabled for the "
                "key's project, billing is on, and any API restrictions on the key include it.")
    return f"Google returned an error ({status})." + (f" {msg}" if msg else "")


def parse(body: dict) -> dict:
    """Turns a 200 response into the app's {status, fields?} shape. status is a DPV code or 'none'/'error'."""
    usps = (body.get("result") or {}).get("uspsData") or {}
    if usps.get("errorMessage"):
        return {"status": "error", "message": "USPS data wasn't returned for this address. Try again later."}
    dpv = usps.get("dpvConfirmation") or ""
    std = usps.get("standardizedAddress") or {}
    if dpv not in ("Y", "D", "S", "N") or not std.get("firstAddressLine"):
        return {"status": "none"}
    line1, unit = split_unit(std.get("firstAddressLine", ""))
    line2 = " ".join(p for p in (unit, std.get("secondAddressLine", "")) if p)
    z, z4 = std.get("zipCode", ""), std.get("zipCodeExtension", "")
    return {"status": dpv, "fields": {
        "line1": line1, "line2": line2, "city": std.get("city", ""), "state": std.get("state", ""),
        "postal_code": f"{z}-{z4}" if z and z4 else z}}
