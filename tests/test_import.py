"""Contacts import: Apple, vCard 2.1, Google CSV and Outlook CSV; grouping, duplicates, selection."""
import os, re, shutil, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
D = "/tmp/people-import-test"; shutil.rmtree(D, ignore_errors=True); os.makedirs(D)
os.environ.update(DATA_DIR=D, COOKIE_SECURE="0", INITIAL_USERNAME="t", INITIAL_PASSWORD="tttttttttt")
import httpx
from fastapi.testclient import TestClient
from app import importer, main, streets
from app.db import get_db
streets._client = lambda: httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
F = os.path.join(os.path.dirname(__file__), "fixtures")
read = lambda n: open(os.path.join(F, n), "rb").read()

# Parsing
apple = importer.parse_file("apple.vcf", read("apple.vcf"))
emily, dan, lisa, pizza, june = apple
assert (emily["first"], emily["last"], emily["middle"], emily["nickname"]) == ("Emily", "Carter", "Rose", "Em")
assert emily["bday"] == [12, 9, 1986] and emily["anniversary"] == [6, 21, 2012]
assert emily["email"] == "emily@example.com" and emily["phone"] == "(717) 555-0143"
assert {k: emily["address"][k] for k in ("line1", "line2", "city", "state", "postal_code", "country", "label")} == {"line1": "418 Maple Ave", "line2": "", "city": "York", "state": "PA", "postal_code": "17403", "country": "United States", "label": "Home"}
assert dan["bday"] == [3, 14, None], dan["bday"]                 # Apple's 1604 = no year
assert lisa["address"]["line1"] == "22 Harbor View Dr" and lisa["address"]["line2"] == "Apt 4B"
assert pizza["org"] == "Joe's Pizza" and not pizza["first"]
assert june["address"] is None
v21 = importer.parse_file("x.vcf", read("outlook21.vcf"))[0]
assert (v21["first"], v21["last"], v21["address"]["city"], v21["bday"]) == ("Jürgen", "Müller", "Lancaster", [7, 4, 1970]), v21
g = importer.parse_file("google.csv", read("google.csv"))
assert [p["first"] for p in g] == ["James", "Priya", "Sam"]
assert g[0]["email"] == "james@example.com" and g[0]["address"]["line1"] == "3 Ridge Rd" and g[1]["bday"] == [8, 19, None]
o = importer.parse_file("contacts.csv", read("outlook.csv"))[0]
assert (o["first"], o["last"], o["bday"], o["anniversary"], o["address"]["postal_code"], o["phone"]) == ("Tony", "Russo", [3, 14, 1975], [6, 2, 2001], "17601", "717-555-0177"), o
print("parsing OK: Apple vCard 3.0, vCard 2.1 quoted-printable, Google CSV, Outlook CSV")

# Proposal and import through the web flow
c = TestClient(main.app)
c.post("/login", data={"username": "t", "password": "tttttttttt"})
c.post("/groups/new", data={"name": "Christmas Cards"})
c.post("/households/new", data={"name": "Nguyen, Lisa", "line1": "22 Harbor View Dr", "line2": "Apt 4B", "city": "Baltimore", "state": "MD", "postal_code": "21230"})
c.post("/households/1/members/new", data={"kind": "person", "first_name": "Lisa", "last_name": "Nguyen"})
r = c.post("/import", files={"file": ("apple.vcf", read("apple.vcf"), "text/vcard")})
assert r.status_code == 200 and "Choose who to import" in r.text, r.text[:300]
token = r.url.path.rsplit("/", 1)[-1]
page = r.text
assert "Carter, Emily &amp; Dan" in page, "same address (Ave vs Avenue) grouped into one household"
assert "Already in People" in page and "Business" in page
assert 'Add to existing household “Nguyen, Lisa”' in page
checked = set(re.findall(r'name="p" value="([\d-]+)" class="p-check" checked', page))
print("pre-ticked:", sorted(checked))
with get_db() as db: batch = importer.load_batch(db, token)
names = [[importer.display_name(p) for p in h["people"]] for h in batch]
print("proposed:", names)
# Import Carters + June, plus Lisa on purpose into her existing household; skip the pizza place
pick = []
for hi, h in enumerate(batch):
    for j, p in enumerate(h["people"]):
        if importer.display_name(p) in ("Emily Carter", "Dan Carter", "June Whitfield", "Lisa Nguyen"):
            pick.append(f"{hi}-{j}")
