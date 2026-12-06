"""Read contacts from vCard (.vcf) and CSV exports and propose households for import.

Supported: vCard 2.1/3.0/4.0 (iPhone/iCloud, Mac Contacts, Google, Outlook) and CSV from
Google Contacts and Outlook, plus any CSV with recognisable column names.
"""
import csv
import io
import json
import quopri
import re
import secrets
from datetime import datetime, timedelta

from .addrparse import nice_case, parse as parse_address
from .streets import normalize

# ---------- vCard ----------


def _unfold(text: str) -> list[str]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    for line in lines:
        if line[:1] in (" ", "\t") and out:
            out[-1] += line[1:]
        elif out and out[-1].upper().find("QUOTED-PRINTABLE") != -1 and out[-1].endswith("="):
            out[-1] = out[-1][:-1] + line  # vCard 2.1 soft line break
        else:
            out.append(line)
    return out


def _split(value: str, sep: str = ";") -> list[str]:
    parts, cur, i = [], "", 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            cur += {"n": "\n", "N": "\n"}.get(nxt, nxt)
            i += 2
            continue
        if ch == sep:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
        i += 1
    parts.append(cur)
    return parts


def _unescape(value: str) -> str:
    return _split(value, "\x00")[0]


def _date(value: str):
    """(month, day, year or None) from 1984-03-14, 19840314, --0314, --03-14, 1984-03-14T00:00:00Z."""
    v = (value or "").strip()
    m = re.match(r"^(\d{4}|--)-?(\d{2})-?(\d{2})", v)
    if not m:
        return None
    year = None if m.group(1) == "--" else int(m.group(1))
    if year in (1604, 1900):  # Apple and some exports use these for "no year"
        year = None
    month, day = int(m.group(2)), int(m.group(3))
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    return month, day, year


def parse_vcf(text: str) -> list[dict]:
    contacts, cur, labels = [], None, {}
    for line in _unfold(text):
        if not line.strip():
            continue
        if ":" not in line:
            continue
        head, value = line.split(":", 1)
        parts = head.split(";")
        name = parts[0]
        group = None
        if "." in name:
            group, name = name.split(".", 1)
        name = name.upper()
        params = [p.upper() for p in parts[1:]]
        if name == "BEGIN" and value.strip().upper() == "VCARD":
            cur, labels = {"emails": [], "phones": [], "addresses": [], "dates": []}, {}
            continue
        if cur is None:
            continue
        if name == "END":
            for d in cur["dates"]:
                if d.get("group") and labels.get(d["group"]):
                    d["label"] = labels[d["group"]]
            contacts.append(cur)
            cur = None
            continue
        if any("QUOTED-PRINTABLE" in p for p in params):
            charset = next((p.split("=", 1)[1] for p in params if p.startswith("CHARSET=")), "UTF-8")
            try:
                value = quopri.decodestring(value.encode("latin-1")).decode(charset, "replace")
            except LookupError:
                value = quopri.decodestring(value.encode("latin-1")).decode("utf-8", "replace")
        types = " ".join(params)
        if name == "N":
            n = _split(value) + [""] * 5
            cur["last"], cur["first"], cur["middle"] = n[0].strip(), n[1].strip(), n[2].strip()
        elif name == "FN":
            cur["fn"] = _unescape(value).strip()
        elif name == "NICKNAME":
            cur["nickname"] = _split(value, ",")[0].strip()
        elif name == "ORG":
            cur["org"] = _split(value)[0].strip()
        elif name == "EMAIL":
            cur["emails"].append((_unescape(value).strip(), "PREF" in types or "TYPE=PREF" in types))
        elif name == "TEL":
            cur["phones"].append((_unescape(value).replace("tel:", "").strip(), "CELL" in types or "MOBILE" in types))
        elif name == "ADR":
            a = _split(value) + [""] * 7
            street = a[2].strip()
            street_lines = [s.strip() for s in street.split("\n") if s.strip()]
            line1 = street_lines[0] if street_lines else ""
            line2 = " ".join(street_lines[1:] + ([a[1].strip()] if a[1].strip() else []))
            if a[0].strip() and not line1:
                line1 = f"PO Box {a[0].strip()}" if a[0].strip().isdigit() else a[0].strip()
            cur["addresses"].append({
                "line1": line1, "line2": line2, "city": a[3].strip(), "state": a[4].strip(),
                "postal_code": a[5].strip(), "country": a[6].strip(),
                "home": "HOME" in types, "pref": "PREF" in types})
        elif name == "BDAY":
            cur["bday"] = _date(value)
        elif name == "ANNIVERSARY":
            d = _date(value)
            if d:
                cur["dates"].append({"label": "Anniversary", "date": d})
        elif name == "X-ABDATE":
            d = _date(value)
            if d:
                cur["dates"].append({"group": group, "label": "", "date": d})
        elif name == "X-ABLABEL" and group:
            labels[group] = re.sub(r"^_\$!<|>!\$_$", "", value).strip()
    return [_finish(c) for c in contacts]


