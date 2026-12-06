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
            cur, labels = {"emails": [], "phones": [], "addresses": [], "dates": [], "related": []}, {}
            continue
        if cur is None:
            continue
        if name == "END":
            for d in cur["dates"]:
                if d.get("group") and labels.get(d["group"]):
                    d["label"] = labels[d["group"]]
            for r in cur["related"]:
                if r.get("group") and labels.get(r["group"]):
                    r["label"] = labels[r["group"]]
            for a in cur["addresses"]:
                label = labels.get(a.get("group") or "", "")
                if label:
                    a["label"] = label
                    low = label.lower()
                    if not a["kind"]:
                        a["kind"] = "home" if "home" in low else "work" if "work" in low else "other"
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
            kind = "home" if "HOME" in types else "work" if "WORK" in types else "other" if "OTHER" in types else ""
            cur["addresses"].append({
                "line1": line1, "line2": line2, "city": a[3].strip(), "state": a[4].strip(),
                "postal_code": a[5].strip(), "country": a[6].strip(),
                "kind": kind, "pref": "PREF" in types, "group": group})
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
        elif name == "X-ABRELATEDNAMES":
            rel = next((p.split("=", 1)[1] for p in params if p.startswith("TYPE=") and p[5:] not in ("PREF",)), "")
            cur["related"].append({"name": _unescape(value).strip(), "label": rel.lower(), "group": group})
        elif name == "RELATED":
            rel = next((p.split("=", 1)[1] for p in params if p.startswith("TYPE=")), "")
            if not value.lower().startswith(("urn:", "http", "mailto:")):
                cur["related"].append({"name": _unescape(value).strip(), "label": rel.lower(), "group": group})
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
                "country": get("country"), "kind": "home", "pref": True})
        elif get("formatted"):
            p = parse_address(get("formatted"))
            if p.get("line1"):
                c["addresses"].append({k: p.get(k, "") for k in ("line1", "line2", "city", "state", "postal_code")}
                                      | {"country": p.get("country", ""), "kind": "home", "pref": True})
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
    addresses = []
    for a in c.get("addresses") or []:
        clean = _clean_address(a)
        if clean and not any(address_key(clean) == address_key(x) for x in addresses):
            addresses.append(clean)
    rank = {"home": 0, "": 1, "other": 2, "work": 3}
    addresses.sort(key=lambda a: (rank.get(a["kind"], 2), not a.get("pref")))
    addr = addresses[0] if addresses else None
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
        "addresses": addresses,
        "emails": [e[0] for e in emails], "phones": [p[0] for p in phones],
        "partners": [r["name"] for r in c.get("related") or []
                     if re.search(r"spouse|partner|husband|wife", r.get("label") or "", re.I) and r["name"]],
    }


def _clean_address(a: dict) -> dict | None:
    out = {k: (a.get(k) or "").strip() for k in ("line1", "line2", "city", "state", "postal_code", "country")}
    # A unit written on the first street line ("Apt 4B" then "22 Harbor View Dr"): put the street first
    if out["line2"] and not re.match(r"^\s*\d", out["line1"]) and re.match(r"^\s*\d", out["line2"]):
        out["line1"], out["line2"] = out["line2"], out["line1"]
    if out["line1"].isupper() or out["city"].isupper():
        for k in ("line1", "line2", "city"):
            out[k] = nice_case(out[k])
    if not out["line1"]:
        return None
    kind = a.get("kind") or ""
    out["kind"] = kind
    out["pref"] = bool(a.get("pref"))
    label = (a.get("label") or "").strip()
    if label and (label.lower().startswith("x-") or sum(ch.isalpha() for ch in label) < 3):
        label = ""                              # an export's placeholder, not a real label
        if kind == "":
            kind = out["kind"] = "other"
    out["label"] = label or {"home": "Home", "work": "Work", "other": "Other"}.get(kind, "Address")
    return out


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
        return merge_duplicates(parse_vcf(text))
    return merge_duplicates(parse_csv(text))


def _street_core(line1: str) -> str:
    """'418 Maple Avenue, Apt 2' -> '418 MAPLE AVE' (units dropped, suffixes and directions standardised)."""
    s = re.sub(r"[\s,]+((apt|apartment|unit|ste|suite|fl|floor|lot|rm|room)\b.*|#\s*\w+.*)$", "", line1 or "", flags=re.I)
    return normalize(s)


def address_key(a: dict | None) -> str | None:
    if not a or not a.get("line1"):
        return None
    return f"{_street_core(a['line1'])}|{(a.get('postal_code') or '')[:5] or (a.get('city') or '').upper()}"


def same_address(a: dict | None, b: dict | None) -> bool:
    """Same street line, and the same ZIP when both have one; otherwise the same city when both have one."""
    if not a or not b or not a.get("line1") or not b.get("line1"):
        return False
    if _street_core(a["line1"]) != _street_core(b["line1"]):
        return False
    za, zb = (a.get("postal_code") or "")[:5], (b.get("postal_code") or "")[:5]
    if za and zb:
        return za == zb
    ca, cb = (a.get("city") or "").strip().upper(), (b.get("city") or "").strip().upper()
    return not ca or not cb or ca == cb