r = c.post(f"/import/{token}", data={"p": pick, "groups": ["1"]})
assert "Imported 4 people, 2 new households, 1 added to existing household" in r.text, re.findall(r'role="status">.*?</div>', r.text)
with get_db() as db:
    hh = {h["name"]: h for h in db.execute("SELECT * FROM households")}
    assert set(hh) == {"Nguyen, Lisa", "Carter, Emily & Dan", "Whitfield, June"}, set(hh)
    carters = hh["Carter, Emily & Dan"]
    assert carters["mailing_name"] == "The Carter Family"
    m = db.execute("SELECT * FROM members WHERE household_id=? ORDER BY first_name", (carters["id"],)).fetchall()
    assert [(x["first_name"], x["birth_month"], x["birth_year"]) for x in m] == [("Dan", 3, None), ("Emily", 12, 1986)]
    assert db.execute("SELECT COUNT(*) FROM important_dates WHERE household_id=? AND label='Anniversary'", (carters["id"],)).fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM members WHERE household_id=1").fetchone()[0] == 2   # Lisa added to existing
    assert db.execute("SELECT COUNT(*) FROM addresses WHERE household_id=?", (carters["id"],)).fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM group_members WHERE group_id=1").fetchone()[0] == 3
    assert db.execute("SELECT COUNT(*) FROM import_batches").fetchone()[0] == 0
assert "expired" in c.get(f"/import/{token}").text   # batch is gone after import
# Unticking "add to existing" makes a separate household
r = c.post("/import", files={"file": ("google.csv", read("google.csv"), "text/csv")}); tok = r.url.path.rsplit("/", 1)[-1]
with get_db() as db: b = importer.load_batch(db, tok)
oka = next(i for i, h in enumerate(b) if h["name"] == "Okafor, James & Priya")
r = c.post(f"/import/{tok}", data={"p": [f"{oka}-0", f"{oka}-1"]})
assert "Imported 2 people, 1 new household" in r.text
# Bad file
r = c.post("/import", files={"file": ("x.txt", b"hello world", "text/plain")})
assert "No contacts found" in r.text
print("IMPORT TESTS PASS")

# --- Mac Contacts export problems: duplicate cards, work address first, missing ZIP, ZIP+4, unit spellings ---
mac = importer.parse_file("mac.vcf", read("mac_tricky.vcf"))
by = {importer.display_name(p): p for p in mac}
assert len(mac) == 5 and by["Emily Carter"]["cards"] == 2, [importer.display_name(p) for p in mac]
em = by["Emily Carter"]
assert em["address"]["line1"] == "418 Maple Ave", "home address beats a preferred work address"
assert em["phone"] == "(717) 555-0143" and em["email"] == "emily@example.com", "combined cards keep both"
assert [a["label"] for a in em["addresses"]] == ["Home", "Work"]
assert by["Maria Russo"]["address"]["line1"] == "1907 Orchard Ln" and by["Maria Russo"]["address"]["line2"] == "Apt 2"
assert [a["label"] for a in by["Maria Russo"]["addresses"]] == ["Home", "Lake House"]
assert by["Sue Hart"]["address"]["label"] == "Work", "a work address is still used when it's the only one"
with get_db() as db:
    db.execute("DELETE FROM members"); db.execute("DELETE FROM households")
    prop = importer.propose(db, mac)
