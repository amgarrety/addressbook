"""Street-name correction from Census TIGER/Line address ranges, kept on this server.

Loading: the first time a scan needs a ZIP, look up its county in the Census ZIP-to-county table
(downloaded once), download that county's ADDRFEAT file, and keep only street name, ZIP and
house-number range. Later scans in that county use the stored list. Nothing about your contacts
is sent out: the server downloads public files named by county, never an address.

Matching: given a misread street line and a ZIP, compare it with the real streets in that ZIP,
allowing for common OCR and handwriting confusions.
"""
import io
import logging
import re
import struct
import threading
import zipfile
from datetime import datetime
from difflib import SequenceMatcher

import httpx

from .db import get_db, meta_get, meta_set

log = logging.getLogger("people.streets")
TIGER_ROOT = "https://www2.census.gov/geo/tiger/"

STATE_FIPS = {
    "AL": "01", "AK": "02", "AZ": "04", "AR": "05", "CA": "06", "CO": "08", "CT": "09", "DE": "10", "DC": "11",
    "FL": "12", "GA": "13", "HI": "15", "ID": "16", "IL": "17", "IN": "18", "IA": "19", "KS": "20", "KY": "21",
    "LA": "22", "ME": "23", "MD": "24", "MA": "25", "MI": "26", "MN": "27", "MS": "28", "MO": "29", "MT": "30",
    "NE": "31", "NV": "32", "NH": "33", "NJ": "34", "NM": "35", "NY": "36", "NC": "37", "ND": "38", "OH": "39",
    "OK": "40", "OR": "41", "PA": "42", "RI": "44", "SC": "45", "SD": "46", "TN": "47", "TX": "48", "UT": "49",
    "VT": "50", "VA": "51", "WA": "53", "WV": "54", "WI": "55", "WY": "56", "PR": "72",
}

# USPS Publication 28 standard abbreviations for the words people most often write out.
SUFFIX = {
    "STREET": "ST", "STR": "ST", "ROAD": "RD", "AVENUE": "AVE", "AV": "AVE", "AVN": "AVE", "LANE": "LN",
    "DRIVE": "DR", "DRV": "DR", "COURT": "CT", "CIRCLE": "CIR", "CIRC": "CIR", "BOULEVARD": "BLVD", "BOUL": "BLVD",
    "PLACE": "PL", "TERRACE": "TER", "TERR": "TER", "PARKWAY": "PKWY", "PKY": "PKWY", "HIGHWAY": "HWY",
    "TRAIL": "TRL", "TR": "TRL", "SQUARE": "SQ", "PIKE": "PIKE", "ALLEY": "ALY", "WAY": "WAY", "RUN": "RUN",
    "CROSSING": "XING", "HOLLOW": "HOLW", "HEIGHTS": "HTS", "MOUNT": "MT", "MOUNTAIN": "MTN", "RIDGE": "RDG",
    "POINT": "PT", "VIEW": "VW", "VILLAGE": "VLG", "VALLEY": "VLY", "SPRINGS": "SPGS", "SPRING": "SPG",
    "MEADOWS": "MDWS", "MEADOW": "MDW", "CREEK": "CRK", "GROVE": "GRV", "HILL": "HL", "HILLS": "HLS",
    "LOOP": "LOOP", "PATH": "PATH", "ROW": "ROW", "WALK": "WALK", "EXTENSION": "EXT", "EXPRESSWAY": "EXPY",
    "FREEWAY": "FWY", "TURNPIKE": "TPKE", "ESTATES": "ESTS", "GARDENS": "GDNS", "GARDEN": "GDN", "PLAZA": "PLZ",
    "COVE": "CV", "BRANCH": "BR", "BRIDGE": "BRG", "BROOK": "BRK", "CENTER": "CTR", "CENTRE": "CTR",
    "FOREST": "FRST", "GLEN": "GLN", "HARBOR": "HBR", "ISLAND": "IS", "JUNCTION": "JCT", "KNOLL": "KNL",
    "LAKE": "LK", "LANDING": "LNDG", "MANOR": "MNR", "MILL": "ML", "ORCHARD": "ORCH", "PARK": "PARK",
    "PASS": "PASS", "PINES": "PNES", "PLAINS": "PLNS", "PRAIRIE": "PR", "RANCH": "RNCH", "SHORE": "SHR",
    "STATION": "STA", "SUMMIT": "SMT", "TRACE": "TRCE", "TUNNEL": "TUNL", "UNION": "UN", "VISTA": "VIS",
    "WOODS": "WDS", "WELLS": "WLS",
}
DIRECTION = {"NORTH": "N", "SOUTH": "S", "EAST": "E", "WEST": "W",
             "NORTHEAST": "NE", "NORTHWEST": "NW", "SOUTHEAST": "SE", "SOUTHWEST": "SW"}
