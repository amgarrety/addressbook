"""Street correction against a fake TIGER county file (built here as a real .dbf inside a .zip)."""
import io, os, struct, sys, zipfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DATA_DIR"] = "/tmp/people-streets-test"
import shutil; shutil.rmtree(os.environ["DATA_DIR"], ignore_errors=True); os.makedirs(os.environ["DATA_DIR"])
from app.db import init_db, get_db
from app import streets

FIELDS = [("TLID", 10), ("FULLNAME", 100), ("LFROMHN", 12), ("LTOHN", 12), ("RFROMHN", 12), ("RTOHN", 12),
          ("ZIPL", 5), ("ZIPR", 5)]

def write_dbf(records):
    rec_len = 1 + sum(l for _, l in FIELDS)
    header_len = 32 + 32 * len(FIELDS) + 1
    out = io.BytesIO()
    out.write(struct.pack("<BBBBIHH20x", 3, 126, 12, 5, len(records), header_len, rec_len))
    for name, length in FIELDS:
        out.write(struct.pack("<11sc4xBB14x", name.encode(), b"C", length, 0))
    out.write(b"\r")
    for r in records:
        out.write(b" " + b"".join(str(r.get(n, "")).ljust(l)[:l].encode("latin-1") for n, l in FIELDS))
    out.write(b"\x1a")
    return out.getvalue()

recs = [
  dict(FULLNAME="Orchard Ln", LFROMHN="1901", LTOHN="1999", RFROMHN="1900", RTOHN="1998", ZIPL="17601", ZIPR="17601"),
  dict(FULLNAME="Orchard Rd", LFROMHN="1", LTOHN="99", ZIPL="17601"),
  dict(FULLNAME="Oak St", RFROMHN="100", RTOHN="300", ZIPR="17601"),
  dict(FULLNAME="E King St", LFROMHN="1", LTOHN="899", ZIPL="17602", RFROMHN="2", RTOHN="898", ZIPR="17602"),
  dict(FULLNAME="Marietta Ave", LFROMHN="1", LTOHN="1999", ZIPL="17603"),
  dict(FULLNAME="Columbia Ave", LFROMHN="1", LTOHN="2999", ZIPL="17603"),
  dict(FULLNAME="N Duke St", LFROMHN="1", LTOHN="600", ZIPL="17602"),
  dict(FULLNAME="Ridge Rd", LFROMHN="1", LTOHN="99", ZIPL="17356"),
  dict(FULLNAME="Ridgeview Dr", LFROMHN="1", LTOHN="99", ZIPL="17356"),
  dict(FULLNAME="Ridge Ave", LFROMHN="1", LTOHN="9", ZIPL="17356", RFROMHN="X12", RTOHN="", ZIPR=""),
]
z = io.BytesIO()
with zipfile.ZipFile(z, "w") as zf:
    zf.writestr("tl_2026_42071_addrfeat.dbf", write_dbf(recs)); zf.writestr("tl_2026_42071_addrfeat.shp", b"")
county_zip = z.getvalue()

# Fake Census server for load_state()
import httpx
def handler(req):
    u = str(req.url)
    if u == streets.TIGER_ROOT: return httpx.Response(200, text='<a href="TIGER2025/">x</a><a href="TIGER2026/">x</a>')
    if u.endswith("TIGER2026/ADDRFEAT/") and req.method == "HEAD": return httpx.Response(200)
    if u.endswith("TIGER2026/ADDRFEAT/"): return httpx.Response(200, text='<a href="tl_2026_42071_addrfeat.zip">a</a> <a href="tl_2026_24005_addrfeat.zip">md</a>')
    if u.endswith("tl_2026_42071_addrfeat.zip"): return httpx.Response(200, content=county_zip)
    return httpx.Response(404)
init_db()
res = streets.load_state("PA", client=httpx.Client(transport=httpx.MockTransport(handler)))
print("loaded:", res)
assert res == {"state": "PA", "year": 2026, "counties": 1, "streets": 10}, res
with get_db() as db:
    r = db.execute("SELECT * FROM streets WHERE zip='17601' AND norm='ORCHARD LN'").fetchone()
    assert (r["lo"], r["hi"]) == (1900, 1999), dict(r)

