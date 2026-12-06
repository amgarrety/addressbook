"""Accounts: admin and user roles, accounts without a password, first sign-in, admin resets."""
import os, shutil, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
D = "/tmp/people-users-test"; shutil.rmtree(D, ignore_errors=True); os.makedirs(D)
os.environ.update(DATA_DIR=D, COOKIE_SECURE="0", INITIAL_USERNAME="admin", INITIAL_PASSWORD="admin-pass-1")
from fastapi.testclient import TestClient
from app import main
from app.db import get_db

admin = TestClient(main.app)
admin.post("/login", data={"username": "admin", "password": "admin-pass-1"})
assert "Accounts" in admin.get("/settings").text

# Create a user with no password
r = admin.post("/settings/users", data={"username": "Kate", "role": "user", "password": ""})
assert "choose a password the first time" in r.text and "Waiting to choose a password" in r.text
with get_db() as db:
    k = db.execute("SELECT * FROM users WHERE username='kate'").fetchone()
    assert k["password_hash"] == "" and k["role"] == "user"

# Nobody can sign in to it with a password; the first sign-in leads to choosing one
kate = TestClient(main.app)
r = kate.post("/login", data={"username": "kate", "password": "anything"})
assert r.url.path == "/login/setup" and "Welcome, kate" in r.text
assert kate.get("/households", follow_redirects=False).status_code == 303          # not signed in yet
r = kate.post("/login/setup", data={"new": "short", "again": "short"}); assert "at least 10" in r.text
r = kate.post("/login/setup", data={"new": "kate-pass-123", "again": "kate-pass-12"}); assert "match" in r.text
r = kate.post("/login/setup", data={"new": "kate-pass-123", "again": "kate-pass-123", })
assert r.url.path == "/" and "Password set" in r.text
# The setup page can't be used again to change it
other = TestClient(main.app)
r = other.post("/login", data={"username": "kate", "password": ""}); assert "Wrong username or password" in r.text
assert other.get("/login/setup", follow_redirects=False).headers["location"] == "/login"

# Users can do everything but Settings
assert kate.get("/households").status_code == 200 and kate.get("/groups").status_code == 200
assert kate.post("/households/new", data={"name": "Test, Kate"}).status_code == 200
for path in ("/settings", "/settings/backup"):
    r = kate.get(path); assert r.url.path == "/" and "only available to admins" in r.text, path
r = kate.post("/settings/users", data={"username": "sneaky", "role": "admin"}); assert "only available to admins" in r.text
r = kate.post("/import-undo"); assert "only available to admins" in r.text
with get_db() as db: assert not db.execute("SELECT 1 FROM users WHERE username='sneaky'").fetchone()
home = kate.get("/").text
assert 'href="/settings"' not in home and 'href="/account"' in home
assert 'href="/settings"' in admin.get("/").text
# They can change their own password on Your account
r = kate.post("/account/password", data={"current": "kate-pass-123", "new": "kate-pass-456"}); assert "Password changed" in r.text
assert kate.get("/households").status_code == 200   # this device stays signed in

# Admin sets, then clears, the password; each ends Kate's sessions
with get_db() as db: kid = db.execute("SELECT id FROM users WHERE username='kate'").fetchone()[0]
r = admin.post(f"/settings/users/{kid}/password", data={"password": "admin-set-789"}); assert "Password set for kate" in r.text
assert kate.get("/households", follow_redirects=False).status_code == 303
assert kate.post("/login", data={"username": "kate", "password": "admin-set-789"}).url.path == "/"
r = admin.post(f"/settings/users/{kid}/password", data={"action": "clear"}); assert "choose a new one" in r.text
assert kate.get("/households", follow_redirects=False).status_code == 303
assert kate.post("/login", data={"username": "kate", "password": "admin-set-789"}).url.path == "/login/setup"

# Account created with a password works straight away
admin.post("/settings/users", data={"username": "lee", "role": "admin", "password": "lee-pass-0001"})
lee = TestClient(main.app)
assert lee.post("/login", data={"username": "lee", "password": "lee-pass-0001"}).url.path == "/"
assert lee.get("/settings").url.path == "/settings"