groups = {h["name"]: h for h in prop}
print("mac proposal:", list(groups))
assert "Carter, Emily & Dan" in groups, "418 Maple Ave 17403 and 418 Maple Avenue (no ZIP) York are one household"
assert "Russo, Maria & Tony" in groups, "Orchard Ln Apt 2, 17601-4123 and Orchard Lane, Apt 2, 17601 are one household"
assert len(groups["Carter, Emily & Dan"]["address_options"]) == 2      # home + Emily's work
# Import, choosing Emily's work address for the Carters, then undo
r = c.post("/import", files={"file": ("mac.vcf", read("mac_tricky.vcf"), "text/vcard")}); tok = r.url.path.rsplit("/", 1)[-1]
assert "2 cards combined" in r.text and 'name="addr-' in r.text
with get_db() as db: b = importer.load_batch(db, tok)
ci = next(i for i, h in enumerate(b) if h["name"] == "Carter, Emily & Dan")
work = next(i for i, o in enumerate(b[ci]["address_options"]) if o["label"] == "Work")
picks = [f"{i}-{j}" for i, h in enumerate(b) for j in range(len(h["people"]))]
r = c.post(f"/import/{tok}", data={"p": picks, f"addr-{ci}": str(work)})
assert "Imported 5 people, 3 new households" in r.text, re.findall(r'role="status">.*?</div>', r.text)
with get_db() as db:
    h = db.execute("SELECT * FROM households WHERE name='Carter, Emily & Dan'").fetchone()
    assert db.execute("SELECT line1 FROM addresses WHERE household_id=?", (h["id"],)).fetchone()[0] == "100 E Market St"
assert "Undo last import (5 people)" in c.get("/settings").text
r = c.post("/import-undo")
assert "removed 5 people and 3 households" in r.text, re.findall(r'role="status">.*?</div>', r.text)
with get_db() as db:
    assert db.execute("SELECT COUNT(*) FROM members").fetchone()[0] == 0
print("MAC EXPORT FIXES PASS")

# Duplicates page: two copies of Tony Russo, one alone in its household
c.post("/households/new", data={"name": "Russo, Tony & Maria", "line1": "1907 Orchard Ln", "postal_code": "17601"})
with get_db() as db:
    h1 = db.execute("SELECT id FROM households WHERE name='Russo, Tony & Maria'").fetchone()[0]
c.post(f"/households/{h1}/members/new", data={"kind": "person", "first_name": "Tony", "last_name": "Russo"})
c.post(f"/households/{h1}/members/new", data={"kind": "person", "first_name": "Maria", "last_name": "Russo"})
c.post("/households/new", data={"name": "Russo, Tony"})
with get_db() as db: h2 = db.execute("SELECT id FROM households WHERE name='Russo, Tony'").fetchone()[0]
c.post(f"/households/{h2}/members/new", data={"kind": "person", "first_name": "Tony", "last_name": "russo"})
assert "Review 1 possible duplicate" in c.get("/settings").text
page = c.get("/duplicates").text
assert page.count('action="/members/') == 2
with get_db() as db: dup = db.execute("SELECT id FROM members WHERE household_id=?", (h2,)).fetchone()[0]
r = c.post(f"/members/{dup}/delete", data={"next": "/duplicates", "delete_empty": "1"})
assert "now-empty household" in r.text and "No duplicates found" in r.text
with get_db() as db: assert not db.execute("SELECT 1 FROM households WHERE id=?", (h2,)).fetchone()
print("DUPLICATES PAGE PASS")

# Delete all contacts: households and their contents go, accounts/groups/reminders stay, backup saved
c.post("/reminders/new", data={"title": "Mail cards", "date": "2026-12-10", "repeat": "1"})
r = c.post("/settings/clear-contacts")
assert "Deleted" in r.text and "backups/people-before-clear-" in r.text
with get_db() as db:
    for t in ("households", "members", "addresses", "important_dates", "group_members", "card_log"):
        assert db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0, t
    assert db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM groups").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM reminders").fetchone()[0] == 1
assert any(f.startswith("people-before-clear-") for f in os.listdir(os.path.join(D, "backups")))
print("CLEAR CONTACTS PASS")

# --- Partners whose cards list different first addresses (the Gabe and Olivia Adams case) ---
raw = read("mac_partners.vcf").decode()
cards = importer.parse_file("p.vcf", raw.encode())
gabe = next(p for p in cards if p["first"] == "Gabe")
assert [a["label"] for a in gabe["addresses"]] == ["Home", "Home", "Other"], gabe["addresses"]   # "x-" is not a real label
with get_db() as db:
    names = [h["name"] for h in importer.propose(db, cards)]
assert "Adams, Gabe" in names and "Adams, Olivia" in names, names            # no link: kept apart...
with get_db() as db:
    prop = importer.propose(db, cards)
