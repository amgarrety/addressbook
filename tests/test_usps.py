"""Address verification flow against a fake Google Address Validation server: scan pipeline, saved-address
checks, accept/keep, rate limit, stopping and the automatic setting."""
import asyncio, json, os, shutil, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
D = "/tmp/people-usps-test"; shutil.rmtree(D, ignore_errors=True); os.makedirs(D)
os.environ.update(DATA_DIR=D, COOKIE_SECURE="0", INITIAL_USERNAME="t", INITIAL_PASSWORD="tttttttttt",
                  GOOGLE_MAPS_API_KEY="gkey", ADDRESS_HOURLY_LIMIT="8")
import httpx
from fastapi.testclient import TestClient
from app import usps, main
from app.db import get_db

calls = {"address": 0}
KNOWN = {  # upper-case first line + ZIP5 -> (USPS standardized address, DPV code), as Google's uspsData gives them
  ("1907 ORCHARD LN", "17601"): ({"firstAddressLine": "1907 ORCHARD LN", "city": "LANCASTER", "state": "PA", "zipCode": "17601", "zipCodeExtension": "4123"}, "Y"),
  ("9 ELM RD", "17601"): ({"firstAddressLine": "9 ELM RD", "city": "LANCASTER", "state": "PA", "zipCode": "17601", "zipCodeExtension": "2201"}, "N"),
  ("22 HARBOR VIEW DR", "21230"): ({"firstAddressLine": "22 HARBOR VIEW DR", "city": "BALTIMORE", "state": "MD", "zipCode": "21230", "zipCodeExtension": "5100"}, "D"),
}
def handler(req):
    calls["address"] += 1
    a = json.loads(req.content)["address"]
    hit = KNOWN.get((a["addressLines"][0].upper(), a.get("postalCode", "")[:5]))
    if not hit:
        return httpx.Response(200, json={"result": {"uspsData": {}}})
    std, dpv = hit
    return httpx.Response(200, json={"result": {"uspsData": {"standardizedAddress": std, "dpvConfirmation": dpv}}})
usps._client = lambda: httpx.Client(transport=httpx.MockTransport(handler))
from app import streets  # no real Census downloads in tests
streets._client = lambda: httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(503)))

c = TestClient(main.app)
c.post("/login", data={"username": "t", "password": "tttttttttt"})

# 1. Paste pipeline: USPS standardizes and adds ZIP+4
r = c.post("/api/parse-address", data={"text": "Tony Russo\n1907 orchard lane\nLancaster PA 17601"}).json()
print("paste:", r["line1"], r["city"], r["postal_code"], r["usps"]["status"], [n["text"] for n in r["notes"]])
# "orchard lane" isn't in KNOWN as typed, so this one should come back not found...
assert r["usps"]["status"] == "none"
r = c.post("/api/parse-address", data={"text": "Tony Russo\n1907 Orchard Ln\nLancaster PA 17601"}).json()
assert (r["line1"], r["city"], r["postal_code"], r["usps"]["status"]) == ("1907 Orchard Ln", "Lancaster", "17601-4123", "Y"), r
n_before = calls["address"]
c.post("/api/parse-address", data={"text": "Tony Russo\n1907 Orchard Ln\nLancaster PA 17601"})
assert calls["address"] == n_before, "second identical lookup should come from the cache"
print("paste OK: standardized, ZIP+4 added, cache hit")

# 2. Saved addresses are queued, checked in the background, and suggestions can be accepted
c.post("/households/new", data={"name": "Russo, Tony", "line1": "1907 orchard ln", "city": "lancaster", "state": "pa", "postal_code": "17601"})
c.post("/households/new", data={"name": "Elm", "line1": "9 Elm Rd", "city": "Lancaster", "state": "PA", "postal_code": "17601"})
c.post("/households/new", data={"name": "Nguyen", "line1": "22 Harbor View Dr", "city": "Baltimore", "state": "MD", "postal_code": "21230"})
c.post("/households/new", data={"name": "Nowhere", "line1": "1 Fake St", "city": "X", "state": "PA", "postal_code": "17000"})
assert usps.queued_count() == 4
for _ in range(4):
    with get_db() as db: aid = db.execute("SELECT id FROM addresses WHERE usps_queued=1 ORDER BY id LIMIT 1").fetchone()[0]
    usps.check_saved(aid)
with get_db() as db:
    st = {r["line1"]: (r["usps_status"], bool(r["usps_suggestion"])) for r in db.execute("SELECT * FROM addresses")}
