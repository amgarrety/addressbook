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

# Fake Census server: ZIP-to-county table, TIGER listing, and county files
import httpx
york = io.BytesIO()
with zipfile.ZipFile(york, "w") as zf:
    zf.writestr("tl_2026_42133_addrfeat.dbf", write_dbf([
        dict(FULLNAME="Market St", LFROMHN="1", LTOHN="999", ZIPL="17401"),
        dict(FULLNAME="Ridge Ave", LFROMHN="1", LTOHN="9", ZIPL="17356")]))
york_zip = york.getvalue()
ZIP_INDEX = "OID_ZCTA5_20|GEOID_ZCTA5_20|NAMELSAD_ZCTA5_20|AREALAND_ZCTA5_20|AREAWATER_ZCTA5_20|MTFCC_ZCTA5_20|CLASSFP_ZCTA5_20|FUNCSTAT_ZCTA5_20|OID_COUNTY_20|GEOID_COUNTY_20|NAMELSAD_COUNTY_20\n" + "\n".join([
    "|||||||1|42071|Lancaster County",                       # county-only rows have no ZCTA
    "1|17601|ZCTA5 17601|1|0|G6350|B5|S|1|42071|Lancaster County",
    "2|17602|ZCTA5 17602|1|0|G6350|B5|S|1|42071|Lancaster County",
    "3|17603|ZCTA5 17603|1|0|G6350|B5|S|1|42071|Lancaster County",
    "4|17356|ZCTA5 17356|1|0|G6350|B5|S|1|42071|Lancaster County",
    "5|17356|ZCTA5 17356|1|0|G6350|B5|S|2|42133|York County",   # a ZIP in two counties
    "6|17401|ZCTA5 17401|1|0|G6350|B5|S|2|42133|York County"])
REJECT = '<html><head><title>Request Rejected</title></head><body>The requested URL was rejected. Your support ID is: 123</body></html>'
hits = {}
mode = {"reject": False}
def census(req):
    u = str(req.url); hits[u] = hits.get(u, 0) + 1
    if mode["reject"] and u.endswith(".zip"):
        return httpx.Response(200, text=REJECT, headers={"content-type": "text/html; charset=utf-8"})
    if u == streets.ZIP_INDEX_URL: return httpx.Response(200, text=ZIP_INDEX)
    if u == streets.TIGER_ROOT: return httpx.Response(200, text='<a href="TIGER2025/">x</a><a href="TIGER2026/">x</a>')
    if u.endswith("TIGER2026/ADDRFEAT/") and req.method == "HEAD": return httpx.Response(200)
    if u.endswith("tl_2026_42071_addrfeat.zip"): return httpx.Response(200, content=county_zip)
    if u.endswith("tl_2026_42133_addrfeat.zip"): return httpx.Response(200, content=york_zip)
    return httpx.Response(404)
streets._client = lambda: httpx.Client(transport=httpx.MockTransport(census))
init_db()

# Blocked by the Census firewall: nothing stored, scan reports 'unavailable', no long waits
mode["reject"] = True
r = streets.correct("1907 Orchnrd Ln", "17601")
assert r["status"] == "unavailable", r
assert streets.stored_counties() == 0
mode["reject"] = False

def count(suffix): return sum(v for k, v in hits.items() if k.endswith(suffix))
r = streets.correct("1907 Orchnrd Ln", "17601")
assert (r["status"], r["line1"]) == ("corrected", "1907 Orchard Ln"), r
assert count("tl_2026_42071_addrfeat.zip") == 2 and count("zcta520_county20_natl.txt") == 1  # 1 rejected + 1 ok
with get_db() as db:
    row = db.execute("SELECT * FROM streets WHERE zip='17601' AND norm='ORCHARD LN'").fetchone()
    assert (row["lo"], row["hi"]) == (1900, 1999), dict(row)
before = dict(hits)
streets.correct("1907 Orchard Lane", "17601"); streets.correct("12 Marletta Avenue", "17603")
assert hits == before, "same county: no more downloads"
print("on-demand fetch, firewall rejection and caching OK")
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
 ("10 Markt St", "17401", "corrected", "10 Market St"),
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


# A ZIP in two counties fetches both; the year lookup is cached
assert count("tl_2026_42133_addrfeat.zip") == 1 and count("/geo/tiger/") == 1, hits
print("multi-county ZIP and cached year OK")

# A county the ZIP table names but Census no longer publishes (Connecticut) is remembered, not retried
ZIP_INDEX2 = ZIP_INDEX + "\n7|06375|ZCTA5 06375|1|0|G6350|B5|S|3|09011|New London County"
with get_db() as db: db.execute("DELETE FROM meta WHERE key='zip_index_loaded'")
ZIP_INDEX = ZIP_INDEX2
assert streets.correct("5 Main St", "06375")["status"] == "no-data"
n = count("tl_2026_09011_addrfeat.zip")
assert streets.correct("5 Main St", "06375")["status"] == "no-data" and count("tl_2026_09011_addrfeat.zip") == n == 1
print("missing county remembered OK")
