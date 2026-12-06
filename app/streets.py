"""Street-name correction from Census TIGER/Line address ranges, kept on this server.

Loading: for each state, download the county ADDRFEAT files, keep only street name, ZIP and
house-number range, and store one row per (ZIP, street). Nothing about your contacts is sent out;
the server only downloads public files.

Matching: given a misread street line and a ZIP, compare it with the real streets in that ZIP,
allowing for common OCR and handwriting confusions.
"""
import io
import logging
import re
import struct
import time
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
        return None, None
    return int(m.group(1)), m.group(3)


def correct(line1: str, postal_code: str) -> dict:
    """Match the street part of line1 against the real streets in that ZIP.

    status: 'match' (already a known street), 'corrected' (one clear better spelling),
    'unsure' (several close candidates; see suggestions), 'unknown' (nothing close),
    'no-data' (this ZIP's state isn't downloaded), 'skip' (no house number + street to check).
    """
    zip5 = (postal_code or "")[:5]
    number, street = split_number(line1)
    if not street or not re.fullmatch(r"\d{5}", zip5):
        return {"status": "skip"}
    with get_db() as db:
        rows = db.execute("SELECT name, norm, lo, hi FROM streets WHERE zip = ?", (zip5,)).fetchall()
    if not rows:
        return {"status": "no-data"}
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
    nice = lambda r: f"{number} {pretty(r['name'])}" if number is not None else pretty(r["name"])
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


# ---------- loading ----------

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


class CensusError(RuntimeError):
    pass


PAUSE_SECONDS = 6                 # between county downloads; the Census firewall blocked ~1 per second
BLOCK_WAITS = (120, 300, 900)     # after a rejection: wait 2, 5, then 15 minutes before giving up


def _rejection(r: httpx.Response) -> tuple[str, str]:
    ctype = r.headers.get("content-type", "unknown type")
    detail = f"HTTP {r.status_code}, {ctype}, {len(r.content):,} bytes"
    snippet = ""
    if "text" in ctype or "html" in ctype or r.content[:1] == b"<":
        text = re.sub(r"<[^>]+>", " ", r.text[:2000])
        snippet = re.sub(r"\s+", " ", text).strip()[:200]
    return detail, snippet


def fetch_zip(client: httpx.Client, url: str, progress=None, waits=BLOCK_WAITS) -> bytes:
    """Download a county file, checking it really is a zip. Census's firewall answers with an
    HTML "Request Rejected" page and status 200 when it decides we're going too fast, so the
    status code alone isn't enough. On a rejection, wait it out rather than hammering."""
    name = url.rsplit("/", 1)[-1]
    detail = snippet = ""
    for attempt, wait in enumerate((*waits, None), 1):
        try:
            r = client.get(url)
        except httpx.HTTPError as e:
            detail, snippet = f"network error: {e.__class__.__name__}", ""
        else:
            if r.status_code == 200 and r.content[:4] == b"PK\x03\x04":
                return r.content
            detail, snippet = _rejection(r)
        log.warning("Census download failed for %s (attempt %d): %s %s", name, attempt, detail, snippet)
        if wait is None:
            break
        if progress:
            progress(f"The Census site asked us to slow down. Waiting {wait // 60} minutes, then continuing "
                     f"(attempt {attempt + 1} of {len(waits) + 1}).")
        time.sleep(wait)
    raise CensusError(f"Census didn't send {name} ({detail})."
                      + (f" It said: “{snippet[:160]}”" if snippet else "")
                      + " Counties already downloaded are kept; download the state again later to continue.")


def latest_year(client: httpx.Client) -> int:
    html = client.get(TIGER_ROOT).text
    years = sorted({int(y) for y in re.findall(r"TIGER(20\d\d)/", html)}, reverse=True)
    for y in years:
        if client.head(f"{TIGER_ROOT}TIGER{y}/ADDRFEAT/").status_code == 200:
            return y
    raise RuntimeError("Couldn't find a TIGER release with address ranges.")


