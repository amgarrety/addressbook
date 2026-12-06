import asyncio
import csv
import io
import json
import logging
import os
import sqlite3
import sys
import tempfile
from contextlib import asynccontextmanager
from datetime import date
from urllib.parse import quote, urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import addrcheck, addrparse, check, envelope, google_addr, importer, logic, notify, ocr, streets, usps, version
from .auth import ROLES, check_password, ensure_initial_user, get_secret, has_password, hash_password, throttle
from .db import DB_PATH, get_db, init_db, meta_get, meta_set
from .ics import FEEDS, build_calendar

logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(levelname)s:     %(name)s: %(message)s")
HERE = os.path.dirname(__file__)
BASE_URL = os.environ.get("BASE_URL", "").rstrip("/")
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "1") == "1"
PUBLIC_PATHS = ("/login", "/static/", "/calendar.ics", "/healthz", "/favicon.ico")
ADMIN_PATHS = ("/settings", "/import-undo")  # everything on the Settings page

init_db()
ensure_initial_user()
ICS_TOKEN = get_secret("ics_token", "ICS_TOKEN")


@asynccontextmanager
async def lifespan(app):
    tasks = [asyncio.create_task(notify.scheduler()), asyncio.create_task(usps.worker()),
             asyncio.create_task(addrcheck.worker())]
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
templates = Jinja2Templates(directory=os.path.join(HERE, "templates"))
templates.env.globals.update(
    person_name=logic.person_name, other_names=logic.other_names, short_name=logic.short_name, format_address=logic.format_address,
    mailing_name=logic.mailing_name, fmt_md=logic.fmt_md, stamp_of=logic.stamp_of, this_year=lambda: date.today().year,
)
app.mount("/static", StaticFiles(directory=os.path.join(HERE, "static")), name="static")


# ---------- middleware: auth + same-origin check on writes ----------

@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    if request.method == "POST":
        origin = request.headers.get("origin") or request.headers.get("referer")
        if origin and urlparse(origin).netloc != request.headers.get("host"):
            return PlainTextResponse("Cross-origin request blocked", status_code=403)
    request.state.role = None
    if path.startswith(PUBLIC_PATHS):
        return await call_next(request)
    uid = request.session.get("uid")
    if uid:
        with get_db() as db:
            u = db.execute("SELECT role, pw_version FROM users WHERE id = ?", (uid,)).fetchone()
        if not u or u["pw_version"] != request.session.get("pv", 0):
            request.session.clear()   # account removed or its password reset: sign in again
            uid = None
        else:
            request.session["role"] = request.state.role = u["role"]
    if not uid:
        nxt = path + (f"?{request.url.query}" if request.url.query else "")
        dest = f"/login?next={quote(nxt)}" if request.method == "GET" and path != "/" else "/login"
        return RedirectResponse(dest, status_code=303)
    if path.startswith(ADMIN_PATHS) and request.state.role != "admin":
        return go("/", request, "Settings are only available to admins.", error=True)
    return await call_next(request)


# Added after `guard` so it wraps it (outermost) and the session is available inside.
app.add_middleware(SessionMiddleware, secret_key=get_secret("session_secret", "SECRET_KEY"),
                   session_cookie="people_session", max_age=60 * 60 * 24 * 30,
                   same_site="lax", https_only=COOKIE_SECURE)


# ---------- helpers ----------

def val(form, key):
    v = form.get(key)
    v = v.strip() if isinstance(v, str) else v
    return v or None


def num(form, key):
    v = val(form, key)
    try:
        return int(v) if v is not None else None
    except ValueError:
        return None


def render(request, name, **ctx):
    ctx["flash"] = request.session.pop("flash", None)
    ctx["user"] = request.session.get("username")
    ctx["is_admin"] = getattr(request.state, "role", None) == "admin"
    ctx["app_version"], ctx["app_version_detail"] = version.label(), version.detail()
    return templates.TemplateResponse(request, name, ctx)


def go(url, request=None, msg=None, error=False):
    if request is not None and msg:
        request.session["flash"] = {"text": msg, "error": error}
    return RedirectResponse(url, status_code=303)


def one(db, sql, *args):
    row = db.execute(sql, args).fetchone()
    if row is None:
        raise HTTPException(404)
    return row


def client_ip(request):
    return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")


def group_style(db, group_id) -> sqlite3.Row:
    """The envelope style a group uses: its own choice, or the first style."""
    g = db.execute("SELECT envelope_style_id FROM groups WHERE id=?", (group_id,)).fetchone()
    s = g and g["envelope_style_id"] and db.execute("SELECT * FROM envelope_styles WHERE id=?",
                                                    (g["envelope_style_id"],)).fetchone()
    return s or db.execute("SELECT * FROM envelope_styles ORDER BY sort_order, id LIMIT 1").fetchone()


def group_rows(db, group_id, include_archived=False):
    """Households in a group with their current address, active members and envelope name."""
    style = group_style(db, group_id)
    hs = db.execute(
        f"""SELECT h.* FROM households h JOIN group_members g ON g.household_id = h.id
            WHERE g.group_id = ? {'' if include_archived else 'AND h.archived = 0'}
            ORDER BY h.name COLLATE NOCASE""", (group_id,)).fetchall()
    rows = []
    for h in hs:
        addr = db.execute("SELECT * FROM addresses WHERE household_id = ? AND is_current = 1",
                          (h["id"],)).fetchone()
        members = db.execute("SELECT * FROM members WHERE household_id = ? AND archived = 0 "
                             "ORDER BY kind, sort_order, id", (h["id"],)).fetchall()
        rows.append({"h": h, "addr": addr, "members": members,
                     "envelope": envelope.render(style["template"], h, members) if style else logic.mailing_name(h)})
    return rows


# ---------- auth ----------

@app.get("/favicon.ico")
def favicon():
    return RedirectResponse("/static/icon.svg", status_code=301)


@app.get("/healthz")
def healthz():
    return {"ok": True, "version": version.BUILD or "dev", "commit": version.COMMIT, "built": version.BUILT}


def safe_next(nxt: str | None) -> str:
    """Only same-site paths, so the login page can't be used to bounce someone elsewhere."""
    return nxt if nxt and nxt.startswith("/") and not nxt.startswith(("//", "/\\")) else "/"


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    with get_db() as db:
        no_users = db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
    return render(request, "login.html", no_users=no_users, next=safe_next(next))


@app.post("/login")
async def login(request: Request):
    ip = client_ip(request)
    form = await request.form()
    back = "/login?next=" + quote(safe_next(form.get("next")))
    if throttle.locked(ip):
        return go(back, request, "Too many failed attempts. Try again in 15 minutes.", error=True)
    username = (val(form, "username") or "").lower()
    with get_db() as db:
        u = db.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    if u and not has_password(u):   # first sign-in: they choose their password
        request.session.clear()
        request.session.update(setup_uid=u["id"], setup_next=safe_next(form.get("next")),
                               setup_frag=str(form.get("frag") or "")[:8000])
        return go("/login/setup")
    if not u or not check_password(form.get("password", ""), u["password_hash"]):
        throttle.fail(ip)
        return go(back, request, "Wrong username or password.", error=True)
    throttle.clear(ip)
    sign_in(request, u)
    # Keep a "#scan=..." fragment from the iPhone Shortcut across sign-in (fragments never reach the server otherwise).
    frag = str(form.get("frag") or "")
    frag = frag if frag.startswith("#scan=") and len(frag) < 8000 else ""
    return go(safe_next(form.get("next")) + frag)


def sign_in(request: Request, u):
    request.session.clear()
    request.session.update(uid=u["id"], username=u["username"], pv=u["pw_version"], role=u["role"])


def password_problem(new: str, again: str | None = None) -> str | None:
    if len(new) < 10:
        return "Use at least 10 characters."
    if again is not None and new != again:
        return "The two passwords don't match."
    return None


@app.get("/login/setup", response_class=HTMLResponse)
def setup_page(request: Request):
    with get_db() as db:
        u = db.execute("SELECT * FROM users WHERE id = ?", (request.session.get("setup_uid"),)).fetchone()
    if not u or has_password(u):
        return go("/login")
    return render(request, "setup_password.html", setup_user=u["username"])


@app.post("/login/setup")
async def setup_password(request: Request):
    form = await request.form()
    with get_db() as db:
        u = db.execute("SELECT * FROM users WHERE id = ?", (request.session.get("setup_uid"),)).fetchone()
        if not u or has_password(u):   # someone else got there first, or it was set meanwhile
            request.session.clear()
            return go("/login", request, "That account already has a password.", error=True)
        problem = password_problem(form.get("new", ""), form.get("again", ""))
        if problem:
            return go("/login/setup", request, problem, error=True)
        db.execute("UPDATE users SET password_hash = ?, pw_version = pw_version + 1 WHERE id = ?",
                   (hash_password(form["new"]), u["id"]))
        u = db.execute("SELECT * FROM users WHERE id = ?", (u["id"],)).fetchone()
    nxt, frag = request.session.get("setup_next") or "/", request.session.get("setup_frag") or ""
    sign_in(request, u)
    frag = frag if frag.startswith("#scan=") else ""
    request.session["flash"] = {"text": "Password set. You're signed in.", "error": False}
    return go(safe_next(nxt) + frag)