gi = next(i for i, h in enumerate(prop) if h["name"] == "Adams, Gabe")
oi = next(i for i, h in enumerate(prop) if h["name"] == "Adams, Olivia")
assert oi in prop[gi]["combine"] and gi in prop[oi]["combine"]               # ...but offered to combine
# Combining on the selection screen: Olivia joins Gabe at Voelkel
r = c.post("/import", files={"file": ("p.vcf", raw.encode(), "text/vcard")}); tok = r.url.path.rsplit("/", 1)[-1]
assert "Combine with Adams, Olivia (shared address)" in r.text
with get_db() as db: b = importer.load_batch(db, tok)
gi = next(i for i, h in enumerate(b) if h["name"] == "Adams, Gabe"); oi = next(i for i, h in enumerate(b) if h["name"] == "Adams, Olivia")
r = c.post(f"/import/{tok}", data={"p": [f"{gi}-0", f"{oi}-0"], f"combine-{oi}": str(gi), f"addr-{gi}": "0"})
assert "Imported 2 people, 1 new household" in r.text, re.findall(r'role="status">.*?</div>', r.text)
with get_db() as db:
    h = db.execute("SELECT * FROM households WHERE name='Adams, Gabe & Olivia'").fetchone()
    assert h and h["mailing_name"] == "The Adams Family"
    assert db.execute("SELECT line1 FROM addresses WHERE household_id=?", (h["id"],)).fetchone()[0] == "2829 Voelkel Ave"
c.post("/import-undo")
# With a spouse link on the card, they're grouped automatically at the address both list (Voelkel),
# while Mark (Hepplewhite, also on Gabe's card but not linked) stays separate
linked = raw.replace("BDAY:1991-07-21", "BDAY:1991-07-21\nitem3.X-ABRELATEDNAMES;type=pref:Olivia Adams\nitem3.X-ABLabel:_$!<Spouse>!$_")
with get_db() as db:
    prop = importer.propose(db, importer.parse_file("p.vcf", linked.encode()))
by = {h["name"]: h for h in prop}
print("with spouse link:", list(by))
assert "Adams, Gabe & Olivia" in by and by["Adams, Gabe & Olivia"].get("partnered")
assert by["Adams, Gabe & Olivia"]["address"]["line1"] == "2829 Voelkel Ave"
assert by["Adams, Gabe & Olivia"]["address_options"][0]["line1"] == "2829 Voelkel Ave"
assert "Adams, Mark" in by
print("PARTNER GROUPING PASS")

# --- Other addresses on the cards are kept as address history ---
r = c.post("/import", files={"file": ("p.vcf", linked.encode(), "text/vcard")}); tok = r.url.path.rsplit("/", 1)[-1]
with get_db() as db: b = importer.load_batch(db, tok)
gi = next(i for i, h in enumerate(b) if h["name"] == "Adams, Gabe & Olivia")
c.post(f"/import/{tok}", data={"p": [f"{gi}-0", f"{gi}-1"]})
with get_db() as db:
    h = db.execute("SELECT id FROM households WHERE name='Adams, Gabe & Olivia'").fetchone()
    rows = db.execute("SELECT line1, is_current, notes FROM addresses WHERE household_id=? ORDER BY is_current DESC, line1", (h["id"],)).fetchall()
print([tuple(r) for r in rows])
assert [(r[0], r[1]) for r in rows] == [("2829 Voelkel Ave", 1), ("2426 Hepplewhite Dr", 0), ("260 Whitehaven Drive", 0)], rows
page = c.get(f"/households/{h['id']}").text
assert "Address history" in page and "card (Home)" in page, re.findall(r"From [^<]*", page)
c.post("/import-undo")

