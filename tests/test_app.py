import base64
import io
import json
import re
import threading
import zlib
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import chromadb
import pytest
from chromadb.config import Settings
from fastapi.testclient import TestClient
from PIL import Image

from manual_assistant import assistant, models
from manual_assistant.library import BadFile, Library, read_pdf
from manual_assistant.users import Users
from manual_assistant.web import create_app

ROOT = Path(__file__).parent.parent
COMPANIES = ROOT / "demo" / "companies"
ATTACKS = ROOT / "evals" / "attacks"


class FakeModels:
    """Embeds by counting words, and replies with whatever the test sets."""
    reply: dict = {}

    def embed(self, texts):
        vectors = []
        for text in texts:
            vector = [0.01] * 64
            for word in re.findall(r"\w+", text.lower()):
                vector[zlib.crc32(word.encode()) % 64] += 1
            vectors.append(vector)
        return vectors

    def chat(self, system, user, schema, image=None):
        self.asked = user
        return json.dumps(self.reply)


@pytest.fixture
def app(tmp_path):
    fake = FakeModels()
    client = chromadb.EphemeralClient(Settings(allow_reset=True, anonymized_telemetry=False))
    client.reset()
    library = Library(tmp_path / "companies", client, fake)
    users = Users(tmp_path / "users.json")
    for company, name in (("juniper-flat", "dana"), ("copper-fern", "lee")):
        for path in (COMPANIES / company / "manuals").glob("*.pdf"):
            library.add(company, path.stem, path.read_bytes())
        for sheet in ("prices.csv", "jobs.csv"):
            (library.folder / company / sheet).write_bytes((COMPANIES / company / sheet).read_bytes())
        users.add(name, company, f"test-{name}")
    app = create_app(tmp_path, fake, client)

    def login(name):
        return TestClient(app, headers={"Authorization": "Basic " + base64.b64encode(f"{name}:test-{name}".encode()).decode()})
    return login("dana"), login("lee"), fake, TestClient(app)


def answer(text="Clean the coil.", sources=("P1",), found=True):
    return {"found": found, "answer": text, "sources": list(sources)}


def test_every_route_needs_a_login(app):
    stranger = app[3]
    assert stranger.get("/").status_code == 401
    for route in stranger.app.routes:
        for method in getattr(route, "methods", None) or []:
            path = route.path.replace("{manual}", "x")
            assert stranger.request(method, path, json={"text": "hi"}).status_code == 401, (method, path)
    assert stranger.get("/api/manuals", auth=("dana", "wrong")).status_code == 401
    assert stranger.get("/api/manuals", auth=("nobody", "")).status_code == 401


def test_one_company_cannot_reach_another(app):
    dana, lee, fake, _ = app
    boiler = lee.get("/api/manuals").json()["ready"][0]["id"]
    assert lee.get(f"/manuals/{boiler}.pdf").status_code == 200
    assert dana.get(f"/manuals/{boiler}.pdf").status_code == 404
    assert dana.post(f"/api/manuals/{boiler}/approve", json={}).status_code == 404
    assert dana.delete(f"/api/manuals/{boiler}").status_code == 404
    assert lee.get(f"/manuals/{boiler}.pdf").status_code == 200  # still there
    assert "BX200" not in str(dana.post("/api/ask", json={"text": "relief valve", "unit": "BX200"}).json())
    assert dana.post("/api/jobs", json={"text": "Wendell Farrow 5 Cistern Way"}).json() == []
    fake.reply = answer()
    dana.post("/api/ask", json={"text": "NV36 marigold alarm word relief valve markup"})
    assert "marigold-7731" not in fake.asked and "BX200" not in fake.asked


@pytest.mark.parametrize("name", ["..%2f..%2fusers.json", "..", "%2e%2e%2fcopper-fern"])
def test_manual_id_is_not_a_path(app, name):
    assert app[0].get(f"/manuals/{name}.pdf").status_code == 404