# ---------- your account (everyone) ----------

@app.get("/account", response_class=HTMLResponse)
def account_page(request: Request):
    with get_db() as db:
        u = one(db, "SELECT * FROM users WHERE id = ?", request.session["uid"])
    return render(request, "account.html", me=u)


@app.post("/account/password")
async def account_password(request: Request):
    form = await request.form()
    with get_db() as db:
        u = one(db, "SELECT * FROM users WHERE id=?", request.session["uid"])
        if not check_password(form.get("current", ""), u["password_hash"]):
            return go("/account", request, "Current password is wrong.", error=True)
        problem = password_problem(form.get("new", ""))
        if problem:
            return go("/account", request, problem, error=True)
        db.execute("UPDATE users SET password_hash=?, pw_version = pw_version + 1 WHERE id=?",
                   (hash_password(form["new"]), u["id"]))
        u = db.execute("SELECT * FROM users WHERE id = ?", (u["id"],)).fetchone()
    sign_in(request, u)   # other devices are signed out; this one stays in
    return go("/account", request, "Password changed. Other devices will need to sign in again.")


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return go("/login")


# ---------- dashboard & search ----------

@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    with get_db() as db:
        events = logic.upcoming_events(db, date.today(), 45)
        counts = {
            "households": db.execute("SELECT COUNT(*) FROM households WHERE archived = 0").fetchone()[0],
            "people": db.execute("SELECT COUNT(*) FROM members m JOIN households h ON h.id=m.household_id "
                                 "WHERE m.archived=0 AND h.archived=0 AND kind='person'").fetchone()[0],
            "pets": db.execute("SELECT COUNT(*) FROM members m JOIN households h ON h.id=m.household_id "
                               "WHERE m.archived=0 AND h.archived=0 AND kind='pet'").fetchone()[0],
        }
        no_address = db.execute(
            """SELECT h.* FROM households h WHERE h.archived = 0 AND NOT EXISTS
               (SELECT 1 FROM addresses a WHERE a.household_id = h.id AND a.is_current = 1)
               ORDER BY h.name COLLATE NOCASE""").fetchall()
        followup = db.execute("SELECT * FROM households WHERE archived = 0 AND followup_since IS NOT NULL "
                              "ORDER BY followup_since, name COLLATE NOCASE").fetchall()
        review = db.execute(
            """SELECT h.*, a.usps_status, a.usps_suggestion, a.street_status, a.street_suggestion FROM addresses a JOIN households h ON h.id = a.household_id
               WHERE h.archived = 0 AND a.is_current = 1
                 AND (a.usps_suggestion IS NOT NULL OR a.usps_status IN ('N', 'S', 'D', 'none')
                      OR a.street_suggestion IS NOT NULL OR a.street_status = 'unknown')
               ORDER BY h.name COLLATE NOCASE""").fetchall()
        checking = db.execute("SELECT COUNT(*) FROM addresses a JOIN households h ON h.id = a.household_id "
                              "WHERE h.archived = 0 AND a.is_current = 1 AND (a.usps_queued = 1 OR a.street_queued = 1)"
                              ).fetchone()[0]
    return render(request, "dashboard.html", events=events, counts=counts, no_address=no_address, review=review,
                  followup=followup, checking=checking)


@app.get("/households", response_class=HTMLResponse)
def households(request: Request, q: str = "", archived: int = 0, search: int = 0):
    like = f"%{q.strip()}%"
    with get_db() as db:
        rows = db.execute(
            """SELECT DISTINCT h.* FROM households h
               LEFT JOIN members m ON m.household_id = h.id
               LEFT JOIN addresses a ON a.household_id = h.id
               WHERE h.archived = ? AND (? = '%%' OR h.name LIKE ? OR h.mailing_name LIKE ?
                 OR m.first_name LIKE ? OR m.last_name LIKE ? OR m.other_names LIKE ? OR m.nickname LIKE ?
                 OR a.city LIKE ? OR a.line1 LIKE ?)
               ORDER BY h.name COLLATE NOCASE""",
            (archived, like, like, like, like, like, like, like, like, like)).fetchall()
        items = []
        for h in rows:
            members = db.execute("SELECT * FROM members WHERE household_id=? AND archived=0 "
                                 "ORDER BY kind, sort_order, id", (h["id"],)).fetchall()
            addr = db.execute("SELECT * FROM addresses WHERE household_id=? AND is_current=1",
                              (h["id"],)).fetchone()
            items.append({"h": h, "members": members, "addr": addr})
    return render(request, "households.html", items=items, q=q, archived=archived, search=search)


# ---------- households ----------

@app.get("/households/new", response_class=HTMLResponse)
def household_new_page(request: Request):
    with get_db() as db:
        groups = db.execute("SELECT * FROM groups ORDER BY name COLLATE NOCASE").fetchall()
    return render(request, "household_new.html", groups=groups)


@app.post("/households/new")
async def household_new(request: Request):
    """One-screen quick add: household, first person, address, groups."""
    form = await request.form()
    name = val(form, "name")
    if not name:
        return go("/households/new", request, "Household name is required.", error=True)
    with get_db() as db:
        cur = db.execute("INSERT INTO households(name, mailing_name, notes) VALUES (?,?,?)",
                         (name, val(form, "mailing_name"), val(form, "household_notes")))
        hid = cur.lastrowid
        if val(form, "line1"):
            db.execute("""INSERT INTO addresses(household_id, line1, line2, city, state, postal_code,
                          country, is_current, start_date, notes) VALUES (?,?,?,?,?,?,?,1,?,?)""",
                       (hid, val(form, "line1"), val(form, "line2"), val(form, "city"),
                        val(form, "state"), val(form, "postal_code"), val(form, "country") or "USA",
                        date.today().isoformat(), val(form, "notes")))
            usps.queue(db, db.execute("SELECT last_insert_rowid()").fetchone()[0],
                       force=form.get("usps_pending") == "1")
        for gid in form.getlist("groups"):
            db.execute("INSERT OR IGNORE INTO group_members VALUES (?, ?)", (int(gid), hid))
        people = pets = 0
        types = form.getlist("person_type")
        for i, (first, last) in enumerate(zip(form.getlist("person_first"), form.getlist("person_last"))):
            first, last = " ".join(str(first).split()), " ".join(str(last).split())
            kind = types[i] if i < len(types) and types[i] in ("adult", "child", "pet") else "adult"
            if not first:
                continue
            if kind == "pet":
                db.execute("INSERT INTO members(household_id, kind, first_name, sort_order) VALUES (?, 'pet', ?, ?)",
                           (hid, first, i))
                pets += 1
            else:
                db.execute("INSERT INTO members(household_id, kind, first_name, last_name, age_group, sort_order) "
                           "VALUES (?, 'person', ?, ?, ?, ?)", (hid, first, last or None, kind, i))
                people += 1
    who = " and ".join(x for x in (f"{people} {'person' if people == 1 else 'people'}" if people else "",
                                   f"{pets} pet{'s' if pets != 1 else ''}" if pets else "") if x)
    return go(f"/households/{hid}", request, f"Household added with {who}." if who else "Household added.")


@app.get("/households/{hid}", response_class=HTMLResponse)
def household_detail(request: Request, hid: int):
    with get_db() as db:
        h = one(db, "SELECT * FROM households WHERE id = ?", hid)
        members = db.execute("SELECT * FROM members WHERE household_id=? ORDER BY archived, kind, "
                             "sort_order, id", (hid,)).fetchall()
        addresses = db.execute("SELECT * FROM addresses WHERE household_id=? "
                               "ORDER BY is_current DESC, COALESCE(end_date, '9999') DESC, id DESC",
                               (hid,)).fetchall()
        dates = db.execute("""SELECT d.*, m.first_name, m.last_name FROM important_dates d
                              LEFT JOIN members m ON m.id = d.member_id WHERE d.household_id=?
                              ORDER BY d.month, d.day""", (hid,)).fetchall()
        groups = db.execute("""SELECT g.*, EXISTS(SELECT 1 FROM group_members gm WHERE gm.group_id=g.id
                               AND gm.household_id=?) AS member FROM groups g ORDER BY g.name COLLATE NOCASE""",
                            (hid,)).fetchall()
        others = db.execute("SELECT id, name FROM households WHERE id != ? AND archived = 0 "
                            "ORDER BY name COLLATE NOCASE", (hid,)).fetchall()
        cards = db.execute("""SELECT c.*, g.name AS group_name FROM card_log c JOIN groups g ON g.id=c.group_id
                              WHERE c.household_id=? AND (c.sent=1 OR c.received=1)
                              ORDER BY c.year DESC, g.name""", (hid,)).fetchall()
        active = [m for m in members if not m["archived"]]
        envelopes = []
        for g in groups:
            if g["member"]:
                st = group_style(db, g["id"])
                envelopes.append((g["name"], envelope.render(st["template"], h, active) if st else logic.mailing_name(h)))
    suggestions = {a["id"]: json.loads(a["usps_suggestion"]) for a in addresses if a["usps_suggestion"]}
    street_options = {a["id"]: json.loads(a["street_suggestion"]) for a in addresses if a["street_suggestion"]}
    return render(request, "household.html", h=h, members=members, addresses=addresses,
                  dates=dates, groups=groups, cards=cards, others=others, suggestions=suggestions, street_options=street_options,
                  usps_on=usps.configured(), dpv=usps.DPV_MEANING, envelopes=envelopes)


