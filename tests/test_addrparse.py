import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.addrparse import parse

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
