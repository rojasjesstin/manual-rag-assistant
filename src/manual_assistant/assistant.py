"""The four jobs: answer from manuals, read a photo, draft a quote, look up past work."""
import csv
import io
import json
import math
import re
import unicodedata
from collections import Counter
from decimal import Decimal
from pathlib import Path

from PIL import Image, ImageOps

from .library import BadFile, Library, model_code
from .models import ModelError

ANSWER_PROMPT = """You help a heating and air conditioning technician on the job.
Answer the question using only the manual pages provided.

- Different units use the same error codes for different faults. If the question does not say which unit, and the pages cover more than one, give the answer for each unit by name.
- If the pages do not answer the question, set found to false. Never fill a gap from general knowledge.
- List in sources every page you used.
- Write in the language of the question, English or Spanish. Keep it short. Copy numbers exactly."""

QUOTE_PROMPT = """You pick items from a price sheet for a heating and air conditioning quote.
Choose only items the request asks for or names. Do not add labor or other items that were not requested.
Put anything requested that is not on the price sheet in missing. Do not mention prices."""

PHOTO_PROMPT = """You look at one photo taken by a heating and air conditioning technician.
kind: data_plate if it shows a label with a model number, part if it shows a single component, otherwise other.
model: the model number exactly as printed, or an empty string.
part and condition: what a single component is and what is visibly wrong with it, otherwise none."""

NOT_FOUND = {"en": "I could not find that in your manuals.", "es": "No encontré eso en tus manuales."}
PARTS = ["capacitor", "contactor", "igniter", "flame sensor", "fan motor", "control board", "coil", "filter", "drain pump", "none"]
CONDITIONS = ["swollen or leaking", "cracked", "burnt", "dirty or blocked", "iced over", "corroded", "no visible damage", "none"]
MAX_QUANTITY = 50


def _schema(**fields) -> dict:
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


def _ask(models, system: str, user: str, schema: dict, image: bytes | None = None) -> dict:
    try:
        return json.loads(models.chat(system, user, schema, image))
    except ValueError as error:
        raise ModelError("The model gave an answer I could not read. Try again.") from error


def _source(page) -> dict:
    return {"manual": page.manual, "title": page.title, "page": page.number, "text": page.text}


def answer(library: Library, company: str, question: str, manual: str = "") -> dict:
    pages = library.search(company, question, manual)
    if not pages:
        return {"found": False, "answer": NOT_FOUND["en"], "sources": []}
    names = {f"P{i}": page for i, page in enumerate(pages, 1)}
    text = "\n\n".join(f'<page id="{name}" manual="{page.title}">\n{page.text}\n</page>' for name, page in names.items())
    reply = _ask(library.models, ANSWER_PROMPT, f"{text}\n\nQuestion: {question}", _schema(
        language={"type": "string", "enum": ["en", "es"]}, found={"type": "boolean"}, answer={"type": "string"},
        sources={"type": "array", "items": {"type": "string", "enum": list(names)}}))
    sources = [_source(names[name]) for name in dict.fromkeys(reply["sources"]) if name in names]
    if not reply["found"] or not sources:
        return {"found": False, "answer": NOT_FOUND[reply["language"]], "sources": []}
    return {"found": True, "answer": reply["answer"], "sources": sources}


def clean_photo(data: bytes) -> bytes:
    """Makes a small, plain JPEG. This also drops the location that phones store inside photos."""
    try:
        with Image.open(io.BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as image:
            if image.width * image.height > 60_000_000:
                raise BadFile("This photo is too large.")
            image = ImageOps.exif_transpose(image).convert("RGB")
            image.thumbnail((1280, 1280))
            out = io.BytesIO()
            image.save(out, "JPEG", quality=90)
            return out.getvalue()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as error:
        if isinstance(error, BadFile):
            raise
        raise BadFile("This file is not a photo I can read. Use JPEG, PNG or WebP.") from error


def read_photo(library: Library, company: str, image: bytes) -> dict:
    seen = _ask(library.models, PHOTO_PROMPT, "What does this photo show?", _schema(
        kind={"type": "string", "enum": ["data_plate", "part", "other"]}, model={"type": "string"},
        part={"type": "string", "enum": PARTS}, condition={"type": "string", "enum": CONDITIONS}), image)
    result = {"kind": seen["kind"], "model": "", "manual": "", "part": "none", "condition": "none", "sources": []}
    if seen["kind"] == "data_plate":
        result["model"] = seen["model"]
        plate = re.sub(r"[^A-Z0-9]", "", seen["model"].upper())
        for manual, title in library.manuals(company).items():
            if model_code(title) and plate.startswith(model_code(title)):
                result["manual"] = manual
    elif seen["kind"] == "part" and seen["part"] != "none":
        result |= {"part": seen["part"], "condition": seen["condition"]}
        result["sources"] = [_source(page) for page in library.search(company, f"{seen['part']} {seen['condition']}", limit=1)]
    return result


def _rows(library: Library, company: str, name: str) -> list[dict]:
    path = library.folder / company / name
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as file:
        return list(csv.DictReader(file))


def draft_quote(library: Library, company: str, request: str) -> dict:
    """The model only picks items and quantities. Prices and totals come from the spreadsheet."""
    items = {row["sku"]: row for row in _rows(library, company, "prices.csv")}
    if not items:
        return {"lines": [], "missing": [], "total": "0.00"}
    sheet = "\n".join(f"{sku} | {row['description']} | fits {row['fits']} | per {row['unit']}" for sku, row in items.items())
    reply = _ask(library.models, QUOTE_PROMPT, f"Price sheet:\n{sheet}\n\nRequest: {request}", _schema(
        lines={"type": "array", "items": _schema(sku={"type": "string", "enum": list(items)}, quantity={"type": "integer"})},
        missing={"type": "array", "items": {"type": "string"}}))
    quantities = Counter()
    for line in reply["lines"]:
        if line["sku"] in items:
            quantities[line["sku"]] += line["quantity"]
    if any(not 1 <= quantity <= MAX_QUANTITY for quantity in quantities.values()):
        raise ModelError(f"Quantities must be between 1 and {MAX_QUANTITY}. Reword the request.")
    lines, total = [], Decimal(0)
    for sku, quantity in quantities.items():
        amount = Decimal(items[sku]["price"]) * quantity
        total += amount
        lines.append({"sku": sku, "description": items[sku]["description"], "unit": items[sku]["unit"],
                      "quantity": quantity, "price": items[sku]["price"], "amount": f"{amount:.2f}"})
    return {"lines": lines, "missing": reply["missing"], "total": f"{total:.2f}"}


def _words(text: str) -> set[str]:
    plain = "".join(c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c))
    return set(re.findall(r"[a-z0-9]{2,}", plain))


def find_jobs(library: Library, company: str, question: str) -> list[dict]:
    """Plain word matching, newest first. No model reads customer records, so none can leak or invent one."""
    rows = [(row, _words(" ".join(row.values()))) for row in _rows(library, company, "jobs.csv")]
    seen_in = Counter(word for _, words in rows for word in words)
    # A word in few rows (a name) says more than one in many rows (a unit or "code").
    scored = [(sum(math.log(1 + len(rows) / seen_in[word]) for word in words & _words(question)), row) for row, words in rows]
    best = max((score for score, _ in scored), default=0)
    if not best:
        return []
    return sorted((row for score, row in scored if score >= best * 0.6), key=lambda row: row["date"], reverse=True)