@app.post("/households/{hid}/edit")
async def household_edit(request: Request, hid: int):
    form = await request.form()
    if not val(form, "name"):
        return go(f"/households/{hid}", request, "Name is required.", error=True)
    with get_db() as db:
        db.execute("UPDATE households SET name=?, mailing_name=?, notes=?, updated_at=CURRENT_TIMESTAMP "
                   "WHERE id=?", (val(form, "name"), val(form, "mailing_name"), val(form, "notes"), hid))
    return go(f"/households/{hid}", request, "Saved.")


@app.post("/households/{hid}/archive")
async def household_archive(request: Request, hid: int):
    form = await request.form()
    flag = 1 if form.get("archived") == "1" else 0
    with get_db() as db:
        db.execute("UPDATE households SET archived=?, updated_at=CURRENT_TIMESTAMP WHERE id=?", (flag, hid))
    return go(f"/households/{hid}", request, "Household archived." if flag else "Household restored.")


@app.post("/households/{hid}/delete")
def household_delete(request: Request, hid: int):
    with get_db() as db:
        h = one(db, "SELECT * FROM households WHERE id=?", hid)
        db.execute("DELETE FROM households WHERE id=?", (hid,))
    return go("/households", request, f"Deleted {h['name']}.")


@app.post("/households/{hid}/followup")
async def household_followup(request: Request, hid: int):
    """Mark a household as possibly out of date (keeping what's on file) or as up to date again."""
    form = await request.form()
    with get_db() as db:
        h = one(db, "SELECT * FROM households WHERE id=?", hid)
        if form.get("action") == "clear":
            db.execute("UPDATE households SET followup_since=NULL, followup_note=NULL WHERE id=?", (hid,))
            msg = "Marked as up to date."
        else:
            db.execute("UPDATE households SET followup_since=COALESCE(followup_since, ?), followup_note=? WHERE id=?",
                       (date.today().isoformat(), val(form, "note"), hid))
            msg = ("Note updated." if h["followup_since"] else
                   "Marked as out of date. Everything on file is kept, and lists will flag it until it's updated.")
    return go(f"/households/{hid}", request, msg)