# Only the last word of a street is treated as a suffix ("Orchard Ln" keeps ORCHARD as a name).

# Characters that OCR and handwriting mix up. Both sides are folded to the same symbol before comparing.
CONFUSE = [("RN", "M"), ("CL", "D"), ("VV", "W"), ("0", "O"), ("Q", "O"), ("1", "I"), ("L", "I"),
           ("|", "I"), ("5", "S"), ("8", "B"), ("6", "G"), ("2", "Z"), ("U", "V"), ("H", "N")]


def normalize(street: str) -> str:
    s = re.sub(r"[^A-Za-z0-9 ]", " ", street.upper())
    words = s.split()
    if not words:
        return ""
    words = [DIRECTION.get(w, w) for w in words]
    if len(words) > 1:
        words[-1] = SUFFIX.get(words[-1], words[-1])
        if words[-1] in DIRECTION.values() and len(words) > 2:  # "Main Street North"
            words[-2] = SUFFIX.get(words[-2], words[-2])
    return " ".join(words)


def fold(s: str) -> str:
    for a, b in CONFUSE:
        s = s.replace(a, b)
    return s.replace(" ", "")


def similarity(a: str, b: str) -> float:
    plain = SequenceMatcher(None, a, b).ratio()
    folded = SequenceMatcher(None, fold(a), fold(b)).ratio()
    return max(plain, folded * 0.97)  # a folded match counts slightly less than a literal one


def split_number(line1: str):
    m = re.match(r"^\s*(\d+)([A-Za-z]?)(?:\s*-\s*\d+)?\s+(.+)$", line1 or "")
    if not m:
        return None, None, ""
    unit = re.search(r"[\s,]+((apt|apartment|unit|ste|suite|fl|floor|lot|rm|room)\b.*|#\s*\w+.*)$", m.group(3), flags=re.I)
    street = m.group(3)[:unit.start()] if unit else m.group(3)
    return int(m.group(1)), street, (" " + unit.group(1).strip()) if unit else ""


def correct(line1: str, postal_code: str, fetch: bool = True) -> dict:
    """Match the street part of line1 against the real streets in that ZIP.

    status: 'match' (already a known street), 'corrected' (one clear better spelling),
    'unsure' (several close candidates; see suggestions), 'unknown' (nothing close),
    'no-data' (no streets known for this ZIP), 'unavailable' (couldn't fetch them just now),
    'skip' (no house number + street to check). The first check in a county fetches its street list.
    """
    zip5 = (postal_code or "")[:5]
    number, street, unit = split_number(line1)
    if not street or not re.fullmatch(r"\d{5}", zip5):
        return {"status": "skip"}
    status = ensure_zip(zip5) if fetch else "ready"
    with get_db() as db:
        rows = db.execute("SELECT name, norm, lo, hi FROM streets WHERE zip = ?", (zip5,)).fetchall()
    if not rows:
        return {"status": "unavailable" if status == "unavailable" else "no-data"}
    target = normalize(street)
    scored = []
    for r in rows:
        score = similarity(target, r["norm"])
        if number is not None and r["lo"] is not None and r["lo"] <= number <= r["hi"]:
            score += 0.03  # the house number falls in this street's range
        scored.append((round(min(score, 1.0), 3), r))
    scored.sort(key=lambda x: -x[0])
    best_score, best = scored[0]
    runner_up = scored[1][0] if len(scored) > 1 else 0.0
    nice = lambda r: (f"{number} {pretty(r['name'])}" if number is not None else pretty(r["name"])) + unit
    suggestions = [{"line1": nice(r), "score": s} for s, r in scored[:3] if s >= 0.6]
    in_range = number is not None and best["lo"] is not None and best["lo"] <= number <= best["hi"]
    out = {"original": line1, "suggestions": suggestions, "in_range": in_range}
    if best["norm"] == target:
        return {**out, "status": "match", "line1": nice(best)}
    if best_score >= 0.78 and best_score - runner_up >= 0.08:
        return {**out, "status": "corrected", "line1": nice(best)}
    if best_score >= 0.6:
        return {**out, "status": "unsure"}
    return {**out, "status": "unknown"}


def pretty(name: str) -> str:
    """TIGER names are mixed case already; tidy anything that came in all caps."""
    from .addrparse import nice_case
    return nice_case(name) if name.isupper() else name


