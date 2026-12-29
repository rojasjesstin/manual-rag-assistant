"""Stores each company's manuals and finds the pages that match a question."""
import hashlib
import io
import re
from dataclasses import dataclass
from pathlib import Path

import chromadb
from pypdf import PdfReader
from pypdf.errors import PyPdfError

MAX_PDF_PAGES = 400


class BadFile(ValueError):
    """The upload cannot be used. The message is safe to show to the user."""


@dataclass(frozen=True)
class Page:
    manual: str  # id of the manual
    title: str
    number: int
    text: str


def read_pdf(data: bytes) -> list[str]:
    try:
        reader = PdfReader(io.BytesIO(data))
        if len(reader.pages) > MAX_PDF_PAGES:
            raise BadFile(f"This PDF has more than {MAX_PDF_PAGES} pages. Split it first.")
        pages = [" ".join((page.extract_text() or "").split()) for page in reader.pages]
    except (PyPdfError, ValueError, KeyError, TypeError, RecursionError) as error:
        if isinstance(error, BadFile):
            raise
        raise BadFile("This file is not a PDF I can read.") from error
    if not any(pages):
        raise BadFile("This PDF has no text, so it is probably a scan. Scans are not supported yet.")
    return pages


class Library:
    def __init__(self, folder: Path, client: chromadb.ClientAPI, models):
        self.folder, self.client, self.models = folder, client, models

    def _index(self, company: str):
        # One collection per company. A shared one would depend on nobody ever forgetting a filter.
        return self.client.get_or_create_collection(
            f"company-{company}", embedding_function=None, configuration={"hnsw": {"space": "cosine"}})

    def add(self, company: str, title: str, data: bytes) -> str:
        pages = read_pdf(data)
        manual = hashlib.sha256(data).hexdigest()[:16]
        # shortcut: one page is one search unit, so a page over about 1,500 words is cut. Split pages if manuals get dense.
        found = [(number, text) for number, text in enumerate(pages, 1) if text]
        vectors = self.models.embed([f"title: {title} | text: {text}" for _, text in found])
        path = self.path(company, manual)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        self._index(company).upsert(
            ids=[f"{manual}-{number}" for number, _ in found], embeddings=vectors, documents=[text for _, text in found],
            metadatas=[{"manual": manual, "title": title, "number": number} for number, _ in found])
        return manual

    def path(self, company: str, manual: str) -> Path:
        return self.folder / company / "manuals" / f"{manual}.pdf"

    def manuals(self, company: str) -> dict[str, str]:
        rows = self._index(company).get(include=["metadatas"])["metadatas"]
        return dict(sorted({row["manual"]: row["title"] for row in rows}.items(), key=lambda item: item[1]))

    def search(self, company: str, question: str, manual: str = "", limit: int = 4) -> list[Page]:
        index = self._index(company)
        if not index.count():
            return []
        (vector,) = self.models.embed([f"task: search result | query: {question}"])
        found = index.query(query_embeddings=[vector], n_results=limit, include=["documents", "metadatas"],
                            where={"manual": manual} if manual else None)
        return [Page(row["manual"], row["title"], row["number"], text)
                for row, text in zip(found["metadatas"][0], found["documents"][0])]


def model_code(title: str) -> str:
    """The unit a manual covers: 'Norvane NV36 Service Manual' -> 'NV36'."""
    match = re.search(r"\b(?=\w*\d)(?=\w*[A-Z])[A-Z0-9]{3,}\b", title)
    return match.group() if match else ""