def merge_duplicates(contacts: list[dict]) -> list[dict]:
    """Cards for the same person (same first and last name, e.g. from iCloud and Google accounts both
    in All Contacts) become one contact with everything from both."""
    merged: dict[str, dict] = {}
    out = []
    for c in contacts:
        key = f"{c['first'].lower()}|{c['last'].lower()}" if c["first"] and c["last"] else None
        if key is None or key not in merged:
            c["cards"] = 1
            out.append(c)
            if key:
                merged[key] = c
            continue
        m = merged[key]
        m["cards"] += 1
        for f in ("middle", "nickname", "org", "email", "phone"):
            m[f] = m[f] or c[f]
        m["bday"] = m["bday"] or c["bday"]
        m["anniversary"] = m["anniversary"] or c["anniversary"]
        m["partners"] = m.get("partners", []) + [n for n in c.get("partners", []) if n not in m.get("partners", [])]
        m["emails"] = m["emails"] + [e for e in c["emails"] if e not in m["emails"]]
        m["phones"] = m["phones"] + [p for p in c["phones"] if p not in m["phones"]]
        for a in c["addresses"]:
            if not any(same_address(a, x) for x in m["addresses"]):
                m["addresses"].append(a)
        rank = {"home": 0, "": 1, "other": 2, "work": 3}
        m["addresses"].sort(key=lambda a: (rank.get(a["kind"], 2), not a.get("pref")))
        m["address"] = m["addresses"][0] if m["addresses"] else None
    return out


def display_name(p: dict) -> str:
    name = " ".join(x for x in (p["first"], p["last"]) if x)
    return name or p["org"] or "(no name)"


def family_name(people: list[dict]) -> str:
    lasts = [p["last"] for p in people if p["last"]]
    common = max(set(lasts), key=lasts.count) if lasts else ""
    return f"The {common} Family" if common and len(people) > 1 and lasts.count(common) > 1 else ""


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
    existing = [dict(r) for r in db.execute(
        """SELECT a.*, h.name AS hname FROM addresses a JOIN households h ON h.id = a.household_id
           WHERE a.is_current = 1 AND h.archived = 0""")]

    groups: list[dict] = []
    for p in contacts:
        p["business"] = not (p["first"] or p["last"])
        p["dup"] = (f"{p['first'].lower()}|{p['last'].lower()}" in existing_people and bool(p["first"])) or \
                   any(e.lower() in existing_emails for e in p.get("emails") or [p["email"]] if e)
        target = next((g for g in groups if p["address"] and same_address(g["address"], p["address"])), None)
        if target is None:
            target = {"address": p["address"], "people": []}
            groups.append(target)
        target["people"].append(p)

    # Partners linked on their cards (spouse, husband, wife, partner) share a household even when
    # each card lists a different address first. Use an address both cards list, ranked by how
    # high each card puts it; if only one of them has an address, use that one.
    def full(p):
        return " ".join(x for x in (p["first"], p["last"]) if x).lower()
    def group_of(p):
        return next(g for g in groups if any(x is p for x in g["people"]))
    def rank(p, a):
        return next((i for i, x in enumerate(p.get("addresses") or []) if same_address(x, a)), None)
    by_name = {full(p): p for p in contacts if p["first"]}
    for p in contacts:
        for name in p.get("partners") or []:
            q = by_name.get(name.strip().lower())
            if q is None:  # "Olivia" alone on Gabe Adams's card
                q = by_name.get(f"{name.strip()} {p['last']}".lower())
            if q is None or q is p:
                continue
            gp, gq = group_of(p), group_of(q)
            if gp is gq:
                continue
            shared = [a for a in p.get("addresses") or [] if rank(q, a) is not None]
            if shared:
                address = min(shared, key=lambda a: rank(p, a) + rank(q, a))
            elif not q.get("addresses"):
                address = gp["address"]
            elif not p.get("addresses"):
                address = gq["address"]
            else:
                continue  # partners at different addresses: leave to the person importing
            keep, drop = (gp, gq) if len(gp["people"]) >= len(gq["people"]) else (gq, gp)
            keep["people"] += drop["people"]
            keep["address"] = address
            keep["partnered"] = True
            groups.remove(drop)

    out = []
    for g in groups:
        people = g["people"]
        lasts = [p["last"] for p in people if p["last"]]
        common = max(set(lasts), key=lasts.count) if lasts else ""
        g["name"] = propose_name(people)
        g["mailing_name"] = f"The {common} Family" if common and len(people) > 1 and lasts.count(common) > 1 else ""
        match = next((e for e in existing if same_address(e, g["address"])), None)
        g["existing_id"], g["existing_name"] = (match["household_id"], match["hname"]) if match else (None, None)
        # Every distinct address on these cards, so a wrong pick can be corrected on the selection screen
        options = []
        for p in people:
            for a in p.get("addresses") or []:
                if not any(same_address(a, o) for o in options):
                    options.append(dict(a, who=p["first"] or p["org"]))
        if g["address"]:  # the household's chosen address is offered first
            options.sort(key=lambda o: not same_address(o, g["address"]))
        g["address_options"] = options
        out.append(g)
    out.sort(key=lambda h: h["name"].lower())
    for i, g in enumerate(out):
        g["combine"] = [j for j, h in enumerate(out) if j != i and any(
            same_address(a, b) for a in g["address_options"] for b in h["address_options"])]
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