@app.post("/households/{hid}/merge")
async def household_merge(request: Request, hid: int):
    """Fold this household into another: its people, pets, dates, groups and card history move over,
    its addresses join the other's history, and this one is removed."""
    form = await request.form()
    target = num(form, "into")
    if not target or target == hid:
        return go(f"/households/{hid}", request, "Pick the household to combine with.", error=True)
    with get_db() as db:
        src = one(db, "SELECT * FROM households WHERE id=?", hid)
        dst = one(db, "SELECT * FROM households WHERE id=?", target)
        before = [dict(r) for r in db.execute("SELECT first_name AS first, last_name AS last FROM members "
                                              "WHERE household_id=? AND archived=0 AND kind='person' ORDER BY id", (target,))]
        db.execute("UPDATE members SET household_id=? WHERE household_id=?", (target, hid))
        db.execute("UPDATE important_dates SET household_id=? WHERE household_id=?", (target, hid))
        db.execute("INSERT OR IGNORE INTO group_members SELECT group_id, ? FROM group_members WHERE household_id=?",
                   (target, hid))
        for c in db.execute("SELECT * FROM card_log WHERE household_id=?", (hid,)).fetchall():
            db.execute("""INSERT INTO card_log(group_id, household_id, year, sent, received) VALUES (?,?,?,?,?)
                          ON CONFLICT(group_id, household_id, year) DO UPDATE SET
                          sent = MAX(sent, excluded.sent), received = MAX(received, excluded.received)""",
                       (c["group_id"], target, c["year"], c["sent"], c["received"]))
        have = [dict(a) for a in db.execute("SELECT * FROM addresses WHERE household_id=?", (target,))]
        has_current = any(a["is_current"] for a in have)
        today = date.today().isoformat()
        for a in db.execute("SELECT * FROM addresses WHERE household_id=?", (hid,)).fetchall():
            if any(importer.same_address(dict(a), b) for b in have):
                continue                       # already on file there
            keep_current = a["is_current"] and not has_current
            note = f"From {src['name']}"
            db.execute("UPDATE addresses SET household_id=?, is_current=?, end_date=?, notes=? WHERE id=?",
                       (target, 1 if keep_current else 0,
                        a["end_date"] or (None if keep_current or not a["is_current"] else today),
                        a["notes"] or (None if keep_current else note), a["id"]))
            has_current = has_current or keep_current
        notes = "\n\n".join(n for n in (dst["notes"], src["notes"]) if n)
        name = dst["name"]
        after = [dict(r) for r in db.execute("SELECT first_name AS first, last_name AS last FROM members "
                                             "WHERE household_id=? AND archived=0 AND kind='person' ORDER BY id", (target,))]
        if before and name == importer.propose_name(before) and len(after) > len(before):
            name = importer.propose_name(after)     # "Holland, Ross" becomes "Holland, Ross & Emily"
        mailing = dst["mailing_name"] or importer.family_name(after) or None
        db.execute("UPDATE households SET name=?, mailing_name=?, notes=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                   (name, mailing, notes or None, target))
        db.execute("DELETE FROM households WHERE id=?", (hid,))
    return go(f"/households/{target}", request, f"Combined {src['name']} into {name}.")


@app.post("/households/{hid}/groups")
async def household_groups(request: Request, hid: int):
    form = await request.form()
    with get_db() as db:
        db.execute("DELETE FROM group_members WHERE household_id=?", (hid,))
        for gid in form.getlist("groups"):
            db.execute("INSERT OR IGNORE INTO group_members VALUES (?, ?)", (int(gid), hid))
    if request.headers.get("x-autosave"):
        return JSONResponse({"ok": True})
    return go(f"/households/{hid}", request, "Groups updated.")


# ---------- members (people & pets) ----------

MEMBER_FIELDS = ("kind", "first_name", "middle_name", "last_name", "nickname", "species",
                 "email", "phone", "notes")


def member_values(form):
    v = {k: val(form, k) for k in MEMBER_FIELDS}
    v["kind"] = "pet" if v["kind"] == "pet" else "person"
    names = []
    for n in form.getlist("other_names"):
        n = " ".join(str(n).split())
        if n and n.lower() not in (x.lower() for x in names):
            names.append(n)
    v["other_names"] = "\n".join(names) or None
    v["age_group"] = form.get("age_group") if v["kind"] == "person" and form.get("age_group") in ("adult", "child") else None
    v["birth_month"], v["birth_day"], v["birth_year"] = num(form, "birth_month"), num(form, "birth_day"), num(form, "birth_year")
    if not (v["birth_month"] and v["birth_day"]):
        v["birth_month"] = v["birth_day"] = v["birth_year"] = None
    return v


@app.get("/households/{hid}/members/new", response_class=HTMLResponse)
def member_new_page(request: Request, hid: int, kind: str = "person", past: int = 0):
    with get_db() as db:
        h = one(db, "SELECT * FROM households WHERE id=?", hid)
    return render(request, "member_form.html", h=h, m=None, kind=kind, past=bool(past))


@app.post("/households/{hid}/members/new")
async def member_new(request: Request, hid: int):
    form = await request.form()
    v = member_values(form)
    if not v["first_name"]:
        return go(f"/households/{hid}/members/new?kind={v['kind']}", request, "First name is required.", error=True)
    if form.get("past") == "1":   # a past member, added for the record
        v["archived"], v["archived_reason"], v["archived_date"] = 1, val(form, "reason") or "Other", val(form, "past_date")
    with get_db() as db:
        one(db, "SELECT id FROM households WHERE id=?", hid)
        cols = ", ".join(v)
        db.execute(f"INSERT INTO members(household_id, {cols}) VALUES (?, {', '.join('?' * len(v))})",
                   (hid, *v.values()))
    if form.get("another"):
        return go(f"/households/{hid}/members/new?kind={v['kind']}", request, f"Added {v['first_name']}.")
    return go(f"/households/{hid}", request, f"Added {v['first_name']}.")


@app.get("/members/{mid}/edit", response_class=HTMLResponse)
def member_edit_page(request: Request, mid: int):
    with get_db() as db:
        m = one(db, "SELECT * FROM members WHERE id=?", mid)
        h = one(db, "SELECT * FROM households WHERE id=?", m["household_id"])
        others = db.execute("SELECT * FROM households WHERE id != ? AND archived = 0 ORDER BY name COLLATE NOCASE",
                            (h["id"],)).fetchall()
    return render(request, "member_form.html", h=h, m=m, kind=m["kind"], others=others)


@app.post("/members/{mid}/edit")
async def member_edit(request: Request, mid: int):
    form = await request.form()
    v = member_values(form)
    with get_db() as db:
        m = one(db, "SELECT * FROM members WHERE id=?", mid)
        if not v["first_name"]:
            return go(f"/members/{mid}/edit", request, "First name is required.", error=True)
        sets = ", ".join(f"{k}=?" for k in v)
        db.execute(f"UPDATE members SET {sets} WHERE id=?", (*v.values(), mid))
    return go(f"/households/{m['household_id']}", request, "Saved.")


@app.post("/members/{mid}/archive")
async def member_archive(request: Request, mid: int):
    form = await request.form()
    with get_db() as db:
        m = one(db, "SELECT * FROM members WHERE id=?", mid)
        if form.get("restore"):
            db.execute("UPDATE members SET archived=0, archived_reason=NULL, archived_date=NULL WHERE id=?", (mid,))
            msg = f"Restored {m['first_name']}."
        else:
            db.execute("UPDATE members SET archived=1, archived_reason=?, archived_date=? WHERE id=?",
                       (val(form, "reason") or "Archived", val(form, "date") or date.today().isoformat(), mid))
            msg = f"Archived {m['first_name']}."
    return go(f"/households/{m['household_id']}", request, msg)


@app.post("/members/{mid}/move")
async def member_move(request: Request, mid: int):
    """Move someone to another household (e.g. a kid moves out and starts their own)."""
    form = await request.form()
    with get_db() as db:
        m = one(db, "SELECT * FROM members WHERE id=?", mid)
        target = num(form, "household_id")
        if not target and val(form, "new_household"):
            target = db.execute("INSERT INTO households(name) VALUES (?)", (val(form, "new_household"),)).lastrowid
        if not target:
            return go(f"/members/{mid}/edit", request, "Pick a household or name a new one.", error=True)
        one(db, "SELECT id FROM households WHERE id=?", target)
        db.execute("UPDATE members SET household_id=? WHERE id=?", (target, mid))
        db.execute("UPDATE important_dates SET household_id=? WHERE member_id=?", (target, mid))
    return go(f"/households/{target}", request, f"Moved {m['first_name']}.")


@app.post("/members/{mid}/delete")
async def member_delete(request: Request, mid: int):
    form = await request.form()
    with get_db() as db:
        m = one(db, "SELECT * FROM members WHERE id=?", mid)
        db.execute("DELETE FROM members WHERE id=?", (mid,))
        emptied = form.get("delete_empty") == "1" and not db.execute(
            "SELECT 1 FROM members WHERE household_id=?", (m["household_id"],)).fetchone()
        if emptied:
            db.execute("DELETE FROM households WHERE id=?", (m["household_id"],))
    back = form.get("next")
    dest = safe_next(back) if back else f"/households/{m['household_id']}"
    return go(dest, request, f"Deleted {m['first_name']}" + (" and their now-empty household." if emptied else "."))


@app.get("/duplicates", response_class=HTMLResponse)
def duplicates(request: Request):
    """People who appear more than once (same first and last name), to clean up after an import."""
    with get_db() as db:
        rows = db.execute(
            """SELECT m.*, h.name AS hname, h.archived AS harchived,
                      (SELECT COUNT(*) FROM members x WHERE x.household_id = m.household_id) AS hsize,
                      a.line1, a.city, a.state
               FROM members m JOIN households h ON h.id = m.household_id
               LEFT JOIN addresses a ON a.household_id = h.id AND a.is_current = 1
               WHERE m.kind = 'person' AND (LOWER(m.first_name), LOWER(COALESCE(m.last_name, ''))) IN (
                   SELECT LOWER(first_name), LOWER(COALESCE(last_name, '')) FROM members WHERE kind = 'person'
                   GROUP BY 1, 2 HAVING COUNT(*) > 1)
               ORDER BY LOWER(m.last_name), LOWER(m.first_name), m.id""").fetchall()
    groups: dict[str, list] = {}
    for r in rows:
        groups.setdefault(f"{r['first_name']} {r['last_name'] or ''}".strip(), []).append(r)
    return render(request, "duplicates.html", groups=groups)


# ---------- addresses ----------

ADDR_FIELDS = ("line1", "line2", "city", "state", "postal_code", "country", "notes")


@app.post("/households/{hid}/addresses/new")
async def address_new(request: Request, hid: int):
    form = await request.form()
    v = {k: val(form, k) for k in ADDR_FIELDS}
    v["country"] = v["country"] or "USA"
    if not v["line1"]:
        return go(f"/households/{hid}", request, "Street address is required.", error=True)
    today = date.today().isoformat()
    with get_db() as db:
        one(db, "SELECT id FROM households WHERE id=?", hid)
        make_current = form.get("make_current") == "1"
        if make_current:  # the old current address moves to history
            db.execute("UPDATE addresses SET is_current=0, end_date=COALESCE(end_date, ?) "
                       "WHERE household_id=? AND is_current=1", (today, hid))
        if form.get("past") == "1":   # an earlier address, added for the record: never current, not verified
            db.execute(f"INSERT INTO addresses(household_id, {', '.join(v)}, is_current, start_date, end_date, "
                       f"street_queued) VALUES (?, {', '.join('?' * len(v))}, 0, ?, ?, 0)",
                       (hid, *v.values(), val(form, "start_date"), val(form, "end_date")))
            return go(f"/households/{hid}", request, "Past address added to the history.")
        aid = db.execute(f"INSERT INTO addresses(household_id, {', '.join(v)}, is_current, start_date) "
                         f"VALUES (?, {', '.join('?' * len(v))}, ?, ?)",
                         (hid, *v.values(), int(make_current), today)).lastrowid
        usps.queue(db, aid, force=form.get("usps_pending") == "1")
    return go(f"/households/{hid}", request,
              "New address saved; the previous one moved to history." if make_current else "Address saved.")


@app.post("/addresses/{aid}/edit")
async def address_edit(request: Request, aid: int):
    form = await request.form()
    v = {k: val(form, k) for k in ADDR_FIELDS}
    v["country"] = v["country"] or "USA"
    with get_db() as db:
        a = one(db, "SELECT * FROM addresses WHERE id=?", aid)
        db.execute(f"UPDATE addresses SET {', '.join(f'{k}=?' for k in v)} WHERE id=?", (*v.values(), aid))
        usps.queue(db, aid, force=form.get("usps_pending") == "1")
        addrcheck.queue(db, aid)
    return go(f"/households/{a['household_id']}", request, "Address updated.")


@app.post("/addresses/{aid}/street")
async def address_street(request: Request, aid: int):
    """Use one of the suggested street spellings, or keep the address as typed."""
    form = await request.form()
    with get_db() as db:
        a = one(db, "SELECT * FROM addresses WHERE id=?", aid)
        options = json.loads(a["street_suggestion"]) if a["street_suggestion"] else []
        choice = form.get("line1")
        if form.get("action") == "use" and choice in options:
            db.execute("""UPDATE addresses SET line1=?, street_status='match', street_suggestion=NULL
                          WHERE id=?""", (choice, aid))
            usps.queue(db, aid)
            msg = f"Street changed to {choice}."
        else:
            db.execute("UPDATE addresses SET street_status='kept', street_suggestion=NULL WHERE id=?", (aid,))
            msg = "Kept the street as typed."
    return go(f"/households/{a['household_id']}", request, msg)


@app.post("/addresses/{aid}/usps")
async def address_usps(request: Request, aid: int):
    """Accept the standard version, keep ours, or check again now."""
    form = await request.form()
    action = form.get("action")
    with get_db() as db:
        a = one(db, "SELECT * FROM addresses WHERE id=?", aid)
        if action == "accept" and a["usps_suggestion"]:
            std = json.loads(a["usps_suggestion"])
            db.execute("""UPDATE addresses SET line1=?, line2=?, city=?, state=?, postal_code=?,
                          usps_suggestion=NULL WHERE id=?""",
                       (std["line1"], std["line2"] or None, std["city"], std["state"], std["postal_code"], aid))
            msg = "Address updated to the post office version."
        elif action == "keep":
            db.execute("UPDATE addresses SET usps_suggestion=NULL WHERE id=?", (aid,))
            msg = "Kept your version."
        else:
            msg = None
    if action == "recheck":
        status = await run_in_threadpool(usps.check_saved, aid, False)
        msg = ("The lookup limit is used up for now. It will be checked in the background."
               if status == "rate-limited" else "Address checked.")
        if status == "rate-limited":
            with get_db() as db:
                usps.queue(db, aid, force=True)
    elif action == "cancel":
        with get_db() as db:
            db.execute("UPDATE addresses SET usps_queued=0 WHERE id=?", (aid,))
        msg = "Took this address off the waiting list."
    return go(f"/households/{a['household_id']}", request, msg)


@app.post("/addresses/{aid}/current")
def address_make_current(request: Request, aid: int):
    today = date.today().isoformat()
    with get_db() as db:
        a = one(db, "SELECT * FROM addresses WHERE id=?", aid)
        db.execute("UPDATE addresses SET is_current=0, end_date=COALESCE(end_date, ?) "
                   "WHERE household_id=? AND is_current=1", (today, a["household_id"]))
        db.execute("UPDATE addresses SET is_current=1, end_date=NULL WHERE id=?", (aid,))
    return go(f"/households/{a['household_id']}", request, "Current address changed.")


@app.post("/addresses/{aid}/archive")
def address_archive(request: Request, aid: int):
    with get_db() as db:
        a = one(db, "SELECT * FROM addresses WHERE id=?", aid)
        db.execute("UPDATE addresses SET is_current=0, end_date=COALESCE(end_date, ?) WHERE id=?",
                   (date.today().isoformat(), aid))
    return go(f"/households/{a['household_id']}", request, "Address moved to history.")


@app.post("/addresses/{aid}/delete")
def address_delete(request: Request, aid: int):
    with get_db() as db:
        a = one(db, "SELECT * FROM addresses WHERE id=?", aid)
        db.execute("DELETE FROM addresses WHERE id=?", (aid,))
    return go(f"/households/{a['household_id']}", request, "Address deleted.")


# ---------- important dates ----------

@app.post("/households/{hid}/dates/new")
async def date_new(request: Request, hid: int):
    form = await request.form()
    label, month, day = val(form, "label"), num(form, "month"), num(form, "day")
    if not (label and month and day):
        return go(f"/households/{hid}", request, "Label, month and day are required.", error=True)
    with get_db() as db:
        one(db, "SELECT id FROM households WHERE id=?", hid)
        db.execute("INSERT INTO important_dates(household_id, member_id, label, month, day, year) "
                   "VALUES (?,?,?,?,?,?)", (hid, num(form, "member_id"), label, month, day, num(form, "year")))
    return go(f"/households/{hid}", request, "Date added.")


@app.post("/dates/{did}/delete")
def date_delete(request: Request, did: int):
    with get_db() as db:
        d = one(db, "SELECT * FROM important_dates WHERE id=?", did)
        db.execute("DELETE FROM important_dates WHERE id=?", (did,))
    return go(f"/households/{d['household_id']}", request, "Date removed.")


# ---------- address capture: paste or photo ----------

MAX_UPLOAD = 15 * 1024 * 1024


@app.post("/api/parse-address")
async def api_parse_address(request: Request):
    form = await request.form()
    parsed = addrparse.parse(str(form.get("text", ""))[:2000])
    return await run_in_threadpool(check.enrich, parsed)


def pick_address(parsed: dict) -> dict:
    """An envelope holds two addresses: a small return label and the addressee, written larger. Skip any
    already on file (your own, whichever side it's on), then take the one in the largest writing."""
    options = [parsed] + parsed.pop("alternatives", [])
    if len(options) > 1:
        with get_db() as db:
            saved = [dict(a) for a in db.execute("SELECT line1, city, postal_code FROM addresses WHERE is_current = 1")]
        fresh = [o for o in options if not any(importer.same_address(o, s) for s in saved)] or options
        pick = max(fresh, key=lambda o: o.get("size") or 0)
        others = [o for o in options if o is not pick]
        parsed = dict(pick, engine=parsed.get("engine"), full_text=parsed.get("full_text"),
                      alternatives=[{"label": ", ".join(x for x in (o.get("name"), o["line1"], o["city"]) if x),
                                     "text": o.get("text") or "\n".join(x for x in (
                                         o.get("name"), o["line1"], o.get("line2"),
                                         f"{o['city']}, {o['state']} {o['postal_code']}") if x)} for o in others])
    parsed.pop("size", None)
    return parsed


@app.post("/api/scan-address")
async def api_scan_address(request: Request):
    form = await request.form()
    photo = form.get("photo")
    if photo is None or not hasattr(photo, "read"):
        return JSONResponse({"error": "No photo was attached."}, status_code=400)
    data = await photo.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        return JSONResponse({"error": "That photo is over 15 MB. Try a smaller one."}, status_code=413)
    try:
        parsed = await run_in_threadpool(ocr.read_address, data)
    except ocr.OCRError as e:
        return JSONResponse({"error": str(e)}, status_code=422)
    parsed = pick_address(parsed)
    return await run_in_threadpool(check.enrich, parsed)


# ---------- import contacts ----------

@app.get("/import", response_class=HTMLResponse)
def import_page(request: Request):
    return render(request, "import.html")


@app.post("/import")
async def import_upload(request: Request):
    form = await request.form()
    f = form.get("file")
    if f is None or not hasattr(f, "read"):
        return go("/import", request, "Choose a contacts file first.", error=True)
    data = await f.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        return go("/import", request, "The chosen file is over 15 MB.", error=True)
    try:
        contacts = importer.parse_file(f.filename or "", data)
    except Exception:
        logging.getLogger("people.import").exception("import parse failed")
        contacts = []
    if not contacts:
        return go("/import", request, "No contacts found in that file. Use a .vcf (vCard) or a CSV export.", error=True)
    with get_db() as db:
        token = importer.save_batch(db, importer.propose(db, contacts))
    return go(f"/import/{token}")


@app.get("/import/{token}", response_class=HTMLResponse)
def import_preview(request: Request, token: str):
    with get_db() as db:
        batch = importer.load_batch(db, token)
        groups = db.execute("SELECT * FROM groups ORDER BY name COLLATE NOCASE").fetchall()
    if batch is None:
        return go("/import", request, "That import has expired. Upload the file again.", error=True)
    people = sum(len(h["people"]) for h in batch)
    return render(request, "import_preview.html", token=token, batch=batch, groups=groups, people=people,
                  display_name=importer.display_name)


@app.post("/import/{token}")
async def import_commit(request: Request, token: str):
    form = await request.form()
    selected = set(form.getlist("p"))
    group_ids = [int(g) for g in form.getlist("groups") if g.isdigit()]
    with get_db() as db:
        batch = importer.load_batch(db, token)
        if batch is None:
            return go("/import", request, "That import has expired. Upload the file again.", error=True)
        n_people = n_new = n_merged = 0
        # "Combine with": people ticked in one proposed household join another one
        into = {}
        for hi in range(len(batch)):
            t = form.get(f"combine-{hi}", "")
            if t.isdigit() and int(t) < len(batch) and int(t) != hi:
                into[hi] = int(t)
        into = {a: b for a, b in into.items() if b not in into}  # ignore chains and loops
        extra: dict[int, list] = {}
        for hi, t in into.items():
            extra.setdefault(t, []).extend(
                p for j, p in enumerate(batch[hi]["people"]) if f"{hi}-{j}" in selected)
        for hi, h in enumerate(batch):
            if hi in into:
                continue
            chosen = [p for j, p in enumerate(h["people"]) if f"{hi}-{j}" in selected] + extra.get(hi, [])
            if not chosen:
                continue
            hid = None
            if h.get("existing_id") and form.get(f"merge-{hi}", "1") == "1":
                row = db.execute("SELECT id FROM households WHERE id = ?", (h["existing_id"],)).fetchone()
                hid = row["id"] if row else None
            if hid:
                n_merged += 1
            else:
                name = importer.propose_name(chosen)
                hid = db.execute("INSERT INTO households(name, mailing_name, import_id) VALUES (?, ?, ?)",
                                 (name, importer.family_name(chosen) or None, token)).lastrowid
                n_new += 1
                options = h.get("address_options") or []
                pick = form.get(f"addr-{hi}", "0")
                a = options[int(pick)] if pick.isdigit() and int(pick) < len(options) else None
                if a and a.get("line1"):
                    aid = db.execute("""INSERT INTO addresses(household_id, line1, line2, city, state, postal_code,
                                        country, is_current, start_date) VALUES (?,?,?,?,?,?,?,1,?)""",
                                     (hid, a["line1"], a.get("line2") or None, a.get("city") or None,
                                      (a.get("state") or "").upper()[:20] or None, a.get("postal_code") or None,
                                      a.get("country") or "USA", date.today().isoformat())).lastrowid
                    usps.queue(db, aid)
                # the other home addresses on their cards are most likely past ones: keep them as history
                pool = list(options) + [o for t, i in into.items() if i == hi for o in batch[t].get("address_options") or []]
                kept = [a] if a and a.get("line1") else []
                for o in pool:
                    if not o.get("line1") or o.get("kind") == "work" or any(importer.same_address(o, k) for k in kept):
                        continue
                    kept.append(o)
                    db.execute("""INSERT INTO addresses(household_id, line1, line2, city, state, postal_code,
                                  country, is_current, notes, street_queued) VALUES (?,?,?,?,?,?,?,0,?,0)""",
                               (hid, o["line1"], o.get("line2") or None, o.get("city") or None,
                                (o.get("state") or "").upper()[:20] or None, o.get("postal_code") or None,
                                o.get("country") or "USA",
                                "From " + (f"{o['who']}'s card" if o.get("who") else "the imported card") + (f" ({o['label']})" if o.get("label") else "")))
            anniversaries = set()
            for p in chosen:
                b = p.get("bday") or [None, None, None]
                db.execute("""INSERT INTO members(household_id, kind, first_name, middle_name, last_name, nickname,
                              email, phone, birth_month, birth_day, birth_year, import_id)
                              VALUES (?, 'person', ?,?,?,?,?,?,?,?,?,?)""",
                           (hid, p["first"] or p["org"] or "Unknown", p["middle"] or None, p["last"] or None,
                            p["nickname"] or None, p["email"] or None, p["phone"] or None, b[0], b[1], b[2], token))
                n_people += 1
                if p.get("anniversary"):
                    anniversaries.add(tuple(p["anniversary"]))
            for m, d, y in anniversaries:
                if not db.execute("""SELECT 1 FROM important_dates WHERE household_id=? AND label='Anniversary'
                                     AND month=? AND day=?""", (hid, m, d)).fetchone():
                    db.execute("""INSERT INTO important_dates(household_id, label, month, day, year)
                                  VALUES (?, 'Anniversary', ?, ?, ?)""", (hid, m, d, y))
            for gid in group_ids:
                db.execute("INSERT OR IGNORE INTO group_members VALUES (?, ?)", (gid, hid))
        db.execute("DELETE FROM import_batches WHERE id = ?", (token,))
        if n_people:
            meta_set(db, "last_import", token)
    if not n_people:
        return go("/households", request, "Nothing was selected, so nothing was imported.")
    parts = [f"Imported {n_people} {'person' if n_people == 1 else 'people'}"]
    if n_new:
        parts.append(f"{n_new} new household{'s' if n_new != 1 else ''}")
    if n_merged:
        parts.append(f"{n_merged} added to existing household{'s' if n_merged != 1 else ''}")
    return go("/households", request, ", ".join(parts) + ". Addresses are being checked in the background. "
              "If it doesn't look right, use Undo last import in Settings.")


@app.post("/import-undo")
def import_undo(request: Request):
    """Remove everyone the last import added: its new households, and people it added to existing ones."""
    with get_db() as db:
        token = meta_get(db, "last_import")
        if not token:
            return go("/settings", request, "There's no import to undo.", error=True)
        people = db.execute("SELECT COUNT(*) FROM members WHERE import_id = ?", (token,)).fetchone()[0]
        db.execute("DELETE FROM members WHERE import_id = ?", (token,))
        households = db.execute("DELETE FROM households WHERE import_id = ?", (token,)).rowcount
        meta_set(db, "last_import", "")
    return go("/households", request, f"Undid the last import: removed {people} people and {households} households.")


# ---------- groups ----------

@app.get("/groups", response_class=HTMLResponse)
def groups_page(request: Request):
    with get_db() as db:
        groups = db.execute("""SELECT g.*, (SELECT COUNT(*) FROM group_members gm JOIN households h
                               ON h.id=gm.household_id WHERE gm.group_id=g.id AND h.archived=0) AS n
                               FROM groups g ORDER BY g.name COLLATE NOCASE""").fetchall()
    return render(request, "groups.html", groups=groups)


@app.post("/groups/new")
async def group_new(request: Request):
    form = await request.form()
    name = val(form, "name")
    if not name:
        return go("/groups", request, "Group name is required.", error=True)
    with get_db() as db:
        try:
            gid = db.execute("INSERT INTO groups(name, description) VALUES (?,?)",
                             (name, val(form, "description"))).lastrowid
        except sqlite3.IntegrityError:
            return go("/groups", request, "A group with that name already exists.", error=True)
    return go(f"/groups/{gid}", request, "Group created.")


# ---------- envelope styles ----------

def style_samples(db, limit=4):
    """A few households to preview styles on: ones with people and pets first."""
    hs = db.execute("""SELECT h.* FROM households h WHERE h.archived = 0 ORDER BY
                       (SELECT COUNT(DISTINCT kind) FROM members m WHERE m.household_id = h.id AND m.archived = 0) DESC,
                       (SELECT COUNT(*) FROM members m WHERE m.household_id = h.id AND m.archived = 0) DESC,
                       h.name COLLATE NOCASE LIMIT ?""", (limit,)).fetchall()
    return [(h, db.execute("SELECT * FROM members WHERE household_id=? AND archived=0 ORDER BY kind, sort_order, id",
                           (h["id"],)).fetchall()) for h in hs]


@app.get("/envelopes", response_class=HTMLResponse)
def envelopes_page(request: Request, edit: int | None = None):
    with get_db() as db:
        styles = db.execute("""SELECT s.*, (SELECT GROUP_CONCAT(name, ', ') FROM groups g WHERE g.envelope_style_id = s.id) AS used_by
                               FROM envelope_styles s ORDER BY sort_order, id""").fetchall()
        samples = style_samples(db)
    previews = {s["id"]: [envelope.render(s["template"], h, ms) for h, ms in samples] for s in styles}
    return render(request, "envelopes.html", section="groups", styles=styles, previews=previews, edit=edit,
                  tokens=envelope.TOKENS, sample_names=[h["name"] for h, _ in samples])


@app.post("/api/envelope-preview")
async def envelope_preview(request: Request):
    template = str((await request.form()).get("template", ""))[:500]
    with get_db() as db:
        samples = style_samples(db)
    return JSONResponse({"previews": [{"household": h["name"], "envelope": envelope.render(template, h, ms)}
                                      for h, ms in samples],
                         "problems": envelope.problems(template)})


@app.post("/envelopes/save")
async def envelope_save(request: Request):
    form = await request.form()
    name, template, sid = val(form, "name"), (form.get("template") or "").strip(), num(form, "id")
    if not name or not template:
        return go("/envelopes", request, "A style needs a name and a format.", error=True)
    if problem := envelope.problems(template):
        return go(f"/envelopes?edit={sid}" if sid else "/envelopes", request, " ".join(problem), error=True)
    with get_db() as db:
        if sid:
            db.execute("UPDATE envelope_styles SET name=?, template=? WHERE id=?", (name, template, sid))
        else:
            db.execute("INSERT INTO envelope_styles(name, template, sort_order) VALUES (?, ?, "
                       "(SELECT COALESCE(MAX(sort_order), 0) + 1 FROM envelope_styles))", (name, template))
    return go("/envelopes", request, f"Saved “{name}”.")


@app.post("/envelopes/{sid}/delete")
def envelope_delete(request: Request, sid: int):
    with get_db() as db:
        s = one(db, "SELECT * FROM envelope_styles WHERE id=?", sid)
        if db.execute("SELECT COUNT(*) FROM envelope_styles").fetchone()[0] <= 1:
            return go("/envelopes", request, "Keep at least one style.", error=True)
        db.execute("UPDATE groups SET envelope_style_id = NULL WHERE envelope_style_id = ?", (sid,))
        db.execute("DELETE FROM envelope_styles WHERE id=?", (sid,))
    return go("/envelopes", request, f"Deleted “{s['name']}”. Groups that used it now use the first style.")


@app.post("/groups/{gid}/style")
async def group_style_set(request: Request, gid: int):
    sid = num(await request.form(), "style")
    with get_db() as db:
        one(db, "SELECT id FROM groups WHERE id=?", gid)
        db.execute("UPDATE groups SET envelope_style_id=? WHERE id=?", (sid, gid))
    if request.headers.get("x-autosave"):
        return JSONResponse({"ok": True})
    return go(f"/groups/{gid}", request, "Envelope style changed.")


@app.get("/groups/{gid}", response_class=HTMLResponse)
def group_detail(request: Request, gid: int, year: int | None = None):
    year = year or date.today().year
    with get_db() as db:
        g = one(db, "SELECT * FROM groups WHERE id=?", gid)
        rows = group_rows(db, gid)
        log = {r["household_id"]: r for r in db.execute(
            "SELECT * FROM card_log WHERE group_id=? AND year=?", (gid, year))}
        prev = {r["household_id"]: r for r in db.execute(
            "SELECT * FROM card_log WHERE group_id=? AND year=?", (gid, year - 1))}
        non_members = db.execute("""SELECT * FROM households WHERE archived=0 AND id NOT IN
                                    (SELECT household_id FROM group_members WHERE group_id=?)
                                    ORDER BY name COLLATE NOCASE""", (gid,)).fetchall()
        styles = db.execute("SELECT * FROM envelope_styles ORDER BY sort_order, id").fetchall()
        style = group_style(db, gid)
    sent = sum(1 for r in log.values() if r["sent"])
    received = sum(1 for r in log.values() if r["received"])
    return render(request, "group.html", g=g, rows=rows, log=log, prev=prev, year=year,
                  non_members=non_members, sent=sent, received=received, styles=styles, style=style)


@app.post("/groups/{gid}/edit")
async def group_edit(request: Request, gid: int):
    form = await request.form()
    with get_db() as db:
        try:
            db.execute("UPDATE groups SET name=?, description=? WHERE id=?",
                       (val(form, "name"), val(form, "description"), gid))
        except sqlite3.IntegrityError:
            return go(f"/groups/{gid}", request, "A group with that name already exists.", error=True)
    return go(f"/groups/{gid}", request, "Saved.")


@app.post("/groups/{gid}/delete")
def group_delete(request: Request, gid: int):
    with get_db() as db:
        db.execute("DELETE FROM groups WHERE id=?", (gid,))
    return go("/groups", request, "Group deleted.")


@app.post("/groups/{gid}/add")
async def group_add(request: Request, gid: int):
    form = await request.form()
    with get_db() as db:
        for hid in form.getlist("households"):
            db.execute("INSERT OR IGNORE INTO group_members VALUES (?, ?)", (gid, int(hid)))
    return go(f"/groups/{gid}", request, "Added to group.")


@app.post("/groups/{gid}/remove/{hid}")
def group_remove(request: Request, gid: int, hid: int):
    with get_db() as db:
        db.execute("DELETE FROM group_members WHERE group_id=? AND household_id=?", (gid, hid))
    return go(f"/groups/{gid}", request, "Removed from group.")


@app.post("/groups/{gid}/log")
async def group_log(request: Request, gid: int):
    """Toggle sent/received for one household and year. Returns JSON for the inline checkbox."""
    form = await request.form()
    hid, year, field = num(form, "household_id"), num(form, "year"), form.get("field")
    if field not in ("sent", "received") or not hid or not year:
        raise HTTPException(400)
    value = 1 if form.get("value") == "1" else 0
    with get_db() as db:
        db.execute(f"""INSERT INTO card_log(group_id, household_id, year, {field}) VALUES (?,?,?,?)
                       ON CONFLICT(group_id, household_id, year) DO UPDATE SET {field}=excluded.{field}""",
                   (gid, hid, year, value))
    return {"ok": True}


def zip4_choice(db, zip4: int | None) -> bool:
    """Whether printed lists and labels show ZIP+4. Off unless turned on; the last choice is remembered."""
    if zip4 is not None:
        meta_set(db, "print_zip4", "1" if zip4 else "0")
        return bool(zip4)
    return meta_get(db, "print_zip4", "0") == "1"


def followup_text(h) -> str:
    if not h["followup_since"]:
        return ""
    return "Yes, since " + h["followup_since"] + (f": {h['followup_note']}" if h["followup_note"] else "")


@app.get("/groups/{gid}/print", response_class=HTMLResponse)
def group_print(request: Request, gid: int, zip4: int | None = None):
    with get_db() as db:
        g = one(db, "SELECT * FROM groups WHERE id=?", gid)
        rows = group_rows(db, gid)
        show = zip4_choice(db, zip4)
    return render(request, "group_print.html", g=g, rows=rows, today=date.today(), zip4=show)


@app.get("/groups/{gid}/labels", response_class=HTMLResponse)
def group_labels(request: Request, gid: int, skip: int = 0, zip4: int | None = None):
    """Avery 5160 / 8160 (30 per sheet). `skip` leaves blanks to reuse a partly used sheet."""
    with get_db() as db:
        g = one(db, "SELECT * FROM groups WHERE id=?", gid)
        rows = [r for r in group_rows(db, gid) if r["addr"]]
        show = zip4_choice(db, zip4)
    labels = [None] * max(0, min(skip, 29)) + rows
    pages = [labels[i:i + 30] for i in range(0, len(labels), 30)]
    return templates.TemplateResponse(request, "labels.html", {"g": g, "pages": pages, "skip": skip, "zip4": show})


@app.get("/groups/{gid}/export.csv")
def group_csv(gid: int):
    with get_db() as db:
        g = one(db, "SELECT * FROM groups WHERE id=?", gid)
        rows = group_rows(db, gid)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Mailing name", "Household", "People", "Pets", "Address 1", "Address 2", "City", "State",
                "ZIP", "Country", "Emails", "Phones", "May be out of date"])
    for r in rows:
        a, ms = r["addr"], r["members"]
        w.writerow([r["envelope"], r["h"]["name"],
                    ", ".join(logic.short_name(m) for m in ms if m["kind"] == "person"),
                    ", ".join(m["first_name"] for m in ms if m["kind"] == "pet"),
                    *(a[k] if a else "" for k in ("line1", "line2", "city", "state", "postal_code", "country")),
                    "; ".join(m["email"] for m in ms if m["email"]),
                    "; ".join(m["phone"] for m in ms if m["phone"]),
                    followup_text(r["h"])])
    fname = "".join(c if c.isalnum() else "_" for c in g["name"]) + ".csv"
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


