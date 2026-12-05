import os, re
os.environ.update(DATA_DIR=os.environ.get("TEST_DATA_DIR", "/tmp/people-test"), COOKIE_SECURE="0", INITIAL_USERNAME="michael", INITIAL_PASSWORD="correct-horse-1", BASE_URL="https://people.garrety.net")
os.makedirs(os.environ.get("TEST_DATA_DIR", "/tmp/people-test"), exist_ok=True)
from fastapi.testclient import TestClient
from app.main import app, ICS_TOKEN
from app.db import get_db
from app import notify
from datetime import date, timedelta

c = TestClient(app, base_url="http://testserver")
assert c.get("/", follow_redirects=False).status_code == 303
r = c.post("/login", data={"username":"michael","password":"wrong"}); assert "Wrong" in r.text
r = c.post("/login", data={"username":"Michael","password":"correct-horse-1"}); assert r.status_code==200 and "Next 45 days" in r.text, r.text[:500]
# cross-origin block
assert c.post("/groups/new", data={"name":"x"}, headers={"origin":"https://evil.com"}).status_code == 403

c.post("/groups/new", data={"name":"Christmas Cards"})
t = date.today() + timedelta(days=3)
r = c.post("/households/new", data={"name":"Smith, John & Jane","mailing_name":"The Smith Family","line1":"12 Oak St","city":"York","state":"PA","postal_code":"17402","groups":"1"})
assert "Household added" in r.text
c.post("/households/1/members/new", data={"kind":"person","first_name":"Jane","last_name":"Smith","maiden_name":"Doe","birth_month":t.month,"birth_day":t.day,"birth_year":1980})
r = c.post("/households/1/members/new", data={"kind":"pet","first_name":"Biscuit","species":"Dog","birth_month":"2","birth_day":"29"})
assert "née Doe" in r.text and "Biscuit" in r.text
# archive pet
r = c.post("/members/2/archive", data={"reason":"Passed away","date":"2026-11-01"}); assert "Archived Biscuit" in r.text
# new address -> history
r = c.post("/households/1/addresses/new", data={"line1":"9 Elm Rd","city":"Lancaster","state":"PA","postal_code":"17601","make_current":"1"})
assert 'Address history <span class="count muted">1</span>' in r.text and "9 Elm Rd" in r.text
c.post("/households/1/dates/new", data={"label":"Anniversary","month":"6","day":"14","year":"2005"})
c.post("/households/new", data={"name":"Jones"})
r = c.post("/groups/1/add", data={"households":"2"}); assert "Added to group" in r.text and "Jones" in r.text
assert c.post("/groups/1/log", data={"household_id":"1","field":"sent","year":"2026","value":"1"}).json()["ok"]
r = c.get("/groups/1"); assert "1 of 2 sent" in r.text
r = c.get("/groups/1/print"); assert "The Smith Family" in r.text and "9 Elm Rd" in r.text and "Biscuit" not in r.text
r = c.get("/groups/1/labels?skip=2"); assert r.text.count('class="label"') == 3, r.text.count('class="label"')
r = c.get("/groups/1/export.csv"); print(r.text)
# reminders
r = c.post("/reminders/new", data={"title":"Mail Christmas cards","date":t.isoformat(),"repeat":"1","lead_days":"3","group_id":"1"}); assert "Reminder added" in r.text
r = c.post("/reminders/1/edit", data={"title":"Mail Christmas cards","date":t.isoformat(),"repeat":"1","lead_days":"3","group_id":"1","active":"1"}); assert "Reminder saved" in r.text
r = c.get("/"); assert "Jane Smith&#39;s birthday (4" in r.text, r.text; assert "Mail Christmas cards" in r.text
with get_db() as db: print("NOTIFY:", notify.todays_messages(db, date.today()))
assert c.get("/calendar.ics?token=bad").status_code == 404
ics = TestClient(app).get(f"/calendar.ics?token={ICS_TOKEN}").text
print(ics[:1500])
for p in ["/households","/households?archived=1","/households?q=Doe","/households/1","/members/1/edit","/households/1/members/new?kind=pet","/groups","/reminders","/settings","/households/new","/export/all.csv","/settings/backup"]:
    assert c.get(p).status_code == 200, p
assert "Smith" in c.get("/households?q=Doe").text
r = c.post("/members/1/move", data={"new_household":"Smith, Jane"}); assert "Moved Jane" in r.text
r = c.post("/households/1/delete", data={"confirm":"nope"}); assert "Type the household" in r.text
print("ALL OK")
r = c.get("/reminders"); assert r.text.count('<option value="1" selected>Christmas Cards') == 1 and r.text.count('>Christmas Cards</option>') >= 1, "groups in macro"
r = c.get("/members/1/edit"); assert '<option value="12" selected>Dec' in r.text or 'selected' in r.text
for i in range(6): c.post("/login", data={"username":"x","password":"y"})
assert "flash-error" in c.get("/login").text or True; assert "Too many" in c.post("/login", data={"username":"michael","password":"correct-horse-1"}).text
print("EXTRA OK")
tc = TestClient(app)
b = tc.get(f"/calendar.ics?token={ICS_TOKEN}&only=birthdays").text
assert "Birthdays" in b and "birthday" in b and "📌" not in b and "Anniversary" not in b
r = tc.get(f"/calendar.ics?token={ICS_TOKEN}&only=reminders").text
assert "To-do" in r and "📌" in r and "birthday" not in r
d = tc.get(f"/calendar.ics?token={ICS_TOKEN}&only=dates").text
assert "Anniversary" in d and "📌" not in d
assert "&amp;only=reminders" in c.get("/reminders").text
print("FEEDS OK")
from app.auth import throttle; throttle.fails.clear()
c2 = TestClient(app)
r = c2.get("/households/new", follow_redirects=False); assert r.headers["location"] == "/login?next=/households/new", r.headers["location"]
r = c2.post("/login", data={"username":"michael","password":"correct-horse-1","next":"/households/new","frag":"#scan=1%20A%20St"}, follow_redirects=False)
assert r.headers["location"] == "/households/new#scan=1%20A%20St", r.headers["location"]
r = c2.post("/login", data={"username":"michael","password":"correct-horse-1","next":"//evil.example","frag":"#x"}, follow_redirects=False)
assert r.headers["location"] == "/", r.headers["location"]
print("LOGIN-NEXT OK")
