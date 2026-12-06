"""Photo reading through a fake Google Cloud Vision: envelope with two addresses, fallback on errors."""
import io, json, os, shutil, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
D = "/tmp/people-vision-test"; shutil.rmtree(D, ignore_errors=True); os.makedirs(D)
os.environ.update(DATA_DIR=D, COOKIE_SECURE="0", INITIAL_USERNAME="t", INITIAL_PASSWORD="tttttttttt",
                  GOOGLE_MAPS_API_KEY="gkey", GOOGLE_VISION_MONTHLY_LIMIT="4")
import httpx
from PIL import Image
from fastapi.testclient import TestClient
from app import main, ocr
from app.db import get_db

ENVELOPE = "Ross Holland\n12 Birch Ln\nDover, PA 17315\nUSA FOREVER\nMichael Garrety\n2716 Fairway Dr\nYork, PA 17402"
state = {"mode": "ok", "calls": 0}
def handler(req):
    state["calls"] += 1
    body = json.loads(req.content)
    assert req.url.params["key"] == "gkey"
    feat = body["requests"][0]["features"][0]["type"]; assert feat == "DOCUMENT_TEXT_DETECTION"
    img = Image.open(io.BytesIO(__import__("base64").b64decode(body["requests"][0]["image"]["content"])))
    assert max(img.size) <= 2048 and img.format == "JPEG"
    if state["mode"] == "disabled":
        return httpx.Response(403, json={"error": {"code": 403, "message": "Cloud Vision API has not been used in project 123 before or it is disabled."}})
    return httpx.Response(200, json={"responses": [{"fullTextAnnotation": {"text": ENVELOPE}}]})
ocr._tesseract = lambda data: {"found": False, "text": "", "line1": "", "city": "", "state": "", "postal_code": ""}  # CI has no Tesseract
ocr._vision_client = lambda: httpx.Client(transport=httpx.MockTransport(handler))

def photo():
    b = io.BytesIO(); Image.new("RGB", (4000, 3000), "white").save(b, "JPEG"); return b.getvalue()

c = TestClient(main.app)
c.post("/login", data={"username": "t", "password": "tttttttttt"})
r = c.post("/api/scan-address", files={"photo": ("p.jpg", photo(), "image/jpeg")}).json()
assert r["engine"] == "google" and r["found"], r
assert (r["name"], r["line1"]) == ("Ross Holland", "12 Birch Ln"), r          # return address first
assert [a["line1"] for a in r["alternatives"]] == ["2716 Fairway Dr"]
assert "Photos are read by Google Cloud Vision" in c.get("/settings").text

# The recipient's own address is on file, so the other one is chosen even when listed first
with get_db() as db:
    h = db.execute("INSERT INTO households(name) VALUES ('Garrety')").lastrowid
    db.execute("INSERT INTO addresses(household_id, line1, city, state, postal_code, is_current) VALUES (?, '2716 Fairway Dr', 'York', 'PA', '17402', 1)", (h,))
ENVELOPE = "Michael Garrety\n2716 Fairway Dr\nYork, PA 17402\n\nRoss Holland\n12 Birch Ln\nDover, PA 17315"
r = c.post("/api/scan-address", files={"photo": ("p.jpg", photo(), "image/jpeg")}).json()
assert r["line1"] == "12 Birch Ln" and r["alternatives"][0]["line1"] == "2716 Fairway Dr", r

# Vision not enabled: falls back to Tesseract, and Settings says why
state["mode"] = "disabled"
r = c.post("/api/scan-address", files={"photo": ("p.jpg", photo(), "image/jpeg")}).json()
assert r["engine"] == "tesseract", r
s = c.get("/settings").text
assert "Google didn" in s and "has not been used in project" in s
state["mode"] = "ok"
r = c.post("/api/scan-address", files={"photo": ("p.jpg", photo(), "image/jpeg")}).json()
assert r["engine"] == "google"

# Monthly cap: after 4 calls, Google isn't asked
n = state["calls"]
r = c.post("/api/scan-address", files={"photo": ("p.jpg", photo(), "image/jpeg")}).json()
assert r["engine"] == "tesseract" and state["calls"] == n and "allowance used" in c.get("/settings").text
print("VISION TESTS PASS")
