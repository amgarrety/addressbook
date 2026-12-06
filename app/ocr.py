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
    """The photo's text from Google, or None when Google isn't available (no key, cap reached, an error)."""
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
    return ((res["responses"][0].get("fullTextAnnotation") or {}).get("text") or "").strip()


def read_address(data: bytes) -> dict:
    text = vision_text(data)
    if text is not None:
        found = parse_all(text)
        result = dict(found[0])
        result["alternatives"] = found[1:]
        result["text"] = text
        result["engine"] = "google"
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