print("background:", st)
# Harbor View matches exactly except for the ZIP+4, which is added without asking; the lower-case
# Orchard Ln would also change capitals, so it waits for approval
assert st == {"1907 orchard ln": ("Y", True), "9 Elm Rd": ("N", False), "22 Harbor View Dr": ("D", False), "1 Fake St": ("none", False)}, st
with get_db() as db: assert db.execute("SELECT postal_code FROM addresses WHERE line1='22 Harbor View Dr'").fetchone()[0] == "21230-5100"
# An abbreviation is an edit too
assert usps.zip4_only({"line1": "1907 Orchard Lane", "city": "Lancaster", "state": "PA", "postal_code": "17601"},
                      {"line1": "1907 Orchard Ln", "city": "Lancaster", "state": "PA", "postal_code": "17601-4123"}) is None
assert usps.zip4_only({"line1": "1907 Orchard Ln", "city": "Lancaster", "state": "pa", "postal_code": ""},
                      {"line1": "1907 Orchard Ln", "city": "Lancaster", "state": "PA", "postal_code": "17601-4123"}) == "17601-4123"
assert usps.zip4_only({"line1": "1907 Orchard Ln", "city": "Lancaster", "state": "PA", "postal_code": "17602"},
                      {"line1": "1907 Orchard Ln", "city": "Lancaster", "state": "PA", "postal_code": "17601-4123"}) is None
# Suggestions made before this rule are cleaned up at start-up
with get_db() as db:
    db.execute("""UPDATE addresses SET postal_code='21230', usps_suggestion=? WHERE line1='22 Harbor View Dr'""",
               (json.dumps({"line1": "22 Harbor View Dr", "line2": "", "city": "Baltimore", "state": "MD", "postal_code": "21230-5100"}),))
    assert usps.apply_zip4_suggestions(db) == 1
    assert db.execute("SELECT postal_code FROM addresses WHERE line1='22 Harbor View Dr'").fetchone()[0] == "21230-5100"
home = c.get("/").text
assert "Addresses to review" in home and home.count('Address not found') + home.count('Post office format') + home.count('House number') >= 3
page = c.get("/households/1").text
assert "The post office writes it as" in page and "17601-4123" in page
c.post("/addresses/1/usps", data={"action": "accept"})
with get_db() as db: a = dict(db.execute("SELECT * FROM addresses WHERE id=1").fetchone())
assert (a["line1"], a["city"], a["state"], a["postal_code"], a["usps_suggestion"]) == ("1907 Orchard Ln", "Lancaster", "PA", "17601-4123", None), a
assert "Verified</span>" in c.get("/households/1").text
assert "needs an apartment" in c.get("/households/3").text
print("accept OK; DPV messages shown")

# 3. Editing an address re-queues it; "Keep mine" clears a suggestion
c.post("/addresses/1/edit", data={"line1": "1907 ORCHARD LN", "city": "LANCASTER", "state": "PA", "postal_code": "17601"})
with get_db() as db: assert db.execute("SELECT usps_queued FROM addresses WHERE id=1").fetchone()[0] == 1
usps.check_saved(1)
c.post("/addresses/1/usps", data={"action": "keep"})
with get_db() as db: assert db.execute("SELECT usps_suggestion FROM addresses WHERE id=1").fetchone()[0] is None
print("re-queue and keep OK")

# 4. Rate limit: background stops at 75% of the hourly cap; scans can use the rest
usps.limiter.calls.clear(); usps.limiter.calls.extend([__import__("time").time()] * 6)  # 6 of 8 used
with get_db() as db: db.execute("DELETE FROM usps_cache")
try:
    usps.lookup({"line1": "9 Elm Rd", "state": "PA", "postal_code": "17601"}, background=True); raise SystemExit("should be limited")
except usps.RateLimited: pass
usps.lookup({"line1": "9 Elm Rd", "state": "PA", "postal_code": "17601"})  # foreground still allowed (7 of 8)
r = c.post("/api/parse-address", data={"text": "22 Harbor View Dr, Baltimore, MD 21230"}).json()  # 8 of 8
r = c.post("/api/parse-address", data={"text": "1907 Orchard Ln, Lancaster, PA 17601"}).json()     # cached: no call needed
with get_db() as db: db.execute("DELETE FROM usps_cache")
r = c.post("/api/parse-address", data={"text": "1 Other St, Lancaster, PA 17601"}).json()
assert r["usps"]["status"] == "busy", r["usps"]
print("rate limit OK:", r["usps"]["message"])