# --- Combining two households afterwards (the Holland case) ---
with get_db() as db:
    ross = db.execute("INSERT INTO households(name, notes) VALUES ('Holland, Ross', 'Ross note')").lastrowid
    emily = db.execute("INSERT INTO households(name) VALUES ('Holland, Emily')").lastrowid
    db.execute("INSERT INTO members(household_id, first_name, last_name) VALUES (?, 'Ross', 'Holland')", (ross,))
    em = db.execute("INSERT INTO members(household_id, first_name, last_name) VALUES (?, 'Emily', 'Holland')", (emily,)).lastrowid
    db.execute("INSERT INTO important_dates(household_id, member_id, label, month, day) VALUES (?, ?, 'Birthday', 3, 4)", (emily, em))
    db.execute("INSERT INTO addresses(household_id, line1, city, state, postal_code, is_current) VALUES (?, '1 Oak St', 'York', 'PA', '17401', 1)", (ross,))
    db.execute("INSERT INTO addresses(household_id, line1, city, state, postal_code, is_current) VALUES (?, '9 Elm St', 'Dover', 'PA', '17315', 1)", (emily,))
    db.execute("INSERT INTO addresses(household_id, line1, city, state, postal_code, is_current) VALUES (?, '1 Oak Street', 'York', 'PA', '17401', 0)", (emily,))
    g = db.execute("INSERT INTO groups(name) VALUES ('Xmas test')").lastrowid
    db.execute("INSERT INTO group_members VALUES (?, ?)", (g, emily))
    db.execute("INSERT INTO card_log VALUES (?, ?, 2025, 1, 0)", (g, emily))
assert "Combine with another household" in c.get(f"/households/{emily}").text
r = c.post(f"/households/{emily}/merge", data={"into": str(ross)})
assert r.url.path == f"/households/{ross}" and "Combined Holland, Emily into Holland, Ross &amp; Emily" in r.text, r.text[:300]
with get_db() as db:
    assert not db.execute("SELECT 1 FROM households WHERE id=?", (emily,)).fetchone()
    h = db.execute("SELECT * FROM households WHERE id=?", (ross,)).fetchone()
    assert h["name"] == "Holland, Ross & Emily" and h["mailing_name"] == "The Holland Family" and h["notes"] == "Ross note"
    assert db.execute("SELECT COUNT(*) FROM members WHERE household_id=?", (ross,)).fetchone()[0] == 2
    assert db.execute("SELECT household_id FROM important_dates WHERE member_id=?", (em,)).fetchone()[0] == ross
    assert db.execute("SELECT 1 FROM group_members WHERE group_id=? AND household_id=?", (g, ross)).fetchone()
    assert db.execute("SELECT sent FROM card_log WHERE group_id=? AND household_id=? AND year=2025", (g, ross)).fetchone()[0] == 1
    addrs = db.execute("SELECT line1, is_current, notes FROM addresses WHERE household_id=? ORDER BY is_current DESC", (ross,)).fetchall()
    assert [(a[0], a[1]) for a in addrs] == [("1 Oak St", 1), ("9 Elm St", 0)], [tuple(a) for a in addrs]   # duplicate Oak dropped
    assert addrs[1][2] == "From Holland, Emily"
print("HOUSEHOLD MERGE PASS")

# --- Other names: several allowed, old maiden names carried over ---
with get_db() as db:
    old = db.execute("INSERT INTO members(household_id, first_name, last_name, maiden_name) VALUES (?, 'Ann', 'Lee', 'Park')", (ross,)).lastrowid
from app.db import init_db
init_db()
with get_db() as db:
    row = db.execute("SELECT maiden_name, other_names FROM members WHERE id=?", (old,)).fetchone()
    assert row["other_names"] == "Park" and row["maiden_name"] is None
c.post(f"/members/{old}/edit", data={"kind": "person", "first_name": "Ann", "last_name": "Lee",
                                      "other_names": ["Park", " Kim  Smith ", "", "park"]})
with get_db() as db:
    assert db.execute("SELECT other_names FROM members WHERE id=?", (old,)).fetchone()[0] == "Park\nKim Smith"
assert "Holland, Ross &amp; Emily" in c.get("/households?q=Kim+Smith").text
form = c.get(f"/members/{old}/edit").text
assert form.count('name="other_names"') == 2 and "Add another name" in form
print("OTHER NAMES PASS")

