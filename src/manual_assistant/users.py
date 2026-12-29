"""Logins. Each one belongs to exactly one company."""
import hashlib
import hmac
import json
import re
import secrets
from pathlib import Path


def _hash(password: str, salt: str) -> str:
    return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex()


class Users:
    def __init__(self, path: Path):
        self.path = path
        self.saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def add(self, name: str, company: str, password: str) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,38}[a-z0-9]", company):  # it becomes a folder name
            raise ValueError("company must be 3 to 40 lowercase letters, digits or dashes")
        salt = secrets.token_hex(16)
        self.saved[name] = {"company": company, "salt": salt, "hash": _hash(password, salt)}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.saved, indent=1), encoding="utf-8")

    def company(self, name: str, password: str) -> str | None:
        # An unknown name does the same work, so response time does not reveal which names exist.
        user = self.saved.get(name, {"company": None, "salt": "00" * 16, "hash": ""})
        matches = hmac.compare_digest(_hash(password, user["salt"]), user["hash"])
        return user["company"] if matches else None
