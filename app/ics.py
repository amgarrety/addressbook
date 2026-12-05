"""iCalendar feed: birthdays, important dates and reminders (RFC 5545)."""
from datetime import datetime, timedelta, timezone

from .logic import short_name, safe_date


def _esc(s: str) -> str:
    return (s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _fold(line: str) -> str:
    out, b = [], line.encode()
    while len(b) > 75:
        cut = 75 if not out else 74
        while (b[cut] & 0xC0) == 0x80:  # don't split a UTF-8 sequence
            cut -= 1
        out.append(b[:cut].decode())
        b = b[cut:]
    out.append(b.decode())
    return "\r\n ".join(out)


def _event(uid, summary, start, yearly, description="", alarm_days=None, stamp=""):
    end = start + timedelta(days=1)
    lines = [
        "BEGIN:VEVENT",
        f"UID:{uid}@people",
        f"DTSTAMP:{stamp}",
        f"DTSTART;VALUE=DATE:{start:%Y%m%d}",
        f"DTEND;VALUE=DATE:{end:%Y%m%d}",
        f"SUMMARY:{_esc(summary)}",
        "TRANSP:TRANSPARENT",
    ]
    if yearly:
        lines.append("RRULE:FREQ=YEARLY")
    if description:
        lines.append(f"DESCRIPTION:{_esc(description)}")
    if alarm_days is not None:
        lines += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{_esc(summary)}",
                  f"TRIGGER:-P{alarm_days}D" if alarm_days else "TRIGGER:PT9H", "END:VALARM"]
    lines.append("END:VEVENT")
    return lines


FEEDS = {
    "birthdays": "People: Birthdays",   # people and pets
    "dates": "People: Anniversaries & dates",
    "reminders": "People: To-do",
}


def build_calendar(db, base_url: str = "", kinds=None) -> str:
    kinds = set(kinds or FEEDS)
    name = FEEDS[next(iter(kinds))] if len(kinds) == 1 else "People"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//garrety//people//EN",
             "CALSCALE:GREGORIAN", f"X-WR-CALNAME:{name}", "X-PUBLISHED-TTL:PT6H"]

    for m in ([] if "birthdays" not in kinds else db.execute(
        """SELECT m.* FROM members m JOIN households h ON h.id = m.household_id
           WHERE m.archived = 0 AND h.archived = 0 AND m.birth_month IS NOT NULL AND m.birth_day IS NOT NULL"""
    )):
        # Year-unknown birthdays start in 2000 (a leap year, so Feb 29 is valid).
        start = safe_date(m["birth_year"] or 2000, m["birth_month"], m["birth_day"])
        icon = "🐾" if m["kind"] == "pet" else "🎂"
        lines += _event(f"member-{m['id']}", f"{icon} {short_name(m)}'s birthday", start, True,
                        f"{base_url}/households/{m['household_id']}", stamp=stamp)

    for d in ([] if "dates" not in kinds else db.execute(
        """SELECT d.*, h.name AS hname, m.first_name, m.last_name FROM important_dates d
           JOIN households h ON h.id = d.household_id LEFT JOIN members m ON m.id = d.member_id
           WHERE h.archived = 0"""
    )):
        who = " ".join(p for p in (d["first_name"], d["last_name"]) if p) or d["hname"]
        start = safe_date(d["year"] or 2000, d["month"], d["day"])
        lines += _event(f"date-{d['id']}", f"{who}: {d['label']}", start, True,
                        f"{base_url}/households/{d['household_id']}", stamp=stamp)

    for r in ([] if "reminders" not in kinds else db.execute("SELECT * FROM reminders WHERE active = 1")):
        start = safe_date(r["year"] or 2000, r["month"], r["day"])
        desc = r["notes"] or ""
        if r["group_id"]:
            desc = (desc + "\n" if desc else "") + f"List: {base_url}/groups/{r['group_id']}"
        lines += _event(f"reminder-{r['id']}", f"📌 {r['title']}", start, not r["year"], desc,
                        alarm_days=r["lead_days"], stamp=stamp)

    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(l) for l in lines) + "\r\n"
