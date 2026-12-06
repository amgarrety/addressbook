"""After a scan or paste: fix the street name from local Census data, then verify it with Google (USPS data)."""
from . import streets, usps

FIELDS = ("line1", "line2", "city", "state", "postal_code")


def enrich(parsed: dict) -> dict:
    out = dict(parsed)
    notes = []

    # 1. Street name, on this server
    street = {"status": "skip"}
    if out.get("line1") and out.get("postal_code"):
        street = streets.correct(out["line1"], out["postal_code"])
        if street["status"] == "corrected":
            notes.append({"kind": "fixed", "text": f"Street corrected from “{out['line1']}” to “{street['line1']}” "
                                                   f"using the streets in {out['postal_code'][:5]}."})
            out["line1"] = street["line1"]
        elif street["status"] == "match":
            out["line1"] = street["line1"]
        elif street["status"] == "unavailable":
            notes.append({"kind": "warn", "text": "Couldn't fetch this area's street list from the Census Bureau "
                                                  "just now, so the street name wasn't checked."})
        elif street["status"] in ("unsure", "unknown"):
            notes.append({"kind": "warn", "text": "That street doesn't match one in this ZIP."
                          + (" Tap a suggestion if one is right." if street.get("suggestions") else "")})
    out["street_check"] = street

    # 2. Address verification, if set up and there's enough to look up
    check = {"status": "off"}
    if usps.configured() and out.get("line1") and (out.get("postal_code") or out.get("state")):
        try:
            check = usps.lookup({k: out.get(k) for k in FIELDS})
        except usps.RateLimited:
            check = {"status": "busy", "message": "The address-check limit is used up for now. The address will "
                                                  "be checked in the background after you save."}
        except usps.USPSError as e:
            check = {"status": "error", "message": str(e)}
        std = check.get("fields")
        if std and check["status"] in ("Y", "D", "S"):
            for k in FIELDS:
                if std.get(k) or k == "line2":
                    out[k] = std[k]
            out["found"] = True
        if check["status"] != "off":
            notes.append({"kind": "ok" if check["status"] == "Y" else "warn", "text": check.get("message", "")})
    out["usps"] = check
    out["notes"] = notes
    return out
