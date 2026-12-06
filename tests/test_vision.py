"""Photo reading through a fake Google Cloud Vision: envelope with two addresses, fallback on errors."""
import io, json, os, shutil, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
D = "/tmp/people-vision-test"; shutil.rmtree(D, ignore_errors=True); os.makedirs(D)
os.environ.update(DATA_DIR=D, COOKIE_SECURE="0", INITIAL_USERNAME="t", INITIAL_PASSWORD="tttttttttt",
                  GOOGLE_MAPS_API_KEY="gkey", GOOGLE_VISION_MONTHLY_LIMIT="5")
import httpx
from PIL import Image
from fastapi.testclient import TestClient
from app import main, ocr
from app.db import get_db

def word(text, x, y, h, brk):
    w = len(text) * h * 0.6
    sym = [{"text": ch} for ch in text]
    sym[-1]["property"] = {"detectedBreak": {"type": brk}}
    return {"boundingBox": {"vertices": [{"x": x, "y": y}, {"x": x + w, "y": y}, {"x": x + w, "y": y + h}, {"x": x, "y": y + h}]},
            "symbols": sym}, w

def block(lines, x, y, h):
    """A block of text as Google describes it: words with boxes, line breaks at the end of each line."""
    words, top = [], y
    for line in lines:
        cx = x
        parts = line.split()
        for k, t in enumerate(parts):
            wd, w = word(t, cx, top, h, "LINE_BREAK" if k == len(parts) - 1 else "SPACE")
            words.append(wd); cx += w + h * 0.4
        top += h * 1.3
    xs = [v["x"] for wd in words for v in wd["boundingBox"]["vertices"]]
    ys = [v["y"] for wd in words for v in wd["boundingBox"]["vertices"]]
    return {"boundingBox": {"vertices": [{"x": min(xs), "y": min(ys)}, {"x": max(xs), "y": min(ys)}, {"x": max(xs), "y": max(ys)}, {"x": min(xs), "y": max(ys)}]},
            "paragraphs": [{"words": words}]}

def envelope(*blocks):
    text = "\n".join("\n".join(b[0]) for b in blocks)
    return {"text": text, "pages": [{"blocks": [block(*b) for b in blocks]}]}

GARRETY_LABEL = (["The Garretys", "2716 Fairway Drive", "York PA, 17402"], 100, 100, 22)
# Outgoing card: your small printed return label, the addressee handwritten large; nothing on file yet
ANNOTATION = envelope(GARRETY_LABEL, (["The Dellingers", "900 S. Russell St.", "York PA 17402"], 700, 600, 60))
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
    return httpx.Response(200, json={"responses": [{"fullTextAnnotation": ANNOTATION}]})
ocr._tesseract = lambda data: {"found": False, "text": "", "line1": "", "city": "", "state": "", "postal_code": ""}  # CI has no Tesseract
ocr._vision_client = lambda: httpx.Client(transport=httpx.MockTransport(handler))

def photo():
    b = io.BytesIO(); Image.new("RGB", (4000, 3000), "white").save(b, "JPEG"); return b.getvalue()

c = TestClient(main.app)
c.post("/login", data={"username": "t", "password": "tttttttttt"})
r = c.post("/api/scan-address", files={"photo": ("p.jpg", photo(), "image/jpeg")}).json()
assert r["engine"] == "google" and r["found"], r
assert (r["household"], r["line1"].replace(".", "")) == ("Dellinger", "900 S Russell St"), r     # the addressee, in larger writing
assert r["text"].startswith("The Dellingers") and "Garretys" not in r["text"]    # the box shows just that address
assert [a["label"] for a in r["alternatives"]] == ["The Garretys, 2716 Fairway Drive, York"], r["alternatives"]
assert "Garretys" in r["alternatives"][0]["text"]
assert "Photos are read by Google Cloud Vision" in c.get("/settings").text

# A handwritten address that Google splits into one block per line still reads as one address
ANNOTATION = envelope(GARRETY_LABEL, (["Ronni and Jon Cepillo"], 700, 600, 60), (["8882 Tenbury Ct."], 720, 680, 58),
                      (["Bristow VA 20136"], 690, 760, 61))
r = c.post("/api/scan-address", files={"photo": ("p.jpg", photo(), "image/jpeg")}).json()
assert (r["household"], r["line1"], r["postal_code"]) == ("Cepillo, Ronni & Jon", "8882 Tenbury Ct", "20136"), r
assert [p["first"] for p in r["people"]] == ["Ronni", "Jon"]

# A card you received: your own address (on file) is the large one, so the sender's return label is used
with get_db() as db:
    h = db.execute("INSERT INTO households(name) VALUES ('Garrety')").lastrowid
    db.execute("INSERT INTO addresses(household_id, line1, city, state, postal_code, is_current) VALUES (?, '2716 Fairway Dr', 'York', 'PA', '17402', 1)", (h,))
ANNOTATION = envelope((["Ross Holland", "12 Birch Ln", "Dover PA 17315"], 100, 100, 22),
                      (["Michael Garrety", "2716 Fairway Dr", "York PA 17402"], 700, 600, 60))
r = c.post("/api/scan-address", files={"photo": ("p.jpg", photo(), "image/jpeg")}).json()
assert r["line1"] == "12 Birch Ln" and r["alternatives"][0]["label"].startswith("Michael Garrety"), r

# Vision not enabled: falls back to Tesseract, and Settings says why
state["mode"] = "disabled"
r = c.post("/api/scan-address", files={"photo": ("p.jpg", photo(), "image/jpeg")}).json()
assert r["engine"] == "tesseract", r
s = c.get("/settings").text
assert "Google didn" in s and "has not been used in project" in s
state["mode"] = "ok"
r = c.post("/api/scan-address", files={"photo": ("p.jpg", photo(), "image/jpeg")}).json()
assert r["engine"] == "google"

# Monthly cap: after 5 calls, Google isn't asked
n = state["calls"]
r = c.post("/api/scan-address", files={"photo": ("p.jpg", photo(), "image/jpeg")}).json()
assert r["engine"] == "tesseract" and state["calls"] == n and "allowance used" in c.get("/settings").text
print("VISION TESTS PASS")
