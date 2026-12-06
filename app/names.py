"""Who a label is addressed to: the household name, the name for the envelope, and the people in it.

Handles the usual ways an envelope is addressed:
  John Smith · Mr. John A. Smith Jr. · John & Jane Smith · John and Jane Smith and family
  Mr. & Mrs. John Smith · Dr. and Mrs. John Smith · John Smith & Jane Doe · John, Jane & Billy Smith
  The Smith Family · The Smiths · Smith Family · two names on two lines · SMITH, JOHN
A household is never invented beyond what the label says: "Mr. & Mrs. John Smith" gives John only.
"""
import re

TITLES = r"(?:mr|mrs|ms|miss|mx|dr|rev|fr|pastor|prof|hon|sgt|capt|col|maj|lt|gen|adm|sr|sra|srta)\.?"
SUFFIX = re.compile(r",?\s+(jr|sr|ii|iii|iv|v|md|phd|dds|esq|ret|usn|usmc|usa|usaf)\.?$", re.I)
FAMILY_TAIL = re.compile(r"\s*(?:,|&|and|\+)?\s*(?:the\s+)?(?:family|fam|kids|children|boys|girls|crew)\.?$", re.I)
JOINER = re.compile(r"\s*(?:&|\band\b|\+)\s*", re.I)
NOT_A_NAME = re.compile(r"\b(forever|postage|usps|first[- ]class|stamp|presort|permit|paid|return service|"
                        r"address service|postmaster|priority|mail|inc|llc|ltd|corp|company|co\.|bank|church|"
                        r"school|university|department|dept|attn|c/o|po box|p\.o\.)\b", re.I)
BUSINESS = re.compile(r"\b(inc|llc|ltd|corp|company|bank|church|school|university|association|foundation)\b\.?", re.I)


def looks_like_name(line: str) -> bool:
    """A line that could be who it's addressed to: words only, two to eight of them, mostly letters."""
    s = line.strip()
    if not s or re.search(r"\d", s) or NOT_A_NAME.search(s) and not BUSINESS.search(s):
        return False
    words = s.split()
    letters = sum(c.isalpha() for c in s)
    return 1 <= len(words) <= 9 and letters >= 0.7 * len(s.replace(" ", "")) and (len(words) > 1 or s.lower().endswith("s"))


def _strip_titles(s: str) -> str:
    # "Mr. & Mrs." / "Dr. and Mrs." / "Mr. John" at the start
    s = re.sub(rf"^(?:{TITLES}\s*(?:&|and|\+)\s*)?{TITLES}\s+", "", s.strip(), flags=re.I)
    return s


def _person(words: list[str], last: str = "") -> dict:
    words = [w for w in words if w]
    if not words:
        return {}
    if len(words) == 1:
        return {"first": words[0], "middle": "", "last": last}
    first, rest = words[0], words[1:]
    if last:      # "John A." before a shared last name
        return {"first": first, "middle": " ".join(rest), "last": last}
    return {"first": first, "middle": " ".join(rest[:-1]), "last": rest[-1]}


def people_in(line: str) -> tuple[list[dict], bool, str]:
    """(people, is_family, family_last_name) for one name line."""
    s = re.sub(r"\s+", " ", line).strip(" ,.;")
    if BUSINESS.search(s):
        return [], False, ""
    # The Smith Family / Smith Family / The Smiths
    m = re.match(r"^(?:the\s+)?([A-Z][\w'’-]+(?:[- ][A-Z][\w'’-]+)?)\s+family$", s, re.I) or \
        re.match(r"^the\s+([A-Z][\w'’-]+?)(?:e?s)$", s, re.I)
    if m:
        return [], True, m.group(1)
    # SMITH, JOHN (last name first)
    m = re.match(r"^([A-Za-z'’-]+),\s*([A-Za-z].*)$", s)
    if m and not JOINER.search(s):
        p = _person(_strip_titles(m.group(2)).split(), last=m.group(1))
        return ([p] if p else []), False, ""
    family = bool(FAMILY_TAIL.search(s))
    s = FAMILY_TAIL.sub("", s)
    s = SUFFIX.sub("", s)
    s = _strip_titles(s)
    # "John, Jane & Billy Smith" → treat commas like "&"
    if JOINER.search(s):
        s = re.sub(r",\s*", " & ", s)
    parts = [p.strip() for p in JOINER.split(s) if p.strip()]
    parts = [SUFFIX.sub("", _strip_titles(p)) for p in parts]
    if not parts:
        return [], family, ""
    last_words = parts[-1].split()
    shared_last = last_words[-1] if len(last_words) > 1 else ""
    people = []
    for i, p in enumerate(parts):
        w = p.split()
        if i < len(parts) - 1 and len(w) == 1 or (i < len(parts) - 1 and len(w) == 2 and re.fullmatch(r"[A-Z]\.?", w[1])):
            people.append(_person(w, last=shared_last))            # "John" (& Jane Smith)
        else:
            people.append(_person(w))
    return [p for p in people if p and p["first"]], family, (people[-1]["last"] if people else "")


def household_name(people: list[dict], family_last: str = "") -> str:
    if not people:
        return family_last
    first_last = people[0]["last"] or family_last
    names = [p["first"] if (p["last"] or first_last) == first_last else f"{p['first']} {p['last']}".strip()
             for p in people]
    joined = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " & " + names[-1]
    return f"{first_last}, {joined}" if first_last else joined


def from_lines(lines: list[str]) -> dict:
    """The name lines of one label, nearest the street last. Returns household, mailing_name and people."""
    lines = [l.strip() for l in lines if l.strip()]
    # A name split across lines at a hyphen: "The Schoofs-" / "Weisensel Family"
    joined = []
    for l in lines:
        if joined and joined[-1].endswith("-"):
            joined[-1] += l
        else:
            joined.append(l)
    lines = joined
    if len(lines) == 1 and BUSINESS.search(lines[0]):
        return {"household": lines[0], "mailing_name": lines[0], "people": [], "family": False}
    people, family, family_last = [], False, ""
    for l in lines:
        p, f, fl = people_in(l)
        people += p
        family = family or f
        family_last = family_last or fl
    seen, unique = set(), []
    for p in people:
        k = (p["first"].lower(), p["last"].lower())
        if k not in seen:
            seen.add(k)
            unique.append(p)
    mailing = lines[0] if lines else ""
    for l in lines[1:]:   # "Dan & Emily Carter" / "and family" reads as one line
        mailing += (" " if JOINER.match(l) or FAMILY_TAIL.fullmatch(" " + l) else " & ") + l
    lasts = {p["last"] for p in unique}
    if len(lines) > 1 and len(unique) > 1 and len(lasts) == 1 and not family and "" not in lasts:
        mailing = ", ".join(p["first"] for p in unique[:-1]) + " & " + unique[-1]["first"] + " " + unique[-1]["last"]
    return {"household": household_name(unique, family_last), "mailing_name": mailing,
            "people": unique, "family": family}