# ---------- CSV ----------

CSV_FIELDS = {
    "first": ["first name", "given name", "firstname"],
    "middle": ["middle name", "additional name"],
    "last": ["last name", "family name", "surname", "lastname"],
    "nickname": ["nickname"],
    "org": ["organization name", "organization 1 - name", "company"],
    "birthday": ["birthday", "birth date", "date of birth"],
    "anniversary": ["anniversary"],
    "street": ["address 1 - street", "home street", "street", "address", "street address", "home address"],
    "line2": ["address 1 - extended address", "home street 2", "address 2", "apt"],
    "pobox": ["address 1 - po box", "home po box"],
    "city": ["address 1 - city", "home city", "city"],
    "state": ["address 1 - region", "home state", "state", "region", "province"],
    "postal_code": ["address 1 - postal code", "home postal code", "zip", "zip code", "postal code", "postcode"],
    "country": ["address 1 - country", "home country/region", "home country", "country"],
    "formatted": ["address 1 - formatted"],
    "email": ["e-mail 1 - value", "e-mail address", "email", "email address", "e-mail"],
    "phone": ["phone 1 - value", "mobile phone", "home phone", "phone", "primary phone", "phone number"],
}


def _csv_date(value: str):
    """ISO dates as in vCard, or US style 3/14/1984 and 3/14 (Outlook)."""
    m = re.match(r"^(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?$", value.strip())
    if not m:
        return _date(value)
    year = int(m.group(3)) if m.group(3) and len(m.group(3)) == 4 else None
    month, day = int(m.group(1)), int(m.group(2))
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    return month, day, (None if year in (1604, 1900) else year)


def parse_csv(text: str) -> list[dict]:
    sample = text[:5000]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.reader(io.StringIO(text), dialect))
    if not rows:
        return []
    head = [h.strip().lower() for h in rows[0]]
    idx: dict[str, list[int]] = {}
    for field, names in CSV_FIELDS.items():
        cols = [head.index(n) for n in names if n in head]
        if cols:
            idx[field] = cols   # in preference order; the first non-empty one is used per row
    if "first" not in idx and "last" not in idx:
        name_col = next((i for i, h in enumerate(head) if h in ("name", "full name", "display name")), None)
        if name_col is not None:
            idx["full"] = [name_col]
    out = []
    for r in rows[1:]:
        def get(f, r=r):
            for i in idx.get(f, []):
                if i < len(r) and r[i].strip():
                    return r[i].strip()
            return ""
        c = {"first": get("first"), "middle": get("middle"), "last": get("last"), "nickname": get("nickname"),
             "org": get("org"), "emails": [], "phones": [], "addresses": [], "dates": []}
        if "full" in idx:
            parts = get("full").split()
            c["first"], c["last"] = (parts[0], " ".join(parts[1:])) if parts else ("", "")
        if get("email"):
            c["emails"].append((get("email").split(" ::: ")[0], True))
        if get("phone"):
            c["phones"].append((get("phone").split(" ::: ")[0], True))
        street = get("street")
        if street or get("city") or get("postal_code"):
            lines = [s.strip() for s in street.split("\n") if s.strip()]
            c["addresses"].append({
                "line1": lines[0] if lines else (f"PO Box {get('pobox')}" if get("pobox") else ""),
                "line2": " ".join(lines[1:] + ([get("line2")] if get("line2") else [])),
                "city": get("city"), "state": get("state"), "postal_code": get("postal_code"),
                "country": get("country"), "home": True, "pref": True})
        elif get("formatted"):
            p = parse_address(get("formatted"))
            if p.get("line1"):
                c["addresses"].append({k: p.get(k, "") for k in ("line1", "line2", "city", "state", "postal_code")}
                                      | {"country": p.get("country", ""), "home": True, "pref": True})
        if get("birthday"):
            c["bday"] = _csv_date(get("birthday"))
        if get("anniversary"):
            d = _csv_date(get("anniversary"))
            if d:
                c["dates"].append({"label": "Anniversary", "date": d})
        if any(c.get(k) for k in ("first", "last", "org")):
            out.append(_finish(c))
    return out


# ---------- common ----------


