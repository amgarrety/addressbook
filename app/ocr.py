"""Read an address from a photo. Photos are processed in memory and never saved.

With a Google API key that has the Cloud Vision API enabled (GOOGLE_VISION_API_KEY, or the same
GOOGLE_MAPS_API_KEY used for address verification), the photo goes to Google's document text recognition,
which reads print and handwriting far better than Tesseract. Google gives 1,000 free a month; a counter
here stops at GOOGLE_VISION_MONTHLY_LIMIT (default 900). Otherwise, or if Google fails, Tesseract on this
server reads it.
"""
import base64
import io
import logging
import os
from datetime import datetime, timezone

import httpx
import pytesseract
from PIL import Image, ImageFilter, ImageOps, UnidentifiedImageError

from .addrparse import parse, parse_all
from .db import get_db, meta_get, meta_set

log = logging.getLogger("people.ocr")

VISION_KEY = os.environ.get("GOOGLE_VISION_API_KEY") or os.environ.get("GOOGLE_MAPS_API_KEY")
VISION_URL = os.environ.get("GOOGLE_VISION_URL", "https://vision.googleapis.com/v1/images:annotate")
VISION_MONTHLY_LIMIT = int(os.environ.get("GOOGLE_VISION_MONTHLY_LIMIT", "900"))
VISION_SIDE = 2048

MAX_SIDE = 2400  # downscale huge phone photos; Tesseract is slow and no more accurate past this


class OCRError(Exception):
    pass


def _prepare(data: bytes) -> Image.Image:
    try:
        img = Image.open(io.BytesIO(data))
        img = ImageOps.exif_transpose(img)  # phones store rotation in EXIF
    except (UnidentifiedImageError, OSError):
        raise OCRError("That file isn't an image this server can read. Try a JPEG or PNG.")
    img = img.convert("L")
    scale = MAX_SIDE / max(img.size)
    if scale < 1:
        img = img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS)
    elif max(img.size) < 1200:  # small crops read better enlarged
        img = img.resize((img.width * 2, img.height * 2), Image.LANCZOS)
    img = ImageOps.autocontrast(img, cutoff=1)
    return img.filter(ImageFilter.SHARPEN)


def _month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def vision_used_this_month() -> int:
    with get_db() as db:
        month, _, n = meta_get(db, "google_vision_usage", "").partition(" ")
    return int(n) if month == _month() and n.isdigit() else 0


def _count_vision():
    with get_db() as db:
        month, _, n = meta_get(db, "google_vision_usage", "").partition(" ")
        n = int(n) + 1 if month == _month() and n.isdigit() else 1
        meta_set(db, "google_vision_usage", f"{_month()} {n}")


def vision_status() -> str:
    """'on', 'off' (no key), 'limit' (monthly cap reached) or 'error: …' (last call failed)."""
    if not VISION_KEY:
        return "off"
    if vision_used_this_month() >= VISION_MONTHLY_LIMIT:
        return "limit"
    with get_db() as db:
        err = meta_get(db, "google_vision_error", "")
    return f"error: {err}" if err else "on"


def _jpeg_for_vision(data: bytes) -> bytes:
    try:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
    except (UnidentifiedImageError, OSError):
        raise OCRError("That file isn't an image this server can read. Try a JPEG or PNG.")
    img = img.convert("RGB")
    scale = VISION_SIDE / max(img.size)
    if scale < 1:
        img = img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=88)
    return out.getvalue()


def _vision_client() -> httpx.Client:
    return httpx.Client(timeout=30)


def vision_text(data: bytes, client: httpx.Client | None = None) -> str | None:
    ann = vision_annotation(data, client)
    return None if ann is None else (ann.get("text") or "").strip()


def vision_annotation(data: bytes, client: httpx.Client | None = None) -> dict | None:
    """Google's reading of the photo (fullTextAnnotation: text plus where each word is), or None when
    Google isn't available (no key, cap reached, an error)."""
    if not VISION_KEY or vision_used_this_month() >= VISION_MONTHLY_LIMIT:
        return None
    body = {"requests": [{"image": {"content": base64.b64encode(_jpeg_for_vision(data)).decode()},
                          "features": [{"type": "DOCUMENT_TEXT_DETECTION"}],
                          "imageContext": {"languageHints": ["en"]}}]}
    own = client is None
    client = client or _vision_client()
    try:
        _count_vision()
        r = client.post(VISION_URL, params={"key": VISION_KEY}, json=body)
        res = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    except (httpx.HTTPError, ValueError) as e:
        log.warning("Google Vision unreachable: %s", e)
        return None
    finally:
        if own:
            client.close()
    err = res.get("error") or ((res.get("responses") or [{}])[0].get("error"))
    if r.status_code != 200 or err:
        msg = (err or {}).get("message") or f"HTTP {r.status_code}"
        log.warning("Google Vision refused the photo: %s", msg)
        with get_db() as db:
            meta_set(db, "google_vision_error", msg[:300])
        return None
    with get_db() as db:
        meta_set(db, "google_vision_error", "")
    return res["responses"][0].get("fullTextAnnotation") or {}