# --- Out of date flag, past records, field order ---
with get_db() as db:
    hid = db.execute("INSERT INTO households(name, mailing_name) VALUES ('Park, Ann', 'Ann Park')").lastrowid
    db.execute("INSERT INTO addresses(household_id, line1, city, state, postal_code, is_current) VALUES (?, '5 Pine St', 'York', 'PA', '17401-2233', 1)", (hid,))
    g = db.execute("INSERT INTO groups(name) VALUES ('Flag test')").lastrowid
    db.execute("INSERT INTO group_members VALUES (?, ?)", (g, hid))
assert "Mark as out of date" in c.get(f"/households/{hid}").text
r = c.post(f"/households/{hid}/followup", data={"note": "Heard they moved to Ohio"})
assert "May be out of date" in r.text and "Heard they moved to Ohio" in r.text and "Mark as up to date" in r.text
with get_db() as db:
    h = db.execute("SELECT * FROM households WHERE id=?", (hid,)).fetchone()
    assert h["followup_since"] and db.execute("SELECT line1 FROM addresses WHERE household_id=? AND is_current=1", (hid,)).fetchone()[0] == "5 Pine St"
assert "Needs follow-up" in c.get("/").text
assert "May be out of date" in c.get("/households").text
assert "May be out of date: Heard they moved to Ohio" in c.get(f"/groups/{g}").text
pr = c.get(f"/groups/{g}/print").text
assert "MAY BE OUT OF DATE: Heard they moved to Ohio" in pr and "1 marked" in pr and "5 Pine St" in pr
lab = c.get(f"/groups/{g}/labels").text
assert "1 may be out of date" in lab and 'class="label stale"' in lab and "5 Pine St" in lab
assert "Heard they moved to Ohio" in c.get(f"/groups/{g}/export.csv").text
assert "out_of_date_since" in c.get("/export/all.csv").text
c.post(f"/households/{hid}/followup", data={"note": "Moved to Columbus"})
with get_db() as db: assert db.execute("SELECT followup_note FROM households WHERE id=?", (hid,)).fetchone()[0] == "Moved to Columbus"
c.post(f"/households/{hid}/followup", data={"action": "clear"})
assert "May be out of date" not in c.get(f"/groups/{g}/print").text and "Needs follow-up" not in c.get("/").text
print("FOLLOW-UP FLAG PASS")

# Past address with dates: straight into history, not current, not checked
r = c.post(f"/households/{hid}/addresses/new", data={"past": "1", "line1": "12 Old Rd", "city": "Dover", "state": "PA", "postal_code": "17315",
                                                    "start_date": "2010-06-01", "end_date": "2018-08-15"})
assert "Past address added" in r.text
with get_db() as db:
    a = db.execute("SELECT * FROM addresses WHERE line1='12 Old Rd'").fetchone()
    assert (a["is_current"], a["start_date"], a["end_date"], a["street_queued"]) == (0, "2010-06-01", "2018-08-15", 0)
    assert db.execute("SELECT line1 FROM addresses WHERE household_id=? AND is_current=1", (hid,)).fetchone()[0] == "5 Pine St"
assert "2010-06-01 to 2018-08-15" in c.get(f"/households/{hid}").text
# Past person and pet
form = c.get(f"/households/{hid}/members/new?past=1").text
assert "no longer in the household" in form and 'id="past" checked' in form
assert form.index('name="first_name"') < form.index('name="middle_name"') < form.index('name="last_name"')
c.post(f"/households/{hid}/members/new", data={"kind": "person", "first_name": "Sam", "last_name": "Park", "past": "1", "reason": "Moved out", "past_date": "2019-05-01"})
c.post(f"/households/{hid}/members/new", data={"kind": "pet", "first_name": "Rex", "species": "Dog", "past": "1", "reason": "Passed away"})
c.post(f"/households/{hid}/members/new", data={"kind": "person", "first_name": "Ann", "last_name": "Park"})
with get_db() as db:
    ms = {r["first_name"]: (r["archived"], r["archived_reason"], r["archived_date"]) for r in db.execute("SELECT * FROM members WHERE household_id=?", (hid,))}
assert ms == {"Sam": (1, "Moved out", "2019-05-01"), "Rex": (1, "Passed away", None), "Ann": (0, None, None)}, ms
page = c.get(f"/households/{hid}").text
assert "Archived" in page and "Add a past pet" in page
print("PAST RECORDS PASS")