# ---------- loading, one county at a time, when a scan needs it ----------

ZIP_INDEX_URL = ("https://www2.census.gov/geo/docs/maps-data/data/rel2020/zcta520/"
                 "tab20_zcta520_county20_natl.txt")   # ZIP (ZCTA) to county, ~6.5 MB, fetched once
FIPS_STATE = {v: k for k, v in STATE_FIPS.items()}
_fetch_lock = threading.Lock()


class CensusError(RuntimeError):
    pass


class MissingCounty(CensusError):
    """The county file doesn't exist, e.g. Connecticut, whose counties were replaced by planning
    regions after the 2020 ZIP-to-county table was made."""


def read_dbf(data: bytes, fields: tuple[str, ...]):
    """Minimal dBase III reader: yields dicts with just the requested character fields."""
    n_records, header_len, record_len = struct.unpack("<IHH", data[4:12])
    layout, offset, pos = {}, 1, 32
    while data[pos] != 0x0D:
        name = data[pos:pos + 11].split(b"\x00")[0].decode("ascii")
        length = data[pos + 16]
        layout[name] = (offset, length)
        offset += length
        pos += 32
    want = [(f, *layout[f]) for f in fields if f in layout]
    for i in range(n_records):
        rec = data[header_len + i * record_len: header_len + (i + 1) * record_len]
        if not rec or rec[0:1] == b"*":  # deleted
            continue
        yield {f: rec[o:o + l].decode("latin-1").strip() for f, o, l in want}


def _house(n: str):
    return int(n) if n and n.isdigit() else None


def rows_from_addrfeat(zip_bytes: bytes):
    """(zip, name, lo, hi) for each side of each address range in one county file."""
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as z:
        dbf = next(n for n in z.namelist() if n.lower().endswith(".dbf"))
        data = z.read(dbf)
    for r in read_dbf(data, ("FULLNAME", "LFROMHN", "LTOHN", "RFROMHN", "RTOHN", "ZIPL", "ZIPR")):
        name = r.get("FULLNAME")
        if not name:
            continue
        for side in "LR":
            z5 = r.get(f"ZIP{side}")
            a, b = _house(r.get(f"{side}FROMHN")), _house(r.get(f"{side}TOHN"))
            if z5 and re.fullmatch(r"\d{5}", z5):
                nums = [n for n in (a, b) if n is not None]
                yield z5, name, (min(nums) if nums else None), (max(nums) if nums else None)


def _client() -> httpx.Client:
    return httpx.Client(timeout=60, follow_redirects=True, headers={
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) people-address-book/1.0 (self-hosted)",
        "Accept": "application/zip, text/plain, */*"})


def _describe(r: httpx.Response) -> str:
    ctype = r.headers.get("content-type", "unknown type")
    text = ""
    if "text/html" in ctype or r.content[:1] == b"<":
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r.text[:2000])).strip()[:160]
    return f"HTTP {r.status_code}, {ctype}, {len(r.content):,} bytes" + (f": {text}" if text else "")


def fetch_zip(client: httpx.Client, url: str) -> bytes:
    """One attempt. The Census firewall answers too-frequent requests with an HTML
    'Request Rejected' page and status 200, so check for the zip signature."""
    r = client.get(url)
    if r.status_code == 200 and r.content[:4] == b"PK\x03\x04":
        return r.content
    if r.status_code == 404:
        raise MissingCounty(f"{url.rsplit('/', 1)[-1]}: not published")
    raise CensusError(f"{url.rsplit('/', 1)[-1]}: {_describe(r)}")


def tiger_year(client: httpx.Client) -> int:
    """Newest TIGER release with address ranges; looked up at most once a month."""
    with get_db() as db:
        cached, checked = meta_get(db, "tiger_year"), meta_get(db, "tiger_year_checked")
    if cached and checked and (datetime.now() - datetime.fromisoformat(checked)).days < 30:
        return int(cached)
    html = client.get(TIGER_ROOT).text
    for y in sorted({int(y) for y in re.findall(r"TIGER(20\d\d)/", html)}, reverse=True):
        if client.head(f"{TIGER_ROOT}TIGER{y}/ADDRFEAT/").status_code == 200:
            with get_db() as db:
                meta_set(db, "tiger_year", str(y))
                meta_set(db, "tiger_year_checked", datetime.now().isoformat(timespec="seconds"))
            return y
    raise CensusError("No TIGER release with address ranges was found.")


