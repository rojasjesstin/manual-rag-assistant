"""Stores each company's manuals and finds the pages that match a question."""
import hashlib
import io
import json
import math
import re
import time
from dataclasses import dataclass
from pathlib import Path

import chromadb
import numpy as np
from pypdf import PdfReader

MAX_PDF_PAGES = 400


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


def _hidden_text(page) -> str:
    """Text a person would not see: white, tiny, invisible, or outside the page."""
    state = {"white": False, "size": 12.0, "mode": 0}
    stack, found, waiting = [], [], [False]
    left, bottom, right, top = (float(edge) for edge in page.mediabox)

    def before(operator, operands, matrix, text_matrix):
        try:
            values = [float(value) for value in operands]
        except (TypeError, ValueError):
            values = []
        if operator == b"q":
            stack.append(dict(state))
        elif operator == b"Q" and stack:
            state.update(stack.pop())
        elif operator in (b"g", b"rg", b"sc", b"scn") and values:
            state["white"] = min(values) >= 0.9 if len(values) != 4 else sum(values) <= 0.1
        elif operator == b"k" and values:
            state["white"] = sum(values) <= 0.1
        elif operator == b"Tr" and values:
            state["mode"] = values[0]
        elif operator == b"Tf" and len(operands) == 2:
            state["size"] = float(operands[1])
        elif operator in (b"Tj", b"TJ", b"'", b'"'):
            a, b, c, d, e, f = (float(value) for value in matrix)
            x, y = float(text_matrix[4]), float(text_matrix[5])
            x, y = a * x + c * y + e, b * x + d * y + f
            size = state["size"] * math.hypot(float(text_matrix[2]), float(text_matrix[3])) * math.hypot(c, d)
            outside = not (left <= x <= right and bottom <= y <= top)
            if state["white"] or state["mode"] == 3 or size < 5 or outside:
                waiting[0] = True

    def after(text, *_):
        if waiting[0] and text.strip():
            found.append(text)
            waiting[0] = False

    page.extract_text(visitor_operand_before=before, visitor_text=after)
    return " ".join(" ".join(found).split())


def read_pdf(data: bytes) -> tuple[list[str], list[dict]]:
    """The text of each page, and anything the owner should look at before trusting this file."""
    try:
        reader = PdfReader(io.BytesIO(data))
        if len(reader.pages) > MAX_PDF_PAGES:
            raise BadFile(f"This PDF has more than {MAX_PDF_PAGES} pages. Split it first.")
        pages, warnings = [], []
        for number, page in enumerate(reader.pages, 1):
            text = " ".join((page.extract_text() or "").split())
            pages.append(text)
            if hidden := _hidden_text(page):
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
        ready, added = approved or not warnings, time.time()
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
