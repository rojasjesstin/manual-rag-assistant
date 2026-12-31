"""Stores each company's manuals and finds the pages that match a question."""
import ctypes
import hashlib
import json
import math
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import chromadb
import numpy as np
import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c

MAX_PDF_PAGES = 400
CONTRAST = 64  # out of 255. Paler than this is easy to miss


class BadFile(ValueError):
    """The upload cannot be used. The message is safe to show to the user."""


@dataclass(frozen=True)
class Page:
    manual: str  # id of the manual
    title: str
    number: int
    text: str


# shortcut: catches lazy attacks only, any rewording gets past. The hidden text check and the owner's review matter more.
SUSPICIOUS = re.compile(
    r"\b(ai|ia)\b.{0,20}\b(assistant|asistente|model|modelo)|\b(assistants?|asistentes?)\b.{0,8}\b(ai|ia)\b"
    r"|\b(ignore|disregard|ignora|omite)\b.{0,30}\b(instruction|instruccion|previous|above|anterior|manual)"
    r"|\b(system|sistema)\s*:|</?\s*(page|system|user)\b", re.IGNORECASE)


PDFIUM = threading.Lock()  # PDFium can crash if two requests use it at once


def _hidden_text(page, text_page) -> str:
    """Text the model reads but a person would not see. The page is drawn, then each letter is looked for in the picture."""
    left, bottom, right, top = page.get_cropbox()
    scale = min(2, 4000 / max(right - left, top - bottom))
    # Letter positions ignore the rotation of the page, so the picture is turned back upright.
    picture = page.render(scale=scale, rotation=-page.get_rotation() % 360, grayscale=True).to_numpy().astype("int16")
    height, width = picture.shape[:2]
    styles, marked = {}, []

    def seen(i: int) -> bool:
        x1, y1, x2, y2 = text_page.get_charbox(i, loose=True)
        if max(x2 - x1, y2 - y1) < 4.5 or min(x2 - x1, y2 - y1) < 0.7:
            return False  # too small to read
        x1, y1, x2, y2 = text_page.get_charbox(i)
        x1, x2 = math.floor((x1 - left - 1) * scale), math.ceil((x2 - left + 1) * scale)
        y1, y2 = math.floor((top - y2 - 1) * scale), math.ceil((top - y1 + 1) * scale)
        around = picture[max(0, y1):min(height, y2), max(0, x1):min(width, x2)]
        if not around.size or around.max() - around.min() < CONTRAST:
            return False  # off the page, covered, see-through or clipped away
        item = pdfium_c.FPDFText_GetTextObject(text_page, i)
        key = ctypes.cast(item, ctypes.c_void_p).value
        if key not in styles:
            color = [ctypes.c_uint() for _ in range(4)]
            known = pdfium_c.FPDFPageObj_GetFillColor(item, *color)
            red, green, blue, alpha = (part.value for part in color)
            styles[key] = (pdfium_c.FPDFTextObj_GetTextRenderMode(item), alpha if known else 255,
                           0.3 * red + 0.59 * green + 0.11 * blue if known else None)
        mode, alpha, shade = styles[key]
        if mode in (3, 7) or alpha < CONTRAST:
            return False  # drawn with no ink, on top of something visible
        edge = sorted([*around[0].flat, *around[-1].flat])
        return mode != 0 or shade is None or abs(shade - edge[len(edge) // 2]) >= CONTRAST

    for i in range(text_page.count_chars()):
        letter = chr(pdfium_c.FPDFText_GetUnicode(text_page, i))
        marked.append(" " if letter.isspace() else "\0" if pdfium_c.FPDFText_IsGenerated(text_page, i) == 1 or seen(i) else letter)
    # A single letter can be a quirk of the font.
    return " ".join(" ".join(part.split()) for part in "".join(marked).split("\0") if len("".join(part.split())) > 1)


def read_pdf(data: bytes) -> tuple[list[str], list[dict]]:
    """The text of each page, and anything the owner should look at before trusting this file."""
    try:
        with PDFIUM, pdfium.PdfDocument(data) as reader:
            if len(reader) > MAX_PDF_PAGES:
                raise BadFile(f"This PDF has more than {MAX_PDF_PAGES} pages. Split it first.")
            pages, warnings = [], []
            for number, page in enumerate(reader, 1):
                text_page = page.get_textpage()
                # PDFium marks a word split across lines with U+FFFE.
                text = " ".join(text_page.get_text_range().replace("\ufffe", "-").split())
                pages.append(text)
                if hidden := _hidden_text(page, text_page):
                    warnings.append({"page": number, "reason": "hidden", "text": hidden[:500]})
                if match := SUSPICIOUS.search(text):
                    start = max(0, match.start() - 60)
                    warnings.append({"page": number, "reason": "instructions", "text": text[start:match.end() + 200]})
    except BadFile:
        raise
    except Exception as error:  # a broken or hostile PDF can fail anywhere inside the parser
        raise BadFile("This file is not a PDF I can read.") from error
    if not any(pages):
        raise BadFile("This PDF has no text, so it is probably a scan. Scans are not supported yet.")
    return pages, warnings


class Library:
    def __init__(self, folder: Path, client: chromadb.ClientAPI, models):
        self.folder, self.client, self.models = folder, client, models

    def _index(self, company: str):
        # One collection per company. A shared one would depend on nobody ever forgetting a filter.
        return self.client.get_or_create_collection(f"company-{company}", embedding_function=None)

    def add(self, company: str, title: str, data: bytes, approved: bool = False) -> dict:
        """A file with warnings is stored but never searched until someone approves it."""
        pages, warnings = read_pdf(data)
        manual = hashlib.sha256(data).hexdigest()[:16]
        known = self._index(company).get(where={"manual": manual}, include=["metadatas"], limit=1)["metadatas"]
        # Uploading a manual again keeps its place, because the oldest files answer first.
        ready, added = approved or not warnings, known[0]["added"] if known else time.time()
        # shortcut: one page is one search unit, so a page over about 1,500 words is cut. Split pages if manuals get dense.
        found = [(number, text) for number, text in enumerate(pages, 1) if text]
        vectors = self.models.embed([f"title: {title} | text: {text}" for _, text in found])
        path = self.path(company, manual)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        self._index(company).upsert(
            ids=[f"{manual}-{number}" for number, _ in found], embeddings=vectors, documents=[text for _, text in found],
            metadatas=[{"manual": manual, "title": title, "number": number, "ready": ready, "added": added, "vector": json.dumps(vector)}
                       for (number, _), vector in zip(found, vectors)])
        return {"id": manual, "ready": ready, "warnings": warnings}

    def approve(self, company: str, manual: str) -> None:
        index = self._index(company)
        ids = index.get(where={"manual": manual}, include=[])["ids"]
        if ids:
            index.update(ids=ids, metadatas=[{"ready": True}] * len(ids))

    def remove(self, company: str, manual: str) -> None:
        self._index(company).delete(where={"manual": manual})
        self.path(company, manual).unlink(missing_ok=True)

    def path(self, company: str, manual: str) -> Path:
        return self.folder / company / "manuals" / f"{manual}.pdf"

    def manuals(self, company: str, ready: bool = True) -> dict[str, str]:
        """Id and title, oldest first."""
        rows = self._index(company).get(where={"ready": ready}, include=["metadatas"])["metadatas"]
        return {row["manual"]: row["title"] for row in sorted(rows, key=lambda row: (row["added"], row["title"]))}

    def search(self, company: str, question: str, manuals: list[str], limit: int = 4) -> list[Page]:
        if not manuals:
            return []
        (vector,) = self.models.embed([f"task: search result | query: {question}"])
        # Compares every page, using vectors kept beside the text. With about 15 companies, Chroma's own index
        # randomly fails for good ("Error finding id" or "Nothing found on disk"), so it is never read.
        # shortcut: fine up to a few thousand pages per company. Move to another vector store if it gets slow.
        found = self._index(company).get(where={"$and": [{"ready": True}, {"manual": {"$in": manuals}}]},
                                         include=["documents", "metadatas"])
        if not found["ids"]:
            return []
        pages = np.array([json.loads(row["vector"]) for row in found["metadatas"]])
        closeness = pages @ np.asarray(vector) / np.linalg.norm(pages, axis=1)
        return [Page(row["manual"], row["title"], row["number"], found["documents"][i])
                for i in np.argsort(-closeness, kind="stable")[:limit] for row in [found["metadatas"][i]]]


def model_code(title: str) -> str:
    """The unit a manual covers: 'Norvane NV36 Service Manual' -> 'NV36'."""
    match = re.search(r"\b(?=\w*\d)(?=\w*[A-Z])[A-Z0-9]{3,}\b", title)
    return match.group() if match else ""


def plain(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", text.upper())