# ---------- layout: which text belongs together on the envelope ----------

def _box(b: dict) -> tuple[float, float, float, float]:
    v = [(p.get("x", 0), p.get("y", 0)) for p in (b.get("boundingBox") or {}).get("vertices", [])] or [(0, 0)]
    xs, ys = [p[0] for p in v], [p[1] for p in v]
    return min(xs), min(ys), max(xs), max(ys)


def _height(b: dict) -> float:
    """Text height of a word: the box's left edge (vertex 0 to 3), which holds even when the photo is turned."""
    v = (b.get("boundingBox") or {}).get("vertices", [])
    if len(v) < 4:
        return 0
    return ((v[3].get("x", 0) - v[0].get("x", 0)) ** 2 + (v[3].get("y", 0) - v[0].get("y", 0)) ** 2) ** 0.5


def _block_text(block: dict) -> tuple[str, list[float]]:
    out, heights = "", []
    for para in block.get("paragraphs", []):
        for word in para.get("words", []):
            heights.append(_height(word))
            for sym in word.get("symbols", []):
                out += sym.get("text", "")
                brk = ((sym.get("property") or {}).get("detectedBreak") or {}).get("type")
                if brk in ("SPACE", "SURE_SPACE"):
                    out += " "
                elif brk in ("EOL_SURE_SPACE", "LINE_BREAK"):
                    out += "\n"
        if not out.endswith("\n"):
            out += "\n"
    return out, heights


def regions(ann: dict) -> list[dict]:
    """Groups of text that sit together on the envelope (a return label, the addressee), top to bottom,
    each with its text and the median height of its letters."""
    blocks = []
    for page in ann.get("pages", []):
        for b in page.get("blocks", []):
            text, heights = _block_text(b)
            if text.strip():
                x0, y0, x1, y1 = _box(b)
                blocks.append({"text": text, "heights": heights, "box": [x0, y0, x1, y1]})
    blocks.sort(key=lambda b: b["box"][1])
    groups: list[dict] = []
    for b in blocks:
        h = sorted(b["heights"])[len(b["heights"]) // 2] if b["heights"] else 0
        for g in groups:
            gx0, gy0, gx1, gy1 = g["box"]
            x0, y0, x1, y1 = b["box"]
            near = y0 - gy1 < 1.6 * max(h, g["size"]) and x0 < gx1 and x1 > gx0
            similar = not g["size"] or not h or 0.5 < h / g["size"] < 2
            if near and similar:
                g["text"] += b["text"]
                g["heights"] += b["heights"]
                g["box"] = [min(gx0, x0), min(gy0, y0), max(gx1, x1), max(gy1, y1)]
                g["size"] = sorted(g["heights"])[len(g["heights"]) // 2]
                break
        else:
            groups.append({"text": b["text"], "heights": list(b["heights"]), "box": list(b["box"]), "size": h})
    return [{"text": g["text"].strip(), "size": g["size"], "box": g["box"]} for g in groups]


def read_address(data: bytes) -> dict:
    ann = vision_annotation(data)
    if ann is not None:
        text = (ann.get("text") or "").strip()
        found = []
        for reg in regions(ann):
            r = parse(reg["text"])
            if r["found"]:
                found.append(dict(r, text=reg["text"], size=reg["size"]))
        if not found:   # layout didn't separate them: read the whole text
            found = [dict(r, text=text, size=0) for r in parse_all(text)]
        result = dict(found[0])
        result["alternatives"] = found[1:]
        result["engine"] = "google"
        result["full_text"] = text
        return result
    result = _tesseract(data)
    result["engine"] = "tesseract"
    return result


def _tesseract(data: bytes) -> dict:
    img = _prepare(data)
    best = None
    # psm 6: one uniform block (a cropped label). psm 11: sparse text (label inside a bigger photo).
    # psm 3: automatic layout. Stop at the first pass that yields a complete address.
    for psm in (6, 11, 3):
        try:
            text = pytesseract.image_to_string(img, config=f"--psm {psm}", timeout=20)
        except RuntimeError:
            continue  # timed out
        except pytesseract.TesseractNotFoundError:
            raise OCRError("Text recognition isn't installed on the server.")
        result = parse(text)
        result["text"] = text.strip()
        if result["found"]:
            return result
        score = sum(bool(result[k]) for k in ("line1", "city", "state", "postal_code"))
        if best is None or score > best[0]:
            best = (score, result)
    return best[1] if best else {"found": False, "text": ""}