def _upsert_county(db, state: str, year: int, fname: str, rows: dict, done: int, total: int):
    """Merge one county into streets (widening number ranges) and record it as done, in one transaction."""
    db.executemany(
        """INSERT INTO streets(zip, name, norm, lo, hi, state) VALUES (?,?,?,?,?,?)
           ON CONFLICT(zip, norm) DO UPDATE SET
             lo = CASE WHEN excluded.lo IS NULL THEN streets.lo WHEN streets.lo IS NULL THEN excluded.lo
                       ELSE MIN(streets.lo, excluded.lo) END,
             hi = CASE WHEN excluded.hi IS NULL THEN streets.hi WHEN streets.hi IS NULL THEN excluded.hi
                       ELSE MAX(streets.hi, excluded.hi) END""",
        [(z5, v[0], norm, v[1], v[2], state) for (z5, norm), v in rows.items()])
    db.execute("INSERT OR REPLACE INTO street_counties(file, state, year, loaded_at) VALUES (?,?,?,?)",
               (fname, state, year, datetime.now().isoformat(timespec="seconds")))
    n = db.execute("SELECT COUNT(*) FROM streets WHERE state = ?", (state,)).fetchone()[0]
    db.execute("""INSERT INTO street_states(state, year, counties, total, streets, loaded_at) VALUES (?,?,?,?,?,?)
                  ON CONFLICT(state) DO UPDATE SET year=excluded.year, counties=excluded.counties,
                  total=excluded.total, streets=excluded.streets, loaded_at=excluded.loaded_at""",
               (state, year, done, total, n, datetime.now().isoformat(timespec="seconds")))
    return n


def load_state(state: str, client: httpx.Client | None = None, progress=None) -> dict:
    """Download a state's county files, one at a time and slowly. Each finished county is saved
    straight away, so an interrupted download picks up where it stopped. Downloading a state that
    is already complete starts it over (a refresh)."""
    state = state.upper()
    fips = STATE_FIPS[state]
    own = client is None
    client = client or httpx.Client(timeout=120, follow_redirects=True, headers={
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) people-address-book/1.0 (self-hosted)",
        "Accept": "application/zip, application/octet-stream, */*"})
    try:
        year = latest_year(client)
        base = f"{TIGER_ROOT}TIGER{year}/ADDRFEAT/"
        files = sorted(set(re.findall(rf"tl_{year}_{fips}\d{{3}}_addrfeat\.zip", client.get(base).text)))
        if not files:
            raise RuntimeError(f"No county files found for {state} in TIGER{year}.")
        with get_db() as db:
            done = {r["file"] for r in db.execute(
                "SELECT file FROM street_counties WHERE state = ? AND year = ?", (state, year))}
            if not done or done >= set(files):  # fresh start, or a refresh of a complete state
                db.execute("DELETE FROM streets WHERE state = ?", (state,))
                db.execute("DELETE FROM street_counties WHERE state = ?", (state,))
                db.execute("DELETE FROM street_states WHERE state = ?", (state,))
                done = set()
        todo = [f for f in files if f not in done]
        n = 0
        for i, f in enumerate(todo):
            count = len(done) + i + 1
            if progress:
                progress(f"{state}: county {count} of {len(files)}")
            if i:
                time.sleep(PAUSE_SECONDS)
            rows: dict[tuple[str, str], list] = {}
            for z5, name, lo, hi in rows_from_addrfeat(fetch_zip(client, base + f, progress)):
                key = (z5, normalize(name))
                cur = rows.get(key)
                if cur is None:
                    rows[key] = [name, lo, hi]
                else:
                    if lo is not None:
                        cur[1] = lo if cur[1] is None else min(cur[1], lo)
                    if hi is not None:
                        cur[2] = hi if cur[2] is None else max(cur[2], hi)
            with get_db() as db:
                n = _upsert_county(db, state, year, f, rows, count, len(files))
        with get_db() as db:
            n = db.execute("SELECT COUNT(*) FROM streets WHERE state = ?", (state,)).fetchone()[0]
        return {"state": state, "year": year, "counties": len(files), "streets": n}
    finally:
        if own:
            client.close()


def load_states_job(states: list[str]):
    """Runs in a background thread; progress goes to the meta table for the Settings page."""
    def progress(msg):
        if msg:
            log.info(msg)
        with get_db() as db:
            meta_set(db, "streets_progress", msg)
    try:
        progress(f"Starting download for {', '.join(states)}")
        for st in states:
            r = load_state(st, progress=progress)
            log.info("Loaded %s", r)
        progress("")
    except Exception as e:  # shown on the Settings page
        log.exception("street download failed")
        progress(f"Error: {e}")


def progress_numbers():
    """(done, total) parsed from a 'PA: county 3 of 67' message, else None."""
    m = re.search(r"county (\d+) of (\d+)", progress_message())
    return (int(m.group(1)), int(m.group(2))) if m else None


def progress_message() -> str:
    with get_db() as db:
        return meta_get(db, "streets_progress", "") or ""