def _finish(c: dict) -> dict:
    """Normalise one parsed contact into the shape the preview and import use."""
    if not (c.get("first") or c.get("last")) and c.get("fn") and not c.get("org"):
        parts = c["fn"].split()
        c["first"], c["last"] = (parts[0], " ".join(parts[1:])) if parts else ("", "")
    addrs = c.get("addresses") or []
    addr = None
    if addrs:
        addr = sorted(addrs, key=lambda a: (not a.get("pref"), not a.get("home"), not a.get("line1")))[0]
        addr = {k: (addr.get(k) or "").strip() for k in ("line1", "line2", "city", "state", "postal_code", "country")}
        if addr["line1"].isupper() or addr["city"].isupper():
            for k in ("line1", "line2", "city"):
                addr[k] = nice_case(addr[k])
        if not addr["line1"]:
            addr = None
    emails = sorted(c.get("emails") or [], key=lambda e: not e[1])
    phones = sorted(c.get("phones") or [], key=lambda p: not p[1])
    anniversary = next((d["date"] for d in c.get("dates", []) if "anniv" in (d.get("label") or "").lower()), None)
    return {
        "first": (c.get("first") or "").strip(), "middle": (c.get("middle") or "").strip(),
        "last": (c.get("last") or "").strip(), "nickname": (c.get("nickname") or "").strip(),
        "org": (c.get("org") or "").strip(),
        "email": emails[0][0] if emails else "", "phone": phones[0][0] if phones else "",
        "bday": list(c["bday"]) if c.get("bday") else None,
        "anniversary": list(anniversary) if anniversary else None,
        "address": addr,
    }


def parse_file(filename: str, data: bytes) -> list[dict]:
    for enc in ("utf-8-sig", "utf-16", "latin-1"):
        try:
            text = data.decode(enc)
            if "\x00" in text and enc != "utf-16":
                continue
            break
        except UnicodeDecodeError:
            continue
    if "BEGIN:VCARD" in text.upper()[:5000] or filename.lower().endswith((".vcf", ".vcard")):
        return parse_vcf(text)
    return parse_csv(text)


def address_key(a: dict | None) -> str | None:
    if not a or not a.get("line1"):
        return None
    return f"{normalize(a['line1'])}|{(a.get('postal_code') or '')[:5] or (a.get('city') or '').upper()}"


def display_name(p: dict) -> str:
    name = " ".join(x for x in (p["first"], p["last"]) if x)
    return name or p["org"] or "(no name)"


def propose_name(people: list[dict]) -> str:
    lasts = [p["last"] for p in people if p["last"]]
    common = max(set(lasts), key=lasts.count) if lasts else ""
    firsts = [p["first"] for p in people if p["first"]]
    if common and firsts:
        return f"{common}, {' & '.join(firsts)}"
    return " & ".join(display_name(p) for p in people)


def propose(db, contacts: list[dict]) -> list[dict]:
    """Group contacts sharing an address into one household and mark ones already in People."""
    existing_people = {(r["first_name"] or "").lower() + "|" + (r["last_name"] or "").lower()
                       for r in db.execute("SELECT first_name, last_name FROM members")}
    existing_emails = {(r["email"] or "").lower() for r in db.execute("SELECT email FROM members WHERE email IS NOT NULL")}
    existing_addr = {}
    for r in db.execute("""SELECT a.*, h.name AS hname FROM addresses a JOIN households h ON h.id = a.household_id
                           WHERE a.is_current = 1 AND h.archived = 0"""):
        k = address_key(dict(r))
        if k:
            existing_addr[k] = (r["household_id"], r["hname"])

    households: dict[str, dict] = {}
    for i, p in enumerate(contacts):
        p["business"] = not (p["first"] or p["last"])
        p["dup"] = (f"{p['first'].lower()}|{p['last'].lower()}" in existing_people and bool(p["first"])) or \
                   (bool(p["email"]) and p["email"].lower() in existing_emails)
        key = address_key(p["address"]) or f"solo-{i}"
        h = households.setdefault(key, {"key": key, "address": p["address"], "people": []})
        h["people"].append(p)
    out = []
    for h in households.values():
        people = h["people"]
        lasts = [p["last"] for p in people if p["last"]]
        common = max(set(lasts), key=lasts.count) if lasts else ""
        h["name"] = propose_name(people)
        h["mailing_name"] = f"The {common} Family" if common and len(people) > 1 and lasts.count(common) > 1 else ""
        match = existing_addr.get(h["key"])
        h["existing_id"], h["existing_name"] = (match if match else (None, None))
        out.append(h)
    out.sort(key=lambda h: h["name"].lower())
    return out


def save_batch(db, proposal: list[dict]) -> str:
    token = secrets.token_urlsafe(12)
    db.execute("DELETE FROM import_batches WHERE created_at < ?",
               ((datetime.now() - timedelta(days=1)).isoformat(),))
    db.execute("INSERT INTO import_batches(id, created_at, payload) VALUES (?, ?, ?)",
               (token, datetime.now().isoformat(timespec="seconds"), json.dumps(proposal)))
    return token


def load_batch(db, token: str):
    row = db.execute("SELECT payload FROM import_batches WHERE id = ?", (token,)).fetchone()
    return json.loads(row["payload"]) if row else None
