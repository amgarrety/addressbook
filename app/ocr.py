"""Read an address from a photo with Tesseract, on this server. Photos are processed in memory and never saved."""
import io

import pytesseract
from PIL import Image, ImageFilter, ImageOps, UnidentifiedImageError

from .addrparse import parse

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


def read_address(data: bytes) -> dict:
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