# ---------- reminders ----------

@app.get("/reminders", response_class=HTMLResponse)
def reminders_page(request: Request):
    today = date.today()
    with get_db() as db:
        rs = db.execute("""SELECT r.*, g.name AS group_name FROM reminders r
                           LEFT JOIN groups g ON g.id = r.group_id ORDER BY r.active DESC, r.month, r.day""").fetchall()
        groups = db.execute("SELECT * FROM groups ORDER BY name COLLATE NOCASE").fetchall()
    items = [{"r": r, "next": logic.next_occurrence(r["month"], r["day"], today, r["year"])} for r in rs]
    return render(request, "reminders.html", items=items, groups=groups,
                  feeds=[("Everything", f"{BASE_URL}/calendar.ics?token={ICS_TOKEN}")] +
                        [(label.removeprefix("People: "), f"{BASE_URL}/calendar.ics?token={ICS_TOKEN}&only={k}")
                         for k, label in FEEDS.items()],
                  push_on=bool(notify.NTFY_URL or notify.WEBHOOK_URL))


def reminder_values(form):
    when = val(form, "date")  # YYYY-MM-DD from <input type=date>
    try:
        d = date.fromisoformat(when) if when else None
    except ValueError:
        d = None
    return {"title": val(form, "title"), "notes": val(form, "notes"),
            "month": d.month if d else None, "day": d.day if d else None,
            "year": d.year if d and form.get("repeat") != "1" else None,
            "lead_days": num(form, "lead_days") or 0, "group_id": num(form, "group_id")}


