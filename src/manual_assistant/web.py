"""The web app. Every route gets the company from the login, never from the request."""
from functools import lru_cache
from pathlib import Path
from typing import Annotated

import chromadb
from chromadb.config import Settings
from fastapi import Depends, FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

from . import assistant
from .library import BadFile, Library, read_pdf
from .models import ModelError, from_environment
from .users import Users

MAX_UPLOAD = 25_000_000
PAGE = Path(__file__).parent / "static" / "index.html"


class Text(BaseModel):
    text: str = Field(min_length=1, max_length=1000)
    unit: str = Field("", max_length=200)


def create_app(data: Path, models=None, client=None) -> FastAPI:
    client = client or chromadb.PersistentClient(str(data / "index"), Settings(anonymized_telemetry=False))
    library = Library(data / "companies", client, models or from_environment())
    users = Users(data / "users.json")
    app = FastAPI(title="Manual assistant", docs_url=None, redoc_url=None, openapi_url=None)

    # shortcut: no lockout after wrong passwords and no HTTPS. Put it behind a VPN or an HTTPS proxy before it leaves this computer.
    def company(login: Annotated[HTTPBasicCredentials, Depends(HTTPBasic())]) -> str:
        found = users.company(login.username, login.password)
        if not found:
            raise HTTPException(401, "Wrong name or password.", {"WWW-Authenticate": "Basic"})
        return found

    Company = Annotated[str, Depends(company)]

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.method not in ("GET", "HEAD"):
            # The browser resends the login by itself, so refuse requests started by another website.
            if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
                return JSONResponse({"detail": "Request came from another site."}, 403)
            length = request.headers.get("content-length", "0" if request.method == "DELETE" else "")
            if not length.isdigit():
                return JSONResponse({"detail": "Missing length."}, 411)
            if int(length) > MAX_UPLOAD:
                return JSONResponse({"detail": "This file is over 25 MB."}, 413)
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(ModelError)
    async def model_failed(_, error):
        return JSONResponse({"detail": str(error)}, 503)

    @app.exception_handler(BadFile)
    async def bad_file(_, error):
        return JSONResponse({"detail": str(error)}, 400)

    def owned(company: str, manual: str) -> str:
        """Only ids in this company's own index are accepted, so an id never becomes a path to someone else's file."""
        if manual not in library.manuals(company) and manual not in library.manuals(company, ready=False):
            raise HTTPException(404, "No such manual.")
        return manual

    @app.get("/")
    def page(company: Company):
        return FileResponse(PAGE)

    @app.post("/api/ask")
    def ask(company: Company, body: Text):
        return assistant.answer(library, company, body.text, body.unit)

    @app.post("/api/photo")
    def photo(company: Company, file: UploadFile):
        return assistant.read_photo(library, company, assistant.clean_photo(file.file.read()))

    @app.post("/api/quote")
    def quote(company: Company, body: Text):
        return assistant.draft_quote(library, company, body.text)

    @app.post("/api/jobs")
    def jobs(company: Company, body: Text):
        return assistant.find_jobs(library, company, body.text)

    @lru_cache(maxsize=64)  # a manual's id is a hash of the file, so the answer never changes
    def warnings(company: str, manual: str) -> list[dict]:
        return read_pdf(library.path(company, manual).read_bytes())[1]

    @app.get("/api/manuals")
    def manuals(company: Company):
        waiting = [{"id": manual, "title": title, "warnings": warnings(company, manual)}
                   for manual, title in library.manuals(company, ready=False).items()]
        return {"ready": [{"id": manual, "title": title} for manual, title in library.manuals(company).items()],
                "waiting": waiting}

    @app.post("/api/manuals")
    def upload(company: Company, file: UploadFile):
        title = " ".join(Path(file.filename or "").stem.split())[:120] or "Untitled manual"
        return library.add(company, title, file.file.read())

    @app.post("/api/manuals/{manual}/approve")
    def approve(company: Company, manual: str):
        library.approve(company, owned(company, manual))
        return {"ready": True}

    @app.delete("/api/manuals/{manual}")
    def remove(company: Company, manual: str):
        library.remove(company, owned(company, manual))
        return {"removed": True}

    @app.get("/manuals/{manual}.pdf")
    def pdf(company: Company, manual: str):
        return FileResponse(library.path(company, owned(company, manual)), media_type="application/pdf")

    return app
