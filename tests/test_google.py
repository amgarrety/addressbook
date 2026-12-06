"""Google Address Validation provider against a fake Google server: scan pipeline, saved-address checks,
unit splitting, error handling, monthly cap, and provider choice."""
import json, os, shutil, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
D = "/tmp/people-google-test"; shutil.rmtree(D, ignore_errors=True); os.makedirs(D)
os.environ.update(DATA_DIR=D, COOKIE_SECURE="0", INITIAL_USERNAME="t", INITIAL_PASSWORD="tttttttttt",
                  GOOGLE_MAPS_API_KEY="gkey", GOOGLE_MONTHLY_LIMIT="20",
                  USPS_CLIENT_ID="id", USPS_CLIENT_SECRET="secret")  # both set: Google should win
import httpx
from fastapi.testclient import TestClient
from app import usps, main, google_addr
from app.db import get_db

assert usps.PROVIDER == "google" and usps.configured() and usps.HOURLY_LIMIT == 600

calls = {"n": 0, "mode": "ok"}
KNOWN = {  # upper-case first address line + ZIP5 -> USPS standardized address and DPV code
  ("1907 ORCHARD LN", "17601"): ({"firstAddressLine": "1907 ORCHARD LN", "city": "LANCASTER", "state": "PA",
                                  "zipCode": "17601", "zipCodeExtension": "4123"}, "Y"),
  ("9 ELM RD", "17601"): ({"firstAddressLine": "9 ELM RD", "city": "LANCASTER", "state": "PA",
                           "zipCode": "17601", "zipCodeExtension": "2201"}, "N"),
  ("22 HARBOR VIEW DR", "21230"): ({"firstAddressLine": "22 HARBOR VIEW DR", "city": "BALTIMORE", "state": "MD",
                                    "zipCode": "21230", "zipCodeExtension": "5100"}, "D"),
  ("40 MILL ST", "17401"): ({"firstAddressLine": "40 MILL ST APT 3B", "city": "YORK", "state": "PA",
                             "zipCode": "17401", "zipCodeExtension": "1150"}, "Y"),
}
def handler(req):
    calls["n"] += 1
    assert req.method == "POST" and req.url.path == "/v1:validateAddress"
    if calls["mode"] == "badkey":
        return httpx.Response(400, json={"error": {"code": 400, "message": "API key not valid. Please pass a valid API key."}})
    if calls["mode"] == "403":
        return httpx.Response(403, json={"error": {"code": 403, "message": "This API is not enabled."}})
    assert req.url.params["key"] == "gkey"
    body = json.loads(req.content)
    assert body["enableUspsCass"] is True and body["address"]["regionCode"] == "US"
    a = body["address"]
    hit = KNOWN.get((a["addressLines"][0].upper(), a.get("postalCode", "")[:5]))
    if not hit:  # Google still answers 200; there's just no USPS confirmation
        return httpx.Response(200, json={"result": {"verdict": {"validationGranularity": "OTHER"}, "uspsData": {}}})
    std, dpv = hit
    return httpx.Response(200, json={"result": {"verdict": {"addressComplete": dpv == "Y"},
                                                "uspsData": {"standardizedAddress": std, "dpvConfirmation": dpv}}})
usps._client = lambda: httpx.Client(transport=httpx.MockTransport(handler))
from app import streets
streets._client = lambda: httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(503)))

c = TestClient(main.app)
c.post("/login", data={"username": "t", "password": "tttttttttt"})

# 1. Paste pipeline: standardized, ZIP+4 added, tidy capitals, cached
r = c.post("/api/parse-address", data={"text": "Tony Russo\n1907 Orchard Ln\nLancaster PA 17601"}).json()
assert (r["line1"], r["city"], r["postal_code"], r["usps"]["status"]) == ("1907 Orchard Ln", "Lancaster", "17601-4123", "Y"), r
n = calls["n"]
c.post("/api/parse-address", data={"text": "Tony Russo\n1907 Orchard Ln\nLancaster PA 17601"})
assert calls["n"] == n, "second identical lookup should come from the cache"
r = c.post("/api/parse-address", data={"text": "1 Fake St, Nowhere, PA 17000"}).json()
assert r["usps"]["status"] == "none", r["usps"]
print("paste OK")

# 2. The unit USPS puts on line 1 goes back to line 2
res = usps.lookup({"line1": "40 Mill St", "line2": "Apt 3B", "city": "York", "state": "PA", "postal_code": "17401"})
assert res["fields"]["line1"] == "40 Mill St" and res["fields"]["line2"] == "Apt 3B", res
assert not usps.differs({"line1": "40 Mill St", "line2": "Apt 3B", "city": "York", "state": "PA",
                         "postal_code": "17401-1150"}, res["fields"])
assert google_addr.split_unit("12 MAIN ST # 4") == ("12 MAIN ST", "# 4")
assert google_addr.split_unit("100 STEWART AVE") == ("100 STEWART AVE", "")  # "STE" inside a word isn't a unit
print("unit split OK")

# 3. Saved addresses: background checks and suggestions, same as with USPS
for name, l1, city, st, z in [("Russo", "1907 orchard ln", "lancaster", "pa", "17601"), ("Elm", "9 Elm Rd", "Lancaster", "PA", "17601"),
                              ("Nguyen", "22 Harbor View Dr", "Baltimore", "MD", "21230")]:
    c.post("/households/new", data={"name": name, "line1": l1, "city": city, "state": st, "postal_code": z})
with get_db() as db: ids = [r[0] for r in db.execute("SELECT id FROM addresses WHERE usps_queued=1 ORDER BY id")]
for aid in ids: usps.check_saved(aid)
with get_db() as db:
    st = {r["line1"]: (r["usps_status"], bool(r["usps_suggestion"])) for r in db.execute("SELECT * FROM addresses")}
assert st == {"1907 orchard ln": ("Y", True), "9 Elm Rd": ("N", False), "22 Harbor View Dr": ("D", True)}, st
print("background OK:", st)

# 4. Errors: a bad key or a disabled API is reported plainly and not cached
with get_db() as db: db.execute("DELETE FROM usps_cache")
calls["mode"] = "badkey"
r = c.post("/api/parse-address", data={"text": "9 Elm Rd, Lancaster, PA 17601"}).json()
assert r["usps"]["status"] == "error" and "API key" in r["usps"]["message"], r["usps"]
calls["mode"] = "403"
r = c.post("/api/parse-address", data={"text": "9 Elm Rd, Lancaster, PA 17601"}).json()
assert r["usps"]["status"] == "error" and "Address Validation API is enabled" in r["usps"]["message"], r["usps"]
with get_db() as db: assert db.execute("SELECT COUNT(*) FROM usps_cache").fetchone()[0] == 0
calls["mode"] = "ok"
print("errors OK:", r["usps"]["message"])

# 5. Monthly cap: stops before Google is called again
used = google_addr.used_this_month()
assert used == calls["n"], (used, calls["n"])
with get_db() as db:
    db.execute("DELETE FROM usps_cache")
    db.execute("UPDATE meta SET value = ? WHERE key = 'google_av_usage'", (f"{google_addr._month()} 20",))
n = calls["n"]
r = c.post("/api/parse-address", data={"text": "9 Elm Rd, Lancaster, PA 17601"}).json()
assert r["usps"]["status"] == "busy" and calls["n"] == n, r["usps"]
print("monthly cap OK:", r["usps"]["message"])
print("GOOGLE TESTS PASS")