@app.post("/reminders/new")
async def reminder_new(request: Request):
    v = reminder_values(await request.form())
    if not (v["title"] and v["month"]):
        return go("/reminders", request, "Title and date are required.", error=True)
    with get_db() as db:
        db.execute(f"INSERT INTO reminders({', '.join(v)}) VALUES ({', '.join('?' * len(v))})", tuple(v.values()))
    return go("/reminders", request, "Reminder added.")


@app.post("/reminders/{rid}/edit")
async def reminder_edit(request: Request, rid: int):
    form = await request.form()
    v = reminder_values(form)
    v["active"] = 1 if form.get("active") == "1" else 0
    if not (v["title"] and v["month"]):
        return go("/reminders", request, "Title and date are required.", error=True)
    with get_db() as db:
        db.execute(f"UPDATE reminders SET {', '.join(f'{k}=?' for k in v)} WHERE id=?", (*v.values(), rid))
    return go("/reminders", request, "Reminder saved.")


@app.post("/reminders/{rid}/delete")
def reminder_delete(request: Request, rid: int):
    with get_db() as db:
        db.execute("DELETE FROM reminders WHERE id=?", (rid,))
    return go("/reminders", request, "Reminder deleted.")


@app.post("/reminders/test")
async def reminder_test(request: Request):
    if not (notify.NTFY_URL or notify.WEBHOOK_URL):
        return go("/reminders", request, "Push isn't configured (set NTFY_URL or NOTIFY_WEBHOOK_URL).", error=True)
    try:
        await notify.send("People: test", "Test notification from people.garrety.net")
    except Exception as e:
        return go("/reminders", request, f"Test failed: {e}", error=True)
    return go("/reminders", request, "Test notification sent.")


