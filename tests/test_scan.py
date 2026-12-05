"""OCR end-to-end on synthetic return labels: clean crop, photo-like, rotated via EXIF."""
import io, os, sys, random
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DATA_DIR", "/tmp/people-scan-test"); os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
os.environ.update(COOKIE_SECURE="0", INITIAL_USERNAME="t", INITIAL_PASSWORD="tttttttttt")
from PIL import Image, ImageDraw, ImageFont, ImageFilter
from fastapi.testclient import TestClient
from app.main import app

FONT = next(p for p in ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"] if os.path.exists(p))
LINES = ["THE OKAFOR FAMILY", "3 RIDGE RD APT 2", "RED LION PA 17356-1102"]

def label(lines, size=34):
    f = ImageFont.truetype(FONT, size)
    im = Image.new("RGB", (760, 60 + len(lines) * (size + 14)), "white")
    d = ImageDraw.Draw(im)
    for i, l in enumerate(lines): d.text((30, 30 + i * (size + 14)), l, font=f, fill=(20, 20, 30))
    return im

def jpeg(im, q=80, exif_orientation=None):
    b = io.BytesIO()
    kw = {}
    if exif_orientation:
        ex = Image.Exif(); ex[0x0112] = exif_orientation; kw["exif"] = ex.tobytes()
    im.save(b, "JPEG", quality=q, **kw); return b.getvalue()

clean = label(LINES)
# Photo-like: label on a tan envelope, tilted 3 degrees, slightly blurred, lower contrast
env = Image.new("RGB", (1800, 1200), (214, 196, 160))
random.seed(1)
lab = clean.rotate(3, expand=True, fillcolor=(214, 196, 160))
env.paste(lab, (520, 430))
d = ImageDraw.Draw(env); d.text((80, 80), "FIRST-CLASS MAIL", font=ImageFont.truetype(FONT, 26), fill=(90, 80, 60))
photo = env.filter(ImageFilter.GaussianBlur(1.2))
# Stored sideways with EXIF orientation 6 (rotate 90 CW to view), like a phone portrait shot
sideways = clean.rotate(90, expand=True)

c = TestClient(app)
c.post("/login", data={"username": "t", "password": "tttttttttt"})
ok = 0
for name, data in [("clean crop", jpeg(clean)), ("photo of envelope", jpeg(photo, 70)), ("EXIF-rotated", jpeg(sideways, 85, 6))]:
    r = c.post("/api/scan-address", files={"photo": ("x.jpg", data, "image/jpeg")}).json()
    got = {k: r.get(k) for k in ("name", "line1", "line2", "city", "state", "postal_code", "found")}
    want = {"name": "The Okafor Family", "line1": "3 Ridge Rd", "line2": "Apt 2", "city": "Red Lion", "state": "PA", "postal_code": "17356-1102", "found": True}
    good = got == want; ok += good
    print(("PASS " if good else "FAIL ") + name, "" if good else got, "" if good else repr(r.get("text")))
bad = c.post("/api/scan-address", files={"photo": ("x.jpg", b"not an image", "image/jpeg")})
assert bad.status_code == 422 and "isn't an image" in bad.json()["error"]
assert c.post("/api/parse-address", data={"text": "12 Willow Ct, Dallastown, PA 17313"}).json()["found"]
print(f"{ok}/3 scans read correctly")