def load_zip_index(client: httpx.Client):
    """ZIP-to-county table, downloaded once and kept."""
    with get_db() as db:
        if meta_get(db, "zip_index_loaded"):
            return
    r = client.get(ZIP_INDEX_URL)
    if r.status_code != 200 or "GEOID_ZCTA5_20" not in r.text[:2000]:
        raise CensusError(f"ZIP-to-county table: {_describe(r)}")
    lines = r.text.splitlines()
    head = lines[0].split("|")
    zi, ci = head.index("GEOID_ZCTA5_20"), head.index("GEOID_COUNTY_20")
    pairs = set()
    for line in lines[1:]:
        cols = line.split("|")
        if len(cols) > max(zi, ci) and re.fullmatch(r"\d{5}", cols[zi]) and re.fullmatch(r"\d{5}", cols[ci]):
            pairs.add((cols[zi], cols[ci]))
    with get_db() as db:
        db.execute("DELETE FROM zip_counties")
        db.executemany("INSERT OR IGNORE INTO zip_counties(zip, county) VALUES (?, ?)", sorted(pairs))
        meta_set(db, "zip_index_loaded", datetime.now().isoformat(timespec="seconds"))
    log.info("Loaded ZIP-to-county table: %d pairs", len(pairs))


def _store_county(county: str, year: int, rows: dict):
    state = FIPS_STATE.get(county[:2], county[:2])
    with get_db() as db:
        db.executemany(
            """INSERT INTO streets(zip, name, norm, lo, hi, state) VALUES (?,?,?,?,?,?)
               ON CONFLICT(zip, norm) DO UPDATE SET
                 lo = CASE WHEN excluded.lo IS NULL THEN streets.lo WHEN streets.lo IS NULL THEN excluded.lo
                           ELSE MIN(streets.lo, excluded.lo) END,
                 hi = CASE WHEN excluded.hi IS NULL THEN streets.hi WHEN streets.hi IS NULL THEN excluded.hi
                           ELSE MAX(streets.hi, excluded.hi) END""",
            [(z5, v[0], norm, v[1], v[2], state) for (z5, norm), v in rows.items()])
        db.execute("INSERT OR REPLACE INTO street_counties(file, state, year, loaded_at) VALUES (?,?,?,?)",
                   (county, state, year, datetime.now().isoformat(timespec="seconds")))


def ensure_zip(zip5: str, client: httpx.Client | None = None) -> str:
    """Make sure the streets for this ZIP are stored, fetching its county file(s) if needed.
    Returns 'ready', 'unknown-zip' (not a ZIP the Census maps to a county) or 'unavailable'."""
    with get_db() as db:
        if db.execute("SELECT 1 FROM streets WHERE zip = ? LIMIT 1", (zip5,)).fetchone():
            return "ready"
    own = client is None
    client = client or _client()
    try:
        with _fetch_lock:
            load_zip_index(client)
            with get_db() as db:
                counties = [r["county"] for r in db.execute(
                    "SELECT county FROM zip_counties WHERE zip = ? ORDER BY county", (zip5,))]
                done = {r["file"] for r in db.execute("SELECT file FROM street_counties")}
            if not counties:
                return "unknown-zip"
            year = tiger_year(client)
            for county in counties:
                if county in done:
                    continue
                rows: dict[tuple[str, str], list] = {}
                try:
                    data = fetch_zip(client, f"{TIGER_ROOT}TIGER{year}/ADDRFEAT/tl_{year}_{county}_addrfeat.zip")
                except MissingCounty as e:
                    log.info("No street list for county %s (%s); not asking again", county, e)
                    _store_county(county, year, {})
                    continue
                for z5, name, lo, hi in rows_from_addrfeat(data):
                    key = (z5, normalize(name))
                    cur = rows.get(key)
                    if cur is None:
                        rows[key] = [name, lo, hi]
                    else:
                        if lo is not None:
                            cur[1] = lo if cur[1] is None else min(cur[1], lo)
                        if hi is not None:
                            cur[2] = hi if cur[2] is None else max(cur[2], hi)
                _store_county(county, year, rows)
                log.info("Stored streets for county %s (ZIP %s): %d streets", county, zip5, len(rows))
        return "ready"
    except (CensusError, httpx.HTTPError, zipfile.BadZipFile, ValueError) as e:
        log.warning("Couldn't fetch streets for ZIP %s: %s", zip5, e)
        return "unavailable"
    finally:
        if own:
            client.close()


def stored_counties() -> int:
    with get_db() as db:
        return db.execute("SELECT COUNT(*) FROM street_counties").fetchone()[0]