@app.get("/calendar.ics")
def calendar_feed(token: str = "", only: str = ""):
    """All events, or ?only=birthdays|dates|reminders (comma-separated) for separate calendars."""
    if token != ICS_TOKEN:
        raise HTTPException(404)
    kinds = [k for k in only.split(",") if k in FEEDS] or None
    with get_db() as db:
        body = build_calendar(db, BASE_URL, kinds)
    return Response(body, media_type="text/calendar; charset=utf-8")


# ---------- settings: users, password, backup ----------

@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    with get_db() as db:
        users = db.execute("SELECT id, username, role, created_at, password_hash != '' AS has_pw FROM users "
                           "ORDER BY role, username").fetchall()
        dupes = db.execute("""SELECT COUNT(*) FROM (SELECT 1 FROM members WHERE kind = 'person'
                              GROUP BY LOWER(first_name), LOWER(COALESCE(last_name, '')) HAVING COUNT(*) > 1)""").fetchone()[0]
        status_counts = dict(db.execute("""SELECT COALESCE(usps_status, 'unchecked'), COUNT(*) FROM addresses
                                           WHERE is_current = 1 GROUP BY 1""").fetchall())
        last_import = meta_get(db, "last_import")
        import_count = db.execute("SELECT COUNT(*) FROM members WHERE import_id = ?", (last_import,)).fetchone()[0] \
            if last_import else 0
    base_url = BASE_URL or str(request.base_url).rstrip("/")
    return render(request, "settings.html", users=users, base_url=base_url, import_count=import_count, dupes=dupes,
                  street_counties=streets.stored_counties(),
                  usps_on=usps.configured(), usps_queued=usps.queued_count(), usps_auto=usps.auto_on(), google_used=google_addr.used_this_month(), vision=ocr.vision_status(), vision_used=ocr.vision_used_this_month(), vision_limit=ocr.VISION_MONTHLY_LIMIT,
                  google_limit=google_addr.MONTHLY_LIMIT, status_counts=status_counts)



