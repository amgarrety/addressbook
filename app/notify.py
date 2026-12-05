"""Daily push notifications via ntfy and/or a JSON webhook (e.g. a Home Assistant webhook trigger)."""
import asyncio
import logging
import os
from datetime import date, datetime, timedelta

import httpx

from .db import get_db, meta_get, meta_set
from .logic import next_occurrence, upcoming_events

log = logging.getLogger("people.notify")

NTFY_URL = os.environ.get("NTFY_URL")            # e.g. https://ntfy.sh/garrety-people-xyz
NTFY_TOKEN = os.environ.get("NTFY_TOKEN")
WEBHOOK_URL = os.environ.get("NOTIFY_WEBHOOK_URL")  # POSTs {"title": ..., "message": ...}
NOTIFY_HOUR = int(os.environ.get("NOTIFY_HOUR", "8"))
BIRTHDAY_LEAD_DAYS = int(os.environ.get("BIRTHDAY_LEAD_DAYS", "3"))
BASE_URL = os.environ.get("BASE_URL", "")


def todays_messages(db, today: date) -> list[str]:
    msgs = []
    for r in db.execute("SELECT * FROM reminders WHERE active = 1"):
        occ = next_occurrence(r["month"], r["day"], today, r["year"])
        if occ is None:
            continue
        if (occ - today).days == r["lead_days"] or (occ == today and r["lead_days"]):
            when = "today" if occ == today else f"on {occ:%a %b %-d}"
            line = f"📌 {r['title']} {when}"
            if r["group_id"] and BASE_URL:
                line += f" — {BASE_URL}/groups/{r['group_id']}"
            msgs.append(line)
    for e in upcoming_events(db, today, BIRTHDAY_LEAD_DAYS):
        if e["kind"] == "reminder":
            continue
        if e["in_days"] in (0, BIRTHDAY_LEAD_DAYS):
            when = "today" if e["in_days"] == 0 else f"in {e['in_days']} days"
            msgs.append(f"{e['label']} {when}")
    return msgs


async def send(title: str, message: str):
    async with httpx.AsyncClient(timeout=15) as client:
        if NTFY_URL:
            headers = {"Title": title.encode("utf-8").decode("latin-1", "ignore") or "People",
                       "Tags": "calendar"}
            if NTFY_TOKEN:
                headers["Authorization"] = f"Bearer {NTFY_TOKEN}"
            if BASE_URL:
                headers["Click"] = BASE_URL
            await client.post(NTFY_URL, content=message.encode(), headers=headers)
        if WEBHOOK_URL:
            await client.post(WEBHOOK_URL, json={"title": title, "message": message})


async def run_once(force=False) -> list[str]:
    today = date.today()
    with get_db() as db:
        if not force and meta_get(db, "last_notify") == today.isoformat():
            return []
        msgs = todays_messages(db, today)
        meta_set(db, "last_notify", today.isoformat())
    if msgs and (NTFY_URL or WEBHOOK_URL):
        try:
            await send("People: reminders", "\n".join(msgs))
        except Exception:
            log.exception("notification failed")
    return msgs


async def scheduler():
    if not (NTFY_URL or WEBHOOK_URL):
        log.info("No NTFY_URL / NOTIFY_WEBHOOK_URL set; push notifications disabled")
    while True:
        now = datetime.now()
        if now.hour >= NOTIFY_HOUR:
            await run_once()
        nxt = (now + timedelta(days=1 if now.hour >= NOTIFY_HOUR else 0)).replace(
            hour=NOTIFY_HOUR, minute=0, second=5, microsecond=0)
        await asyncio.sleep(max(60, (nxt - datetime.now()).total_seconds()))
