"""Envelope styles: tokens, optional parts, adult/child, fallbacks, and where the names are used."""
import os, shutil, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
D = "/tmp/people-envelope-test"; shutil.rmtree(D, ignore_errors=True); os.makedirs(D)
os.environ.update(DATA_DIR=D, COOKIE_SECURE="0", INITIAL_USERNAME="t", INITIAL_PASSWORD="tttttttttt")
from datetime import date
from fastapi.testclient import TestClient
from app import main, envelope
from app.db import get_db

def M(first, last="Carter", kind="person", age=None, by=None):
    return {"first_name": first, "last_name": last, "kind": kind, "age_group": age, "birth_year": by,
            "birth_month": 6, "birth_day": 1, "archived": 0}
H = {"name": "Carter, Dan & Emily", "mailing_name": "The Carter Crew"}
FAM = [M("Dan"), M("Emily"), M("Ava", age="child"), M("Noah", by=date.today().year - 8), M("Max", None, "pet")]
CASES = [
    ("{name}", "The Carter Crew"),
    ("{everyone_full}", "Dan, Emily, Ava & Noah Carter and Max"),
    ("{people_full}", "Dan, Emily, Ava & Noah Carter"),
    ("{adults_full}", "Dan & Emily Carter"),
    ("{adults_full}[ and {children}]", "Dan & Emily Carter and Ava & Noah"),
    ("The {last} Family", "The Carter Family"),
    ("{adults}[ and {pets}]", "Dan & Emily and Max"),
    ("Mr. & Mrs. {last}", "Mr. & Mrs. Carter"),
    ("Friends of the band", "Friends of the band"),
]
for t, want in CASES:
    assert envelope.render(t, H, FAM) == want, (t, envelope.render(t, H, FAM))
# optional part drops when empty; a required token that's empty falls back to the household's own name
assert envelope.render("{adults_full}[ and {pets}]", H, FAM[:2]) == "Dan & Emily Carter"
assert envelope.render("{adults_full}", {"name": "Dellinger", "mailing_name": "The Dellingers"}, []) == "The Dellingers"
assert envelope.render("{name}", {"name": "Neff", "mailing_name": None}, []) == "Neff"
assert envelope.render("The {last} Family", {"name": "Dellinger", "mailing_name": "The Dellingers"}, []) == "The Dellinger Family"
assert envelope.render("{people_full}", H, [M("Dan"), M("Jane", "Doe")]) == "Dan Carter & Jane Doe"
assert envelope.render("{people_full}", H, [M("Dan"), M("Emily"), M("Jane", "Doe")]) == "Dan & Emily Carter and Jane Doe"
assert envelope.render("{adults}", H, [M("Teen", by=date.today().year - 16, age="adult")]) == "Teen"   # set by hand wins
assert envelope.problems("{adult}[ and {kids}") == ["Unknown token {adult}.", "Unknown token {kids}.", "A [ is missing its ] (or the other way round)."]
print(f"{len(CASES)} style cases pass")

c = TestClient(main.app)
c.post("/login", data={"username": "t", "password": "tttttttttt"})
with get_db() as db:
    styles = {r["name"]: r["id"] for r in db.execute("SELECT * FROM envelope_styles")}
    assert list(styles)[:2] == ["Name on envelope", "Everyone, with pets"]
    hid = db.execute("INSERT INTO households(name, mailing_name) VALUES ('Carter, Dan & Emily', 'The Carter Crew')").lastrowid
    for f, kind, age in (("Dan", "person", None), ("Emily", "person", None), ("Ava", "person", "child"), ("Max", "pet", None)):
        db.execute("INSERT INTO members(household_id, first_name, last_name, kind, age_group) VALUES (?,?,?,?,?)",
                   (hid, f, "Carter" if kind == "person" else None, kind, age))
    db.execute("INSERT INTO addresses(household_id, line1, city, state, postal_code, is_current) VALUES (?, '12 Oak St', 'York', 'PA', '17403', 1)", (hid,))
    xmas = db.execute("INSERT INTO groups(name) VALUES ('Christmas Cards')").lastrowid
    party = db.execute("INSERT INTO groups(name) VALUES ('Party')").lastrowid
    db.executemany("INSERT INTO group_members VALUES (?, ?)", [(xmas, hid), (party, hid)])
# default style: the household's own envelope name
assert "The Carter Crew" in c.get(f"/groups/{xmas}").text
assert c.post(f"/groups/{xmas}/style", data={"style": styles["Everyone, with pets"]}, headers={"X-Autosave": "1"}).json() == {"ok": True}
c.post(f"/groups/{party}/style", data={"style": styles["Adults only"]})
for path in (f"/groups/{xmas}", f"/groups/{xmas}/print", f"/groups/{xmas}/labels", f"/groups/{xmas}/export.csv"):
    assert "Dan, Emily &amp; Ava Carter and Max" in c.get(path).text or "Dan, Emily & Ava Carter and Max" in c.get(path).text, path
assert "Dan &amp; Emily Carter" in c.get(f"/groups/{party}/labels").text and "Max" not in c.get(f"/groups/{party}/labels").text
page = c.get(f"/households/{hid}").text
assert "Christmas Cards: <span" in page and "Party: <span" in page
# styles page: list, preview, add, edit, delete
assert "Envelope styles" in c.get("/envelopes").text
r = c.post("/api/envelope-preview", data={"template": "The {last} Family[ and {pets}]"}).json()
assert r["previews"][0] == {"household": "Carter, Dan & Emily", "envelope": "The Carter Family and Max"} and not r["problems"]
r = c.post("/envelopes/save", data={"name": "Party", "template": "{adult}"}); assert "Unknown token" in r.text
r = c.post("/envelopes/save", data={"name": "Kids party", "template": "{children_full}[ and family]"}); assert "Saved" in r.text
with get_db() as db: kid = db.execute("SELECT id FROM envelope_styles WHERE name='Kids party'").fetchone()[0]
c.post(f"/groups/{party}/style", data={"style": kid})
assert "Ava Carter and family" in c.get(f"/groups/{party}").text
c.post("/envelopes/save", data={"id": kid, "name": "Kids party", "template": "{children}"})
assert ">Ava<" in c.get(f"/groups/{party}").text
r = c.post(f"/envelopes/{kid}/delete"); assert "Deleted" in r.text
assert "The Carter Crew" in c.get(f"/groups/{party}").text       # back to the default style
# adult / child on the person form
with get_db() as db: ava = db.execute("SELECT id FROM members WHERE first_name='Ava'").fetchone()[0]
assert 'value="child" selected' in c.get(f"/members/{ava}/edit").text
c.post(f"/members/{ava}/edit", data={"kind": "person", "first_name": "Ava", "last_name": "Carter", "age_group": "adult"})
with get_db() as db: assert db.execute("SELECT age_group FROM members WHERE id=?", (ava,)).fetchone()[0] == "adult"
print("ENVELOPE TESTS PASS")
