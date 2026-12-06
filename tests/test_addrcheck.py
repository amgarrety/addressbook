"""Saved addresses get a street check in the background; suggestions can be used or dismissed."""
import os, shutil, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
D = "/tmp/people-addrcheck-test"; shutil.rmtree(D, ignore_errors=True); os.makedirs(D)
os.environ.update(DATA_DIR=D, COOKIE_SECURE="0", INITIAL_USERNAME="t", INITIAL_PASSWORD="tttttttttt")
import httpx
from fastapi.testclient import TestClient
from app import addrcheck, main, streets
from app.db import get_db
streets._client = lambda: httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
with get_db() as db:
    db.executemany("INSERT INTO streets(zip, name, norm, lo, hi, state) VALUES (?,?,?,?,?,'PA')", [
        ("17403", "Maple Ave", "MAPLE AVE", 1, 999), ("17403", "Maple St", "MAPLE ST", 1, 99),
        ("17403", "Market St", "MARKET ST", 1, 2999), ("17403", "Oak Ln", "OAK LN", 1, 99)])
c = TestClient(main.app)
c.post("/login", data={"username": "t", "password": "tttttttttt"})
def add(name, line1, z="17403"):
    c.post("/households/new", data={"name": name, "line1": line1, "city": "York", "state": "PA", "postal_code": z})
add("Typo", "418 Mapel Ave"); add("Fine", "418 Maple Ave"); add("Unit", "12 Markt St Apt 3")
add("Nowhere", "5 Zzyzx Blvd"); add("Vague", "7 Maple"); add("Far", "1 Main St", "90210")
with get_db() as db: assert db.execute("SELECT COUNT(*) FROM addresses WHERE street_queued=1").fetchone()[0] == 6
with get_db() as db: ids = [r[0] for r in db.execute("SELECT id FROM addresses WHERE street_queued=1")]
for aid in ids:
    addrcheck.check_one(aid)
with get_db() as db:
    got = {r["line1"]: (r["street_status"], r["street_suggestion"]) for r in db.execute("SELECT * FROM addresses")}
for k, v in got.items(): print(f"  {k:20} {v}")
assert got["418 Mapel Ave"] == ("corrected", '["418 Maple Ave"]')
assert got["418 Maple Ave"] == ("match", None)
assert got["12 Markt St Apt 3"] == ("corrected", '["12 Market St Apt 3"]')  # unit kept
assert got["5 Zzyzx Blvd"] == ("unknown", None)
assert got["7 Maple"][0] == "unsure" and "7 Maple Ave" in got["7 Maple"][1]
assert got["1 Main St"] == (None, None)  # Census unreachable: left queued for a later try
with get_db() as db: assert db.execute("SELECT street_queued FROM addresses WHERE line1='1 Main St'").fetchone()[0] == 1
home = c.get("/").text
assert "Street name may be misspelled" in home and "Street not found in that ZIP" in home
page = c.get("/households/1").text
assert "Did you mean" in page and "418 Maple Ave" in page
r = c.post("/addresses/1/street", data={"action": "use", "line1": "418 Maple Ave"})
assert "Street changed to 418 Maple Ave" in r.text
r = c.post("/addresses/1/street", data={"action": "use", "line1": "999 Evil Rd"})  # not an offered option
with get_db() as db: assert db.execute("SELECT line1 FROM addresses WHERE id=1").fetchone()[0] == "418 Maple Ave"
c.post("/addresses/4/street", data={"action": "keep"})
assert "isn't in the Census street list" not in c.get("/households/4").text
# Editing re-queues the check
c.post("/addresses/2/edit", data={"line1": "418 Mapple Ave", "city": "York", "state": "PA", "postal_code": "17403"})
assert addrcheck.check_one(2) == "corrected"
# Deleting a household takes a plain POST (the browser asks for confirmation)
r = c.post("/households/6/delete"); assert "Deleted Far" in r.text
print("ADDRESS CHECK TESTS PASS")
