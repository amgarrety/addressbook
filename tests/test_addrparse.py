import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.addrparse import parse, parse_all

CASES = [
 ("JOHN & JANE SMITH\n123 MAIN ST APT 4B\nYORK PA 17403-1234",
  dict(name="John & Jane Smith", line1="123 Main St", line2="Apt 4B", city="York", state="PA", postal_code="17403-1234", household="Smith, John & Jane")),
 ("The Carter Family\n418 Maple Ave\nYork, PA 17403",
  dict(name="The Carter Family", line1="418 Maple Ave", city="York", state="PA", postal_code="17403", household="Carter")),
 ("12 Willow Ct, Dallastown, PA 17313",
  dict(line1="12 Willow Ct", city="Dallastown", state="PA", postal_code="17313", name="")),
 ("Lisa Nguyen\n22 Harbor View Dr\nUnit 4\nBaltimore, MD 21230",
  dict(name="Lisa Nguyen", line1="22 Harbor View Dr", line2="Unit 4", city="Baltimore", state="MD", postal_code="21230")),
 ("MARY O'BRIEN\nPO BOX 512\nRED LION PA 17356",
  dict(name="Mary O'Brien", line1="PO Box 512", city="Red Lion", state="PA", postal_code="17356")),
 ("TONY RUSSO\n1907 N ORCHARD LN\nLANCASTER, PA. 17601\nRETURN SERVICE REQUESTED",
  dict(name="Tony Russo", line1="1907 N Orchard Ln", city="Lancaster", state="PA", postal_code="17601")),
 ("Dan McAllister\n77 SE Ridge Road #210\nPortland OR 97214",
  dict(name="Dan McAllister", line1="77 SE Ridge Road", line2="#210", city="Portland", state="OR", postal_code="97214")),
 ("just some words", dict(found=False)),
]
bad = 0
for text, want in CASES:
    got = parse(text)
    diffs = {k: (got.get(k), v) for k, v in want.items() if got.get(k) != v}
    if diffs: bad += 1; print("FAIL", repr(text[:30]), diffs)
print(f"{len(CASES)-bad}/{len(CASES)} parser cases pass")
assert bad == 0

# --- Who a label is addressed to ---
from app.names import from_lines
NAME_CASES = [
  (["John Smith"], "Smith, John", [("John", "Smith")]),
  (["Mr. John A. Smith Jr."], "Smith, John", [("John", "Smith")]),
  (["John & Jane Smith"], "Smith, John & Jane", [("John", "Smith"), ("Jane", "Smith")]),
  (["John and Jane Smith and family"], "Smith, John & Jane", [("John", "Smith"), ("Jane", "Smith")]),
  (["Mr. & Mrs. John Smith"], "Smith, John", [("John", "Smith")]),
  (["Dr. and Mrs. John Smith"], "Smith, John", [("John", "Smith")]),
  (["John Smith & Jane Doe"], "Smith, John & Jane Doe", [("John", "Smith"), ("Jane", "Doe")]),
  (["John, Jane & Billy Smith"], "Smith, John, Jane & Billy", [("John", "Smith"), ("Jane", "Smith"), ("Billy", "Smith")]),
  (["The Smith Family"], "Smith", []),
  (["The Smiths"], "Smith", []),
  (["Ross Holland", "Kate Holland"], "Holland, Ross & Kate", [("Ross", "Holland"), ("Kate", "Holland")]),
  (["First Baptist Church"], "First Baptist Church", []),
]
for lines, household, people in NAME_CASES:
    r = from_lines(lines)
    assert r["household"] == household and [(p["first"], p["last"]) for p in r["people"]] == people, (lines, r)
assert from_lines(["Ross Holland", "Kate Holland"])["mailing_name"] == "Ross & Kate Holland"
assert from_lines(["Dan & Emily Carter", "and family"])["mailing_name"] == "Dan & Emily Carter and family"
r = parse("USA FOREVER\nMR & MRS JOHN SMITH\n45 ELM ST\nDOVER PA 17315")
assert (r["name"], r["household"], r["people"][0]["first"]) == ("Mr & Mrs John Smith", "Smith, John", "John"), r
print(f"{len(NAME_CASES)}/{len(NAME_CASES)} name cases pass")

# --- Real envelopes (as Google would read them) ---
ENVELOPES = [
  ("Karalisa, Amos, and Miles\n352 Ridge Road\nFawn Grove PA 17321", ["Karalisa", "Amos", "Miles"], "352 Ridge Road", 1),
  ("The Schoofs-\nWeisensel Family\n126 Vine Street\nDelavan WI 53115", [], "126 Vine Street", 1),
  ("The Garretys\n2716 Fairway Drive\nYork PA, 17402\nThe Dellingers\n900 S. Russell St.\nYork PA 17402", [], "900 S. Russell St", 2),
  ("The Garretys\n2716 Fairway Drive\nYork PA, 17402\nRonni and Jon Cepillo\n8882 Tenbury Ct.\nBristow VA 20136", ["Ronni", "Jon"], "8882 Tenbury Ct", 2),
]
for text, firsts, street, blocks in ENVELOPES:
    found = parse_all(text)
    r = found[-1]
    assert len(found) == blocks and r["line1"] == street and [p["first"] for p in r.get("people", [])] == firsts, (text, found)
assert parse_all(ENVELOPES[1][0])[0]["household"] == "Schoofs-Weisensel"
assert parse_all(ENVELOPES[2][0])[0]["postal_code"] == "17402"   # "York PA, 17402"
print(f"{len(ENVELOPES)}/{len(ENVELOPES)} envelopes pass")