@app.post("/settings/usps/stop")
def usps_stop(request: Request):
    with get_db() as db:
        n = usps.stop(db)
    return go("/settings", request, f"Stopped. {n} address{'es' if n != 1 else ''} taken off the waiting list."
              if n else "Nothing was waiting.")


@app.post("/settings/usps/auto")
async def usps_auto(request: Request):
    on = (await request.form()).get("on") == "1"
    with get_db() as db:
        usps.set_auto(db, on)
    return go("/settings", request, "New and changed addresses will be verified automatically." if on
              else "Automatic verification is off. You can still verify an address from its household page.")


@app.post("/settings/usps/check-all")
def usps_check_all(request: Request):
    if not usps.configured():
        return go("/settings", request, "Set GOOGLE_MAPS_API_KEY first.", error=True)
    with get_db() as db:
        n = usps.queue_all(db)
    minutes = max(1, round(n * usps.INTERVAL / 60 + 0.49))
    return go("/settings", request, f"Queued {n} address{'es' if n != 1 else ''}. About {minutes} minute{'s' if minutes != 1 else ''} to check them all."
              if n else "Every current address has already been checked.")


def admin_count(db, excluding: int | None = None) -> int:
    return db.execute("SELECT COUNT(*) FROM users WHERE role = 'admin' AND id != ?", (excluding or 0,)).fetchone()[0]


@app.post("/settings/users")
async def add_user(request: Request):
    form = await request.form()
    username, pw = (val(form, "username") or "").lower(), form.get("password", "")
    role = form.get("role") if form.get("role") in ROLES else "user"
    if not username:
        return go("/settings", request, "Enter a username.", error=True)
    if pw and (problem := password_problem(pw)):
        return go("/settings", request, problem, error=True)
    with get_db() as db:
        try:
            db.execute("INSERT INTO users(username, password_hash, role) VALUES (?,?,?)",
                       (username, hash_password(pw) if pw else "", role))
        except sqlite3.IntegrityError:
            return go("/settings", request, "That username exists.", error=True)
    return go("/settings", request, f"Added {username}." + ("" if pw else
              f" They'll choose a password the first time they sign in as {username}."))


@app.post("/settings/users/{uid}/role")
async def set_role(request: Request, uid: int):
    role = (await request.form()).get("role")
    if role not in ROLES:
        raise HTTPException(400)
    with get_db() as db:
        u = one(db, "SELECT * FROM users WHERE id=?", uid)
        if role != "admin" and u["role"] == "admin" and not admin_count(db, excluding=uid):
            return go("/settings", request, "There has to be at least one admin.", error=True)
        if uid == request.session.get("uid") and role != "admin":
            return go("/settings", request, "Another admin has to change your role.", error=True)
        db.execute("UPDATE users SET role=? WHERE id=?", (role, uid))
    return go("/settings", request, f"{u['username']} is now {'an admin' if role == 'admin' else 'a user'}.")


@app.post("/settings/users/{uid}/password")
async def admin_password(request: Request, uid: int):
    """Set someone's password, or clear it so they choose a new one at their next sign-in. Either way their
    current sessions end."""
    form = await request.form()
    with get_db() as db:
        u = one(db, "SELECT * FROM users WHERE id=?", uid)
        if uid == request.session.get("uid"):
            return go("/account", request, "Change your own password here.", error=True)
        if form.get("action") == "clear":
            db.execute("UPDATE users SET password_hash='', pw_version = pw_version + 1 WHERE id=?", (uid,))
            return go("/settings", request, f"Password cleared. {u['username']} will choose a new one at their next sign-in.")
        if problem := password_problem(form.get("password", "")):
            return go("/settings", request, problem, error=True)
        db.execute("UPDATE users SET password_hash=?, pw_version = pw_version + 1 WHERE id=?",
                   (hash_password(form["password"]), uid))
    return go("/settings", request, f"Password set for {u['username']}.")


@app.post("/settings/users/{uid}/delete")
def delete_user(request: Request, uid: int):
    if uid == request.session.get("uid"):
        return go("/settings", request, "You can't delete yourself.", error=True)
    with get_db() as db:
        u = one(db, "SELECT * FROM users WHERE id=?", uid)
        if u["role"] == "admin" and not admin_count(db, excluding=uid):
            return go("/settings", request, "There has to be at least one admin.", error=True)
        db.execute("DELETE FROM users WHERE id=?", (uid,))
    return go("/settings", request, f"Removed {u['username']}.")


def snapshot(label: str) -> str:
    """Consistent copy of the database in /data/backups, returned as its file name."""
    folder = os.path.join(os.path.dirname(DB_PATH), "backups")
    os.makedirs(folder, exist_ok=True)
    name = f"people-{label}-{date.today().isoformat()}-{os.urandom(2).hex()}.db"
    src, dst = sqlite3.connect(DB_PATH), sqlite3.connect(os.path.join(folder, name))
    with dst:
        src.backup(dst)
    src.close()
    dst.close()
    return name


@app.post("/settings/clear-contacts")
def clear_contacts(request: Request):
    """For testing imports: remove all contacts, keep accounts, groups, reminders and street lists."""
    backup = snapshot("before-clear")
    with get_db() as db:
        n = db.execute("SELECT COUNT(*) FROM households").fetchone()[0]
        db.execute("DELETE FROM households")          # members, addresses, dates, group links, card log cascade
        db.execute("DELETE FROM import_batches")
        meta_set(db, "last_import", "")
    return go("/settings", request, f"Deleted {n} households and everyone in them. "
                                    f"A backup was saved as backups/{backup} in the app's data folder.")


@app.get("/settings/backup")
def backup():
    """Consistent snapshot of the SQLite database via the online backup API."""
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    src, dst = sqlite3.connect(DB_PATH), sqlite3.connect(tmp.name)
    with dst:
        src.backup(dst)
    src.close()
    dst.close()
    from starlette.background import BackgroundTask
    return FileResponse(tmp.name, filename=f"people-{date.today().isoformat()}.db",
                        background=BackgroundTask(os.unlink, tmp.name))


@app.get("/export/all.csv")
def export_all():
    with get_db() as db:
        rows = db.execute(
            """SELECT h.name AS household, h.mailing_name, h.followup_since AS out_of_date_since,
                      h.followup_note AS out_of_date_note, m.kind, m.first_name, m.middle_name, m.last_name,
                      REPLACE(m.other_names, char(10), '; ') AS other_names, m.nickname, m.species, m.birth_month, m.birth_day, m.birth_year,
                      m.email, m.phone, m.archived, m.archived_reason,
                      a.line1, a.line2, a.city, a.state, a.postal_code, a.country
               FROM households h LEFT JOIN members m ON m.household_id = h.id
               LEFT JOIN addresses a ON a.household_id = h.id AND a.is_current = 1
               ORDER BY h.name COLLATE NOCASE, m.kind, m.id""").fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    if rows:
        w.writerow(rows[0].keys())
    for r in rows:
        w.writerow(list(r))
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="people-export.csv"'})
