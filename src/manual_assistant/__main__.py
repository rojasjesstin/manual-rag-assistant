"""Starts the app, or adds a login."""
import argparse
import getpass
import secrets
import shutil
from pathlib import Path

import uvicorn

from .users import Users
from .web import create_app

ROOT = Path(__file__).parent.parent.parent
DATA = ROOT / "data"


def make_demo() -> None:
    """Copies the made-up companies into data/ and gives each one a login with a random password."""
    from chromadb import PersistentClient
    from chromadb.config import Settings

    from .library import Library
    from .models import from_environment

    library = Library(DATA / "companies", PersistentClient(str(DATA / "index"), Settings(anonymized_telemetry=False)), from_environment())
    users, logins = Users(DATA / "users.json"), []
    for source, name in (("juniper-flat", "dana"), ("copper-fern", "lee")):
        for manual in sorted((ROOT / "demo" / "companies" / source / "manuals").glob("*.pdf")):
            library.add(source, manual.stem, manual.read_bytes())
        for sheet in ("prices.csv", "jobs.csv"):
            shutil.copy(ROOT / "demo" / "companies" / source / sheet, DATA / "companies" / source / sheet)
        password = secrets.token_urlsafe(9)
        users.add(name, source, password)
        logins.append(f"{name}  {password}  ({source})")
    (DATA / "demo logins.txt").write_text("\n".join(logins) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(prog="manual-assistant", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="start the app")
    serve.add_argument("--demo", action="store_true", help="set up the made-up companies first, if data/ is empty")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    add = commands.add_parser("add-user", help="add a login")
    add.add_argument("name")
    add.add_argument("company")
    args = parser.parse_args()
    if args.command == "add-user":
        Users(DATA / "users.json").add(args.name, args.company, getpass.getpass("Password: "))
        return
    if args.demo and not (DATA / "users.json").exists():
        make_demo()
    if args.demo:
        print(f"Demo logins: {DATA / 'demo logins.txt'}")
    uvicorn.run(create_app(DATA), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