# 5. Full chain: misread street fixed from local Census data, then confirmed by USPS
usps.limiter.calls.clear()
with get_db() as db:
    db.execute("INSERT INTO streets(zip, name, norm, lo, hi, state) VALUES ('17601','Orchard Ln','ORCHARD LN',1900,1999,'PA'), ('17601','Orchard Rd','ORCHARD RD',1,99,'PA')")
r = c.post("/api/parse-address", data={"text": "TONY RUSSO\n1907 ORCHNRD LN\nLANCASTER PA 17601"}).json()
print("chain:", r["street_check"]["status"], "->", r["line1"], r["postal_code"], r["usps"]["status"])
assert (r["street_check"]["status"], r["line1"], r["postal_code"], r["usps"]["status"]) == ("corrected", "1907 Orchard Ln", "17601-4123", "Y")
assert any("Street corrected" in n["text"] for n in r["notes"])
# 6. Stopping: per address, the whole waiting list, and turning automatic checks off
c.post("/addresses/1/edit", data={"line1": "1907 Orchard Ln", "city": "Lancaster", "state": "PA", "postal_code": "17601"})
assert "Cancel</button>" in c.get("/households/1").text
r = c.post("/addresses/1/usps", data={"action": "cancel"})
assert "off the waiting list" in r.text
with get_db() as db:
    assert db.execute("SELECT usps_queued FROM addresses WHERE id=1").fetchone()[0] == 0
    usps.queue_all(db); n = db.execute("SELECT COUNT(*) FROM addresses WHERE usps_queued=1").fetchone()[0]
assert n and "Stop checking" in c.get("/settings").text
r = c.post("/settings/usps/stop"); assert f"{n} address" in r.text and "taken off the waiting list" in r.text, r.text[:200]
assert usps.queued_count() == 0 and "Stop checking" not in c.get("/settings").text
r = c.post("/settings/usps/auto", data={"on": "0"}); assert "Automatic verification is off" in r.text and "Turn on" in r.text
c.post("/addresses/1/edit", data={"line1": "1907 Orchard Lane", "city": "Lancaster", "state": "PA", "postal_code": "17601"})
assert usps.queued_count() == 0                       # not queued while automatic checks are off
assert "Verify address" in c.get("/households/1").text
c.post("/settings/usps/auto", data={"on": "1"})
c.post("/addresses/1/edit", data={"line1": "1907 Orchard Ln", "city": "Lancaster", "state": "PA", "postal_code": "17601"})
assert usps.queued_count() == 1
# With automatic checks off, an address USPS was too busy for still waits its turn, and turning
# checks off leaves what's already waiting alone
c.post("/settings/usps/auto", data={"on": "0"})
assert usps.queued_count() == 1
c.post("/addresses/1/edit", data={"line1": "1907 Orchard Ln", "city": "Lancaster", "state": "PA", "postal_code": "17601", "usps_pending": "1"})
c.post("/households/new", data={"name": "Busy, Test", "line1": "9 Elm Rd", "city": "Lancaster", "state": "PA", "postal_code": "17601", "usps_pending": "1"})
c.post("/households/new", data={"name": "Plain, Test", "line1": "22 Harbor View Dr", "city": "Baltimore", "state": "MD", "postal_code": "21230"})
with get_db() as db:
    q = [r[0] for r in db.execute("SELECT line1 FROM addresses WHERE usps_queued=1 ORDER BY id")]
assert q == ["1907 Orchard Ln", "9 Elm Rd"], q
c.post("/settings/usps/auto", data={"on": "1"})
print("stop and auto toggle OK")
# 7. ZIP+4 is left off printed labels and lists unless turned on, and the choice is remembered
with get_db() as db:
    gid = db.execute("INSERT INTO groups(name) VALUES ('Cards')").lastrowid
    db.execute("INSERT INTO group_members VALUES (?, 1)", (gid,))
    db.execute("UPDATE addresses SET postal_code='17601-4123', is_current=1 WHERE id=1")
lab = c.get(f"/groups/{gid}/labels").text
assert "PA 17601<" in lab and "17601-4123" not in lab and "Show ZIP+4" in lab
assert "17601-4123" in c.get(f"/groups/{gid}/labels?zip4=0&zip4=1").text
assert "17601-4123" in c.get(f"/groups/{gid}/print").text        # remembered
assert "17601-4123" not in c.get(f"/groups/{gid}/print?zip4=0").text
assert "17601-4123" in c.get(f"/groups/{gid}/export.csv").text    # the spreadsheet keeps everything
print("ZIP+4 printing option OK")
print("ADDRESS VERIFICATION TESTS PASS")
