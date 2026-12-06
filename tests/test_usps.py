"""USPS flow against a fake USPS server: scan pipeline, saved-address checks, accept/keep, rate limit."""
import asyncio, json, os, shutil, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
D = "/tmp/people-usps-test"; shutil.rmtree(D, ignore_errors=True); os.makedirs(D)
os.environ.update(DATA_DIR=D, COOKIE_SECURE="0", INITIAL_USERNAME="t", INITIAL_PASSWORD="tttttttttt",
                  USPS_CLIENT_ID="id", USPS_CLIENT_SECRET="secret", USPS_HOURLY_LIMIT="8")
import httpx
from fastapi.testclient import TestClient
from app import usps, main
from app.db import get_db

calls = {"token": 0, "address": 0}
KNOWN = {  # what the fake USPS knows, keyed by upper-case street + ZIP5
  ("1907 ORCHARD LN", "17601"): {"streetAddress": "1907 ORCHARD LN", "city": "LANCASTER", "state": "PA", "ZIPCode": "17601", "ZIPPlus4": "4123", "DPV": "Y"},
  ("9 ELM RD", "17601"): {"streetAddress": "9 ELM RD", "city": "LANCASTER", "state": "PA", "ZIPCode": "17601", "ZIPPlus4": "2201", "DPV": "N"},
  ("22 HARBOR VIEW DR", "21230"): {"streetAddress": "22 HARBOR VIEW DR", "city": "BALTIMORE", "state": "MD", "ZIPCode": "21230", "ZIPPlus4": "5100", "DPV": "D"},
}
def handler(req):
    if req.url.path == "/oauth2/v3/token":
        calls["token"] += 1
        body = json.loads(req.content)
        assert body["grant_type"] == "client_credentials" and body["client_id"] == "id"
        return httpx.Response(200, json={"access_token": "tok", "expires_in": 28800})
    if req.url.path == "/addresses/v3/address":
        calls["address"] += 1
        assert req.headers["authorization"] == "Bearer tok"
        q = req.url.params
        hit = KNOWN.get((q["streetAddress"].upper(), q.get("ZIPCode", "")))
        if not hit: return httpx.Response(404, json={"error": {"message": "Address Not Found."}})
        a = {k: v for k, v in hit.items() if k != "DPV"}
        return httpx.Response(200, json={"address": a, "additionalInfo": {"DPVConfirmation": hit["DPV"]}})
    return httpx.Response(500)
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
assert calls["token"] == 1
n_before = calls["address"]
c.post("/api/parse-address", data={"text": "Tony Russo\n1907 Orchard Ln\nLancaster PA 17601"})
assert calls["address"] == n_before, "second identical lookup should come from the cache"
print("paste OK: standardized, ZIP+4 added, token reused, cache hit")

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
assert st == {"1907 orchard ln": ("Y", True), "9 Elm Rd": ("N", False), "22 Harbor View Dr": ("D", True), "1 Fake St": ("none", False)}
home = c.get("/").text
assert "Addresses to review" in home and home.count('class="row-sub">USPS') >= 3
page = c.get("/households/1").text
assert "USPS writes it as" in page and "17601-4123" in page
c.post("/addresses/1/usps", data={"action": "accept"})
with get_db() as db: a = dict(db.execute("SELECT * FROM addresses WHERE id=1").fetchone())
assert (a["line1"], a["city"], a["state"], a["postal_code"], a["usps_suggestion"]) == ("1907 Orchard Ln", "Lancaster", "PA", "17601-4123", None), a
assert "USPS confirmed" in c.get("/households/1").text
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
assert "off the USPS waiting list" in r.text
with get_db() as db:
    assert db.execute("SELECT usps_queued FROM addresses WHERE id=1").fetchone()[0] == 0
    usps.queue_all(db); n = db.execute("SELECT COUNT(*) FROM addresses WHERE usps_queued=1").fetchone()[0]
assert n and "Stop checking" in c.get("/settings").text
r = c.post("/settings/usps/stop"); assert f"{n} address" in r.text and "taken off the waiting list" in r.text, r.text[:200]
assert usps.queued_count() == 0 and "Stop checking" not in c.get("/settings").text
r = c.post("/settings/usps/auto", data={"on": "0"}); assert "Automatic USPS checks are off" in r.text and "Turn on" in r.text
c.post("/addresses/1/edit", data={"line1": "1907 Orchard Lane", "city": "Lancaster", "state": "PA", "postal_code": "17601"})
assert usps.queued_count() == 0                       # not queued while automatic checks are off
assert "Check with USPS" in c.get("/households/1").text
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
print("USPS TESTS PASS")
