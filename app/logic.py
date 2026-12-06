"""Display helpers and date math shared by pages, the ICS feed and notifications."""
import calendar
import re
from datetime import date, timedelta


def person_name(m, with_maiden=True) -> str:
    parts = [m["first_name"]]
    if m["nickname"]:
        parts.append(f'"{m["nickname"]}"')
    if m["middle_name"]:
        parts.append(m["middle_name"])
    if m["last_name"]:
        parts.append(m["last_name"])
    return " ".join(parts)


def other_names(m) -> list[str]:
    return [n for n in (m["other_names"] or "").split("\n") if n.strip()]


def short_name(m) -> str:
    if m["kind"] == "pet":
        return m["first_name"]
    return " ".join(p for p in (m["first_name"], m["last_name"]) if p)


def format_address(a, zip4: bool = True) -> list[str]:
    """Envelope lines. zip4=False prints 17601 instead of 17601-4123, as people usually write it."""
    if not a:
        return []
    lines = [l for l in (a["line1"], a["line2"]) if l]
    z = a["postal_code"] or ""
    if not zip4 and re.fullmatch(r"\d{5}-?\d{4}", z.strip()):
        z = z.strip()[:5]
    city_line = ", ".join(p for p in (a["city"], " ".join(p for p in (a["state"], z) if p)) if p)
    if city_line:
        lines.append(city_line)
    if a["country"] and a["country"].strip().upper() not in ("USA", "US", "UNITED STATES"):
        lines.append(a["country"].upper())
    return lines


def mailing_name(h) -> str:
    return h["mailing_name"] or h["name"]


def safe_date(year: int, month: int, day: int) -> date:
    """Feb 29 falls back to Feb 28 in non-leap years; out-of-range days clamp to month end."""
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(day, last))


def next_occurrence(month: int, day: int, today: date, year: int | None = None) -> date | None:
    """Next date on/after today. If year is given the date is one-time."""
    if year:
        d = safe_date(year, month, day)
        return d if d >= today else None
    d = safe_date(today.year, month, day)
    if d < today:
        d = safe_date(today.year + 1, month, day)
    return d


def fmt_md(month, day, year=None) -> str:
    if not month or not day:
        return ""
    s = f"{calendar.month_abbr[month]} {day}"
    return f"{s}, {year}" if year else s


def upcoming_events(db, today: date, days: int = 45) -> list[dict]:
    """Birthdays, important dates and reminders in the next `days` days, sorted."""
    end = today + timedelta(days=days)
    out = []

    rows = db.execute(
        """SELECT m.*, h.name AS household_name FROM members m
           JOIN households h ON h.id = m.household_id
           WHERE m.archived = 0 AND h.archived = 0
             AND m.birth_month IS NOT NULL AND m.birth_day IS NOT NULL"""
    ).fetchall()
    for m in rows:
        d = next_occurrence(m["birth_month"], m["birth_day"], today)
        if d and d <= end:
            age = d.year - m["birth_year"] if m["birth_year"] else None
            label = f"{short_name(m)}'s birthday"
            if age:
                label += f" ({age})"
            out.append({"date": d, "kind": "pet" if m["kind"] == "pet" else "birthday",
                        "label": label, "household_id": m["household_id"],
                        "household": m["household_name"]})

    rows = db.execute(
        """SELECT d.*, h.name AS household_name, m.first_name, m.last_name, m.kind
           FROM important_dates d JOIN households h ON h.id = d.household_id
           LEFT JOIN members m ON m.id = d.member_id
           WHERE h.archived = 0"""
    ).fetchall()
    for r in rows:
        d = next_occurrence(r["month"], r["day"], today)
        if d and d <= end:
            who = " ".join(p for p in (r["first_name"], r["last_name"]) if p) or r["household_name"]
            label = f"{who}: {r['label']}"
            if r["year"]:
                label += f" ({d.year - r['year']} yrs)"
            out.append({"date": d, "kind": "date", "label": label,
                        "household_id": r["household_id"], "household": r["household_name"]})

    for r in db.execute("SELECT * FROM reminders WHERE active = 1").fetchall():
        d = next_occurrence(r["month"], r["day"], today, r["year"])
        if d and d <= end:
            out.append({"date": d, "kind": "reminder", "label": r["title"],
                        "reminder_id": r["id"], "group_id": r["group_id"]})

    out.sort(key=lambda e: (e["date"], e["label"]))
    for e in out:
        e["in_days"] = (e["date"] - today).days
    return out


def stamp_of(h) -> tuple[str, int]:
    """Initial and a stable color slot (0-5) for a household's stamp."""
    name = (h["name"] or "?").strip()
    letter = next((c for c in name if c.isalpha()), "?").upper()
    return letter, h["id"] % 6