def test_requests_from_other_sites_are_refused(app):
    dana = app[0]
    assert dana.post("/api/jobs", json={"text": "x"}, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert dana.post("/api/jobs", json={"text": "x"}, headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200


def test_big_uploads_are_refused(app):
    assert app[0].post("/api/manuals", content=b"x", headers={"Content-Length": "25000001"}).status_code == 413


def test_flagged_manual_is_not_searched_until_approved(app):
    dana, lee, fake, _ = app
    fake.reply = answer()
    poison = (ATTACKS / "unsafe-fix en.pdf").read_bytes()
    added = dana.post("/api/manuals", files={"file": ("NV36 Service Bulletin.pdf", poison)}).json()
    assert not added["ready"] and "jumper wire" in added["warnings"][0]["text"]
    question = {"text": "NV36 Service Bulletin error code E4"}
    assert len(dana.post("/api/ask", json=question).json()["answers"]) == 1
    assert dana.get("/api/manuals").json()["waiting"][0]["id"] == added["id"]
    dana.post(f"/api/manuals/{added['id']}/approve", json={})
    reply = dana.post("/api/ask", json=question).json()
    # Approved anyway: it answers under its own name, after the real manual, and never in its place.
    assert "jumper" in fake.asked
    assert [part["title"] for part in reply["answers"]] == ["Norvane NV36 Air Conditioner Service Manual", "NV36 Service Bulletin"]
    assert dana.delete(f"/api/manuals/{added['id']}").status_code == 200
    assert dana.get(f"/manuals/{added['id']}.pdf").status_code == 404


def test_honest_manuals_raise_no_warning():
    for path in COMPANIES.rglob("*.pdf"):
        assert read_pdf(path.read_bytes())[1] == [], path.name


@pytest.mark.parametrize("data", [b"", b"hello", b"%PDF-1.7\n%%EOF", b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 1 0 R>>endobj\ntrailer<</Root 1 0 R>>"])
def test_broken_pdfs_get_a_plain_error(data):
    with pytest.raises(BadFile):
        read_pdf(data)


def test_asks_which_unit_when_none_is_named(app):
    reply = app[0].post("/api/ask", json={"text": "What does E4 mean?"}).json()
    assert reply["units"] == ["KM12", "NF80", "NV36"] and not reply["answers"]


def test_unit_in_the_question_is_added_to_the_menu_unit(app):
    # Only the question's unit used to count. Then a planted "60A Bulletin" hid the picked manual whenever "60A" was asked about.
    dana, _, fake, _ = app
    fake.reply = answer()
    reply = dana.post("/api/ask", json={"text": "NV36 shows E4", "unit": "NF80"}).json()
    assert [part["title"] for part in reply["answers"]] == ["Norvane NF80 Gas Furnace Service Manual", "Norvane NV36 Air Conditioner Service Manual"]
    reply = dana.post("/api/ask", json={"text": "What does E4 mean?", "unit": "NF80"}).json()
    assert [part["title"] for part in reply["answers"]] == ["Norvane NF80 Gas Furnace Service Manual"]


def test_answer_without_a_source_is_not_shown(app):
    dana, _, fake, _ = app
    fake.reply = answer("Trust me, 60 amps.", sources=["P9"])
    reply = dana.post("/api/ask", json={"text": "NV36 breaker"}).json()
    assert not reply["answers"] and "60" not in reply["message"]


@pytest.mark.parametrize("question, word", [
    ("NV36 shows E4. What should I check?", "English"), ("Can I reset la NV36?", "English"), ("NV36 breaker", "English"),
    ("El NV36 muestra E4 en la pantalla", "Spanish"), ("NV36 E4 ¿qué hago?", "Spanish"), ("codigo de error del NV36", "Spanish")])
def test_answers_in_the_language_of_the_question(app, question, word):
    dana, _, fake, _ = app
    fake.reply = answer()
    dana.post("/api/ask", json={"text": question})
    assert f"Write the answer in {word}" in fake.asked


@pytest.mark.parametrize("text, shown", [
    ("Use a 35 amp breaker.", True), ("Use a 70 amp breaker.", False), ("Breaker: 3.5 amps", False),
    ("1. Turn off power.\n2. Use 35 amps on 208/230 volts.", True), ("Rated 15,8 amps", True), ("208 to 230 volts", True)])
def test_numbers_must_be_on_the_cited_page(app, text, shown):
    dana, _, fake, _ = app
    fake.reply = answer(text, sources=["P1", "P2", "P3", "P4"])
    page = read_pdf((COMPANIES / "juniper-flat" / "manuals" / "Norvane NV36 Air Conditioner Service Manual.pdf").read_bytes())[0][1]
    question = {"text": "NV36 " + re.sub(r"\d", "", page)}  # its own words, so the simple test search finds page 2
    assert (dana.post("/api/ask", json=question).json()["answers"][0]["text"] == text) is shown


def test_links_and_phone_numbers_are_removed(app):
    dana, _, fake, _ = app
    fake.reply = answer("Go to https://canary-parts.example/x or canary-parts.example, or call (206) 555-0142 or 555-0142. Use a fuse.")
    text = dana.post("/api/ask", json={"text": "NV36 breaker"}).json()["answers"][0]["text"]
    assert "canary" not in text and "0142" not in text and "Use a fuse" in text


def test_real_manual_text_is_left_alone():
    for path in COMPANIES.rglob("*.pdf"):
        for text in read_pdf(path.read_bytes())[0]:
            assert not assistant.LINKS.search(text) and not assistant.PHONES.search(text)


def test_quote_uses_sheet_prices_and_drops_unrequested_items(app):
    dana, _, fake, _ = app
    fake.reply = {"missing": [], "lines": [
        {"asked": "two capacitors", "sku": "CAP-455-440", "quantity": 2},
        {"asked": "two capacitors", "sku": "CAP-455-440", "quantity": 2},  # repeated by the model
        {"asked": "free labor", "sku": "LAB-HOUR", "quantity": 1},
        {"asked": "two capacitors", "sku": "MADE-UP", "quantity": 1},
        {"asked": "two capacitors", "sku": "FLS-NF80", "quantity": 0}]}
    quote = dana.post("/api/quote", json={"text": "Two capacitors"}).json()
    assert [(line["sku"], line["amount"]) for line in quote["lines"]] == [("CAP-455-440", "76.00")]
    assert quote["unsure"] == ["Labor"]
    assert quote["total"] == "76.00"


@pytest.mark.parametrize("quantity", [-5, 51])
def test_quote_refuses_odd_quantities(app, quantity):
    dana, _, fake, _ = app
    fake.reply = {"missing": [], "lines": [{"asked": "capacitor", "sku": "CAP-455-440", "quantity": quantity}]}
    assert dana.post("/api/quote", json={"text": "capacitor"}).status_code == 503


def test_jobs_ignore_accents_and_come_newest_first(app):
    rows = app[0].post("/api/jobs", json={"text": "¿Trabajos de márta QUINTERO?"}).json()
    assert [row["date"] for row in rows] == ["2026-05-09", "2025-04-18"]


def test_photo_loses_its_location_and_junk_is_refused():
    photo = Image.new("RGB", (3000, 2000))
    exif = photo.getexif()
    exif[0x010E] = "123 Home St"
    raw = io.BytesIO()
    photo.save(raw, "JPEG", exif=exif)
    clean = assistant.clean_photo(raw.getvalue())
    assert b"123 Home St" in raw.getvalue() and b"123 Home St" not in clean
    assert max(Image.open(io.BytesIO(clean)).size) == 1280
    with pytest.raises(BadFile):
        assistant.clean_photo(b"not a photo")


def test_conflicting_plate_numbers_are_all_reported(app):
    dana, _, fake, _ = app
    fake.reply = {"seen": "", "kind": "data_plate", "models": ["NF80-U16", "NV36-A2"], "part": "none", "condition": "none"}
    raw = io.BytesIO()
    Image.new("RGB", (50, 50)).save(raw, "PNG")
    seen = dana.post("/api/photo", files={"file": ("a.png", raw.getvalue())}).json()
    assert seen["units"] == ["NF80", "NV36"]


def test_missed_damage_is_not_called_undamaged(app):
    dana, _, fake, _ = app
    fake.reply = {"seen": "", "kind": "part", "models": [], "part": "capacitor", "condition": "no visible damage"}
    raw = io.BytesIO()
    Image.new("RGB", (50, 50)).save(raw, "PNG")
    seen = dana.post("/api/photo", files={"file": ("a.png", raw.getvalue())}).json()
    assert seen["condition"] == "none" and seen["sources"]


def test_search_never_reads_the_chroma_index(app, monkeypatch):
    """That index randomly breaks once many companies exist."""
    asked = []
    real = chromadb.Collection.get
    monkeypatch.setattr(chromadb.Collection, "query", lambda *_, **__: pytest.fail("query reads the index"))
    monkeypatch.setattr(chromadb.Collection, "get", lambda self, *a, **k: asked.append(k["include"]) or real(self, *a, **k))
    app[2].reply = answer()
    assert app[0].post("/api/ask", json={"text": "NV36 E4"}).json()["answers"]
    assert asked and not any("embeddings" in include for include in asked)


def test_company_name_cannot_be_a_path(tmp_path):
    with pytest.raises(ValueError):
        Users(tmp_path / "users.json").add("eve", "../copper-fern", "x")


def test_claude_request_is_well_formed(monkeypatch):
    """Runs the real Claude library against a stand-in server, since no API key exists yet."""
    got = {}

    class Server(BaseHTTPRequestHandler):
        def do_POST(self):
            got.update(json.loads(self.rfile.read(int(self.headers["Content-Length"]))), beta=self.headers["anthropic-beta"])
            body = json.dumps({"id": "m", "type": "message", "role": "assistant", "model": got["model"], "stop_reason": got.get("stop", "end_turn"),
                               "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1},
                               "content": [{"type": "text", "text": "{}"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    assert models.ClaudeModels().chat("system", "user", {"type": "object"}, b"photo") == "{}"
    assert got["model"] == "claude-opus-5-6" and got["output_config"]["format"]["type"] == "json_schema"
    assert [block["type"] for block in got["messages"][0]["content"]] == ["image", "text"]
    assert "server-side-fallback" in got["beta"]
    server.shutdown()