CASES = [
 ("1907 Orchnrd Ln", "17601", "corrected", "1907 Orchard Ln"),
 ("1907 Orchard Lane", "17601", "match", "1907 Orchard Ln"),
 ("1907 ORCHARD LN", "17601", "match", "1907 Orchard Ln"),
 ("45 East Klng St", "17602", "corrected", "45 E King St"),
 ("12 Marletta Avenue", "17603", "corrected", "12 Marietta Ave"),
 ("12 Maretta Ave", "17603", "corrected", "12 Marietta Ave"),
 ("3 Rldge Rd", "17356", "corrected", "3 Ridge Rd"),
 ("3 Ridge", "17356", "unsure", None),
 ("99 Zzyzx Blvd", "17601", "unknown", None),
 ("1907 Orchard Ln", "90210", "no-data", None),
 ("PO Box 512", "17601", "skip", None),
]
bad = 0
for line1, zp, want_status, want_line in CASES:
    r = streets.correct(line1, zp)
    ok = r["status"] == want_status and (want_line is None or r.get("line1") == want_line)
    bad += not ok
    print("PASS" if ok else "FAIL", f"{line1!r:24} -> {r['status']:9} {r.get('line1', '')!r:22} {[s['line1'] for s in r.get('suggestions', [])] if not ok or want_status == 'unsure' else ''}")
assert bad == 0
print(f"{len(CASES)} street cases pass")

# A filter page served with status 200 instead of the file: retried, then reported clearly
streets.time.sleep = lambda s: None
calls = {"n": 0}
REJECT = '<html><head><title>Request Rejected</title></head><body>The requested URL was rejected. Your support ID is: 123</body></html>'
def flaky(req):
    u = str(req.url)
    if u.endswith("tl_2026_42071_addrfeat.zip"):
        calls["n"] += 1
        if calls["n"] < 3: return httpx.Response(200, text=REJECT, headers={"content-type": "text/html"})
        return httpx.Response(200, content=county_zip)
    return handler(req)
r = streets.load_state("PA", client=httpx.Client(transport=httpx.MockTransport(flaky)))
assert r["streets"] == 10 and calls["n"] == 3, (r, calls)
def always_reject(req):
    if str(req.url).endswith(".zip"): return httpx.Response(200, text=REJECT, headers={"content-type": "text/html"})
    return handler(req)
try:
    streets.load_state("PA", client=httpx.Client(transport=httpx.MockTransport(always_reject))); raise SystemExit("should fail")
except streets.CensusError as e:
    print("reported:", e)
    assert "tl_2026_42071_addrfeat.zip" in str(e) and "Request Rejected" in str(e) and "HTTP 200, text/html" in str(e)
print("retry and error reporting OK")

# Resume: a two-county state where the second county is blocked, then the block lifts
z2 = io.BytesIO()
with zipfile.ZipFile(z2, "w") as zf:
    zf.writestr("tl_2026_42133_addrfeat.dbf", write_dbf([dict(FULLNAME="Market St", LFROMHN="1", LTOHN="999", ZIPL="17401")]))
york_zip = z2.getvalue()
blocked = {"on": True, "york_hits": 0, "lanc_hits": 0}
def two_counties(req):
    u = str(req.url)
    if u.endswith("TIGER2026/ADDRFEAT/") and req.method == "GET":
        return httpx.Response(200, text='tl_2026_42071_addrfeat.zip tl_2026_42133_addrfeat.zip')
    if u.endswith("tl_2026_42133_addrfeat.zip"):
        blocked["york_hits"] += 1
        return httpx.Response(200, text=REJECT, headers={"content-type": "text/html"}) if blocked["on"] else httpx.Response(200, content=york_zip)
    if u.endswith("tl_2026_42071_addrfeat.zip"):
        blocked["lanc_hits"] += 1
    return handler(req)
with get_db() as db:  # start from nothing for PA
    db.execute("DELETE FROM streets WHERE state='PA'"); db.execute("DELETE FROM street_counties"); db.execute("DELETE FROM street_states")
msgs = []
try:
    streets.load_state("PA", client=httpx.Client(transport=httpx.MockTransport(two_counties)), progress=msgs.append); raise SystemExit("should fail")
except streets.CensusError as e:
    assert "Counties already downloaded are kept" in str(e)
assert any("asked us to slow down" in m for m in msgs), msgs
with get_db() as db:
    st = db.execute("SELECT counties, total, streets FROM street_states WHERE state='PA'").fetchone()
assert tuple(st) == (1, 2, 10), tuple(st)
blocked["on"] = False; lancaster_before = blocked["lanc_hits"]
r = streets.load_state("PA", client=httpx.Client(transport=httpx.MockTransport(two_counties)))
assert r["streets"] == 11 and blocked["lanc_hits"] == lancaster_before, ("resume should not refetch county 1", r, blocked)
with get_db() as db:
    assert tuple(db.execute("SELECT counties, total FROM street_states WHERE state='PA'").fetchone()) == (2, 2)
assert streets.correct("10 Markt St", "17401")["line1"] == "10 Market St"
# Downloading a complete state again refreshes it from the start
r = streets.load_state("PA", client=httpx.Client(transport=httpx.MockTransport(two_counties)))
assert r["streets"] == 11 and blocked["lanc_hits"] == lancaster_before + 1, blocked
print("resume and refresh OK")
