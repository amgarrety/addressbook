"""Turn a pasted or OCR'd block of text into address fields.

Works offline: `usaddress` (MIT) tags US address parts; the rest is line heuristics for
return labels, where the sender's name usually sits above the street line.
"""
import re

import usaddress

from . import names as label_names

STATE_ZIP = re.compile(r"\b([A-Za-z]{2})\.?,?\s*(\d{5})(?:[-\s]?(\d{4}))?\b")  # "PA 17402", "PA, 17402"
STATES = set("""AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM
NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY PR VI GU AS MP AA AE AP""".split())
KEEP_UPPER = {"N", "S", "E", "W", "NE", "NW", "SE", "SW", "PO", "II", "III", "IV", "USA", "RR", "HC", "APO", "FPO", "DPO"}
SKIP_LINES = re.compile(r"^(return service requested|forwarding service requested|address service requested|"
                        r"change service requested|first[- ]class|presorted|postage|usps|\W*)$", re.I)

LINE2_TAGS = ("OccupancyType", "OccupancyIdentifier", "SubaddressType", "SubaddressIdentifier")
NOT_STREET = ("Recipient", "PlaceName", "StateName", "ZipCode", "CountryName", "NotAddress")
OCCUPANCY_LINE = re.compile(r"^\s*(apt|apartment|unit|suite|ste|#|fl|floor|bldg|building|lot|rm|room)\b\.?", re.I)


def _tidy(s: str) -> str:
    """Collapse whitespace and stray OCR punctuation."""
    s = s.replace("|", " ").replace("—", "-").replace("_", " ")
    s = re.sub(r"[ \t]+", " ", s)
    return s.strip(" ,.;:'\"`")


def nice_case(s: str) -> str:
    """Labels are often ALL CAPS. Title-case those; leave mixed-case text alone."""
    letters = [c for c in s if c.isalpha()]
    if not letters or not all(c.isupper() for c in letters):
        return s
    out = []
    for w in s.split(" "):
        bare = w.strip(".,#")
        if bare.upper() in KEEP_UPPER or any(c.isdigit() for c in w):
            out.append(w.upper())
        elif w.upper() in ("MC", "MAC") or not bare:
            out.append(w.capitalize())
        else:
            out.append("-".join(p[:1].upper() + p[1:].lower() for p in w.split("-")))
    s = " ".join(out)
    s = re.sub(r"\bMc([a-z])", lambda m: "Mc" + m.group(1).upper(), s)
    s = re.sub(r"\bO'([a-z])", lambda m: "O'" + m.group(1).upper(), s)
    return s


def _join(tags: dict, keys) -> str:
    return " ".join(tags[k] for k in keys if tags.get(k)).strip()


def household_from_name(name: str) -> str:
    """'John & Jane Smith' -> 'Smith, John & Jane'; 'The Smith Family' -> 'Smith'."""
    n = name.strip()
    m = re.match(r"^the\s+(.+?)(?:\s+family)?$", n, re.I)
    if m:
        return m.group(1)
    parts = n.split()
    if len(parts) >= 2 and not parts[-1].endswith("."):
        return f"{parts[-1]}, {' '.join(parts[:-1])}"
    return n


def parse_all(text: str) -> list[dict]:
    """Every address in the text, top to bottom: an envelope has the return address and the recipient's.
    Each block ends at a city/state/ZIP line and starts after the one before."""
    lines = [l for l in re.split(r"[\r\n]+", text or "")]
    blocks, start = [], 0
    for i, l in enumerate(lines):
        m = [x for x in STATE_ZIP.finditer(_tidy(l)) if x.group(1).upper() in STATES]
        if m:
            blocks.append("\n".join(lines[start:i + 1]))
            start = i + 1
    found = [r for r in (parse(b) for b in blocks) if r["found"]]
    return found or [parse(text)]


def parse(text: str) -> dict:
    """Best-effort fields. `found` is True only when a street, city, state and ZIP were all identified."""
    raw_lines = [_tidy(l) for l in re.split(r"[\r\n]+", text or "")]
    lines = [l for l in raw_lines if l and not SKIP_LINES.match(l) and len(l) > 1]
    # A single pasted line ("12 Oak St, York, PA 17403") gets split on commas.
    if len(lines) == 1 and lines[0].count(",") >= 2:
        parts = [p.strip() for p in lines[0].split(",")]
        lines = parts[:-2] + [", ".join(parts[-2:])]

    # Find the city/state/ZIP line: the last line with a valid state + ZIP.
    csz_i = None
    for i in range(len(lines) - 1, -1, -1):
        m = STATE_ZIP.search(lines[i])
        if m and m.group(1).upper() in STATES:
            csz_i = i
            break

    result = {"name": "", "line1": "", "line2": "", "city": "", "state": "", "postal_code": "",
              "country": "USA", "found": False}
    if csz_i is None:
        return result

    m = None
    for m in STATE_ZIP.finditer(lines[csz_i]):
        pass
    result["state"] = m.group(1).upper()
    result["postal_code"] = m.group(2) + (f"-{m.group(3)}" if m.group(3) else "")
    city = lines[csz_i][:m.start()].strip(" ,")
    if not city and csz_i > 0:  # city alone on the line above
        city = lines[csz_i - 1]
        csz_i -= 1
    result["city"] = nice_case(city.strip(" ,"))

    # Street: nearest line above that looks like a delivery line.
    above = lines[:csz_i]
    street_i = None
    for i in range(len(above) - 1, -1, -1):
        if OCCUPANCY_LINE.match(above[i]):
            continue  # "Apt 4B" alone on a line: keep looking for the street above it
        if re.match(r"^\s*(\d+[A-Za-z]?\b|p\.?\s*o\.?\s*box|box\b|r\.?r\.?\s*\d|hc\s*\d|psc\b|cmr\b)", above[i], re.I):
            street_i = i
            break
    if street_i is None and above:
        street_i = len(above) - 1
        while street_i > 0 and OCCUPANCY_LINE.match(above[street_i]):
            street_i -= 1

    if street_i is not None:
        street = above[street_i]
        extra = above[street_i + 1:]  # e.g. "Apt 4B" on its own line under the street
        line1, line2 = street, " ".join(extra)
        try:
            tags, _ = usaddress.tag(" ".join([street] + extra))
            tagged2 = _join(tags, LINE2_TAGS)
            tagged1 = " ".join(v for k, v in tags.items() if k not in LINE2_TAGS + NOT_STREET)
            if tagged1:
                line1, line2 = tagged1, tagged2 or line2
        except usaddress.RepeatedLabelError:
            pass
        result["line1"] = nice_case(line1.strip(" ,"))
        result["line2"] = nice_case(re.sub(r"#\s+", "#", line2).strip(" ,"))
        # Who it's addressed to: the name-like lines right above the street (up to three)
        who = []
        for l in reversed(above[:street_i]):
            l = re.sub(r"^(from|return to|to|ship to)[:\s]+", "", l, flags=re.I).strip()
            if not label_names.looks_like_name(l) or len(who) == 3:
                break
            who.insert(0, nice_case(l))
        if who:
            n = label_names.from_lines(who)
            result["name"] = n["mailing_name"]
            result["household"] = n["household"] or household_from_name(n["mailing_name"])
            result["people"] = n["people"]

    result["found"] = bool(result["line1"] and result["city"] and result["state"] and result["postal_code"])
    return result