# Roles: promote and demote; always one admin left; can't demote yourself
admin.post(f"/settings/users/{kid}/role", data={"role": "admin"})
with get_db() as db: assert db.execute("SELECT role FROM users WHERE id=?", (kid,)).fetchone()[0] == "admin"
admin.post(f"/settings/users/{kid}/role", data={"role": "user"})
with get_db() as db:
    aid = db.execute("SELECT id FROM users WHERE username='admin'").fetchone()[0]
    lid = db.execute("SELECT id FROM users WHERE username='lee'").fetchone()[0]
r = admin.post(f"/settings/users/{aid}/role", data={"role": "user"}); assert "Another admin" in r.text
admin.post(f"/settings/users/{lid}/delete")
r = lee.get("/households", follow_redirects=False); assert r.status_code == 303          # removed account is signed out
with get_db() as db:
    db.execute("UPDATE users SET role='admin' WHERE id=?", (kid,))
r = admin.post(f"/settings/users/{kid}/role", data={"role": "user"}); assert "is now a user" in r.text
r = admin.post(f"/settings/users/{aid}/delete"); assert "delete yourself" in r.text
print("USERS TESTS PASS")

# Version shown to everyone signed in, and at /healthz
assert "Development version" in admin.get("/account").text and "app-version" in admin.get("/").text
assert c.get("/healthz").json()["version"] == "dev" if (c := TestClient(main.app)) else True
from app import version
version.BUILD, version.COMMIT, version.BUILT = "61", "f7b5766", "2026-12-06T18:02:11-05:00"
assert version.detail() == "Version 61 · built Dec 6, 2026 · commit f7b5766", version.detail()
print("VERSION OK")

# Add household with people from the form
c2 = TestClient(main.app); c2.post("/login", data={"username": "admin", "password": "admin-pass-1"})
page = c2.get("/households/new").text
assert 'name="person_first"' in page and "Add a pet" in page and 'value="child"' in page and "Scan an envelope" in page
r = c2.post("/households/new", data={"name": "Carter, Dan & Emily", "mailing_name": "Dan & Emily Carter",
                                     "person_type": ["adult", "adult", "child", "pet", "adult"],
                                     "person_first": ["Dan", "Emily", "Ava", "Max", ""], "person_last": ["Carter", "Carter", "Carter", "", ""]})
assert "Household added with 3 people and 1 pet" in r.text and "Emily" in r.text, r.text[:300]
with get_db() as db:
    ms = {m["first_name"]: (m["kind"], m["age_group"], m["last_name"]) for m in db.execute(
        "SELECT * FROM members WHERE household_id=(SELECT id FROM households WHERE name='Carter, Dan & Emily')")}
assert ms == {"Dan": ("person", "adult", "Carter"), "Emily": ("person", "adult", "Carter"), "Ava": ("person", "child", "Carter"),
              "Max": ("pet", None, None)}, ms
print("ADD HOUSEHOLD WITH PEOPLE OK")

# Groups save on tap (autosave request), and pages mark what's still being checked
with get_db() as db:
    hid = db.execute("INSERT INTO households(name) VALUES ('Auto, Save')").lastrowid
    g1 = db.execute("INSERT INTO groups(name) VALUES ('Cards A')").lastrowid
    g2 = db.execute("INSERT INTO groups(name) VALUES ('Cards B')").lastrowid
    db.execute("INSERT INTO addresses(household_id, line1, city, state, postal_code, is_current, usps_queued, street_queued) VALUES (?, '1 Oak St', 'York', 'PA', '17401', 1, 0, 1)", (hid,))
page = c2.get(f"/households/{hid}").text
assert "data-autosave" in page and 'id="live-address" data-live data-live-pending' in page
r = c2.post(f"/households/{hid}/groups", data={"groups": [str(g1), str(g2)]}, headers={"X-Autosave": "1"})
assert r.json() == {"ok": True}
r = c2.post(f"/households/{hid}/groups", data={"groups": [str(g2)]}, headers={"X-Autosave": "1"})
with get_db() as db:
    assert [r[0] for r in db.execute("SELECT group_id FROM group_members WHERE household_id=?", (hid,))] == [g2]
home = c2.get("/").text
assert 'id="live-review" data-live data-live-pending' in home and "Checking 1 address." in home
with get_db() as db: db.execute("UPDATE addresses SET street_queued=0 WHERE household_id=?", (hid,))
assert "data-live-pending" not in c2.get(f"/households/{hid}").text and "data-live-pending" not in c2.get("/").text
print("AUTOSAVE AND LIVE OK")
