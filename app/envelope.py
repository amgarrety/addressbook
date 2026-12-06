"""Envelope names built from a style: free text with tokens, filled in from each household's people and pets.

    {adults_full}[ and {children}]      Dan & Emily Carter and Ava & Noah
    The {last} Family                   The Carter Family
    {everyone_full}                     Dan, Emily, Ava & Noah Carter and Max

A part in [square brackets] is left out when any token inside it is empty, so "[ and {pets}]" vanishes for a
household without pets. A style that comes out empty (a household with no people on file) falls back to
the household's own "Name on envelope", then its name.
"""
import re
from collections import Counter
from datetime import date

TOKENS = {
    "name": "The household's own Name on envelope",
    "last": "Family last name",
    "adults": "Adults' first names",
    "adults_full": "Adults with last names",
    "children": "Children's first names",
    "children_full": "Children with last names",
    "people": "Everyone's first names (adults and children)",
    "people_full": "Adults and children with last names",
    "pets": "Pets' names",
    "everyone": "People and pets, first names",
    "everyone_full": "People with last names, then pets",
}

DEFAULT_STYLES = [
    ("Name on envelope", "{name}"),
    ("Everyone, with pets", "{everyone_full}"),
    ("People (adults and children)", "{people_full}"),
    ("Adults only", "{adults_full}"),
    ("Family name", "The {last} Family"),
]


def join(names: list[str]) -> str:
    names = [n for n in names if n]
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " & " + names[-1]


def is_child(m, today: date | None = None) -> bool:
    """A person marked Child; or, when nobody has said, one whose birthday makes them under 18."""
    group = m["age_group"] if "age_group" in m.keys() else None
    if group:
        return group == "child"
    y = m["birth_year"]
    if not y:
        return False
    today = today or date.today()
    age = today.year - y - ((today.month, today.day) < (m["birth_month"] or 1, m["birth_day"] or 1))
    return age < 18


def _full(people) -> str:
    """'Dan & Emily Carter', 'Dan Carter & Emily Smith', 'Dan & Emily Carter, Ava Smith'."""
    groups: list[tuple[str, list[str]]] = []
    for p in people:
        last = (p["last_name"] or "").strip()
        if groups and groups[-1][0] == last:
            groups[-1][1].append(p["first_name"])
        else:
            groups.append((last, [p["first_name"]]))
    parts = [f"{join(firsts)} {last}".strip() for last, firsts in groups]
    if all(len(f) == 1 for _, f in groups):
        return join(parts)
    return ", ".join(parts[:-1]) + (" and " if len(parts) > 1 else "") + parts[-1] if parts else ""


def values(h, members) -> dict:
    people = [m for m in members if m["kind"] == "person" and not m["archived"]]
    pets = [m for m in members if m["kind"] == "pet" and not m["archived"]]
    adults = [m for m in people if not is_child(m)]
    children = [m for m in people if is_child(m)]
    ordered = adults + children
    lasts = Counter((m["last_name"] or "").strip() for m in (adults or people) if (m["last_name"] or "").strip())
    # with no last names on file, the household name gives it: "Carter, Dan" or a lone "Dellinger"
    hn = (h["name"] or "").strip()
    last = lasts.most_common(1)[0][0] if lasts else (hn.split(",")[0].strip() if "," in hn else hn if " " not in hn else "")
    first = lambda ms: [m["first_name"] for m in ms]
    v = {
        "name": h["mailing_name"] or "",
        "last": last,
        "adults": join(first(adults)), "adults_full": _full(adults),
        "children": join(first(children)), "children_full": _full(children),
        "people": join(first(ordered)), "people_full": _full(ordered),
        "pets": join(first(pets)),
        "everyone": join(first(ordered) + first(pets)),
    }
    v["everyone_full"] = v["people_full"] + (" and " + v["pets"] if v["pets"] and v["people_full"] else v["pets"])
    return v


TOKEN = re.compile(r"\{(\w+)\}")


def _fill(text: str, v: dict) -> tuple[str, bool]:
    """Text with tokens replaced, and whether every token in it had a value."""
    complete = True

    def sub(m):
        nonlocal complete
        if m.group(1) not in v:
            return m.group(0)        # unknown token: left as typed, so the mistake shows
        if not v[m.group(1)]:
            complete = False
        return v[m.group(1)]
    return TOKEN.sub(sub, text), complete


def render(template: str, h, members) -> str:
    """The envelope name for one household. If a token outside [brackets] has nothing to fill it (a
    style for adults, a household with no people on file), the household's own envelope name is used."""
    v = values(h, members)

    def optional(m):
        text, complete = _fill(m.group(1), v)
        return text if complete else ""
    out = re.sub(r"\[([^\[\]]*)\]", optional, template or "")
    out, complete = _fill(out, v)
    out = re.sub(r"\s{2,}", " ", out).strip(" ,&")
    if not complete or not out:
        return h["mailing_name"] or h["name"]
    return out


def problems(template: str) -> list[str]:
    bad = [t for t in TOKEN.findall(template or "") if t not in TOKENS]
    msgs = [f"Unknown token {{{t}}}." for t in bad]
    if (template or "").count("[") != (template or "").count("]"):
        msgs.append("A [ is missing its ] (or the other way round).")
    return msgs
