"""Background street-name check for saved addresses, typed or scanned.

Every address is queued when it's created or edited (and existing ones once, after upgrading).
The check compares the street with the Census street list for its ZIP and stores either nothing
(it matches) or suggestions the household page offers as "Did you mean…". It never changes an
address by itself. New counties are fetched one at a time with a pause, to stay well under the
Census firewall's limits.
"""
import asyncio
import json
import logging

from . import streets
from .db import get_db

log = logging.getLogger("people.addrcheck")

PAUSE_AFTER_FETCH = 6      # seconds after a check that downloaded a new county
RETRY_UNAVAILABLE = 300    # seconds to wait when Census couldn't be reached


def check_one(address_id: int) -> str:
    with get_db() as db:
        a = db.execute("SELECT * FROM addresses WHERE id = ?", (address_id,)).fetchone()
    if not a:
        return "gone"
    if not a["is_current"]:
        result = {"status": "skip"}
    else:
        result = streets.correct(a["line1"] or "", a["postal_code"] or "")
    status = result["status"]
    if status == "unavailable":
        return status  # stays queued; tried again later
    suggestions = None
    if status == "corrected":
        suggestions = [result["line1"]]
    elif status == "unsure":
        suggestions = [s["line1"] for s in result.get("suggestions", [])] or None
    with get_db() as db:
        db.execute("""UPDATE addresses SET street_status = ?, street_suggestion = ?, street_queued = 0
                      WHERE id = ?""", (status, json.dumps(suggestions) if suggestions else None, address_id))
    return status


def queue(db, address_id: int):
    db.execute("UPDATE addresses SET street_queued = 1, street_status = NULL, street_suggestion = NULL WHERE id = ?",
               (address_id,))


def next_queued():
    with get_db() as db:
        row = db.execute("""SELECT id FROM addresses WHERE street_queued = 1
                            ORDER BY is_current DESC, id LIMIT 1""").fetchone()
    return row["id"] if row else None


async def worker():
    while True:
        aid = next_queued()
        if aid is None:
            await asyncio.sleep(5)
            continue
        before = streets.stored_counties()
        try:
            status = await asyncio.to_thread(check_one, aid)
        except Exception:
            log.exception("street check failed for address %s", aid)
            with get_db() as db:  # don't retry a broken row forever
                db.execute("UPDATE addresses SET street_queued = 0, street_status = 'error' WHERE id = ?", (aid,))
            status = "error"
        if status == "unavailable":
            await asyncio.sleep(RETRY_UNAVAILABLE)
        elif streets.stored_counties() > before:
            await asyncio.sleep(PAUSE_AFTER_FETCH)
        else:
            await asyncio.sleep(0.2)
