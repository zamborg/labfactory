import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException


MODULE_COOKIE = "lf_module"


@dataclass(frozen=True)
class Scope:
    kind: str
    lab_id: str | None = None
    agent_id: str | None = None

    def require_factory(self):
        if self.kind != "factory":
            raise HTTPException(403, "Factory scope required")

    def require_lab(self, lab_id):
        if self.kind != "factory" and self.lab_id != lab_id:
            raise HTTPException(403, "This token cannot access that Lab")


class Tokens:
    def __init__(self, data_dir: Path):
        path = data_dir / "factory.token"
        try:
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
                stream.write(Fernet.generate_key() + b"\n")
        except FileExistsError:
            pass
        path.chmod(0o600)
        self.factory_token = path.read_text(encoding="ascii").strip()
        self.cipher = Fernet(self.factory_token.encode("ascii"))

    def issue_agent(self, lab_id, agent_id):
        return self._issue("lab", lab_id, agent_id)

    def issue_module(self, lab_id):
        return self._issue("module", lab_id, None)

    def _issue(self, kind, lab_id, agent_id):
        return self.cipher.encrypt(json.dumps([kind, lab_id, agent_id]).encode()).decode("ascii")

    def preview_key(self, lab_id, name):
        """A stable capability for one preview, carried in its URL path.

        Preview pages run in an opaque origin, where the browser sends no cookies.
        """
        message = f"preview:{lab_id}:{name}".encode()
        return hmac.new(self.factory_token.encode("ascii"), message, hashlib.sha256).hexdigest()[:32]

    def read(self, token):
        try:
            key = token.encode("ascii")
            if hmac.compare_digest(key, self.factory_token.encode("ascii")):
                return Scope("factory")
            payload = self.cipher.decrypt(key)
            kind, lab_id, agent_id = json.loads(payload)
            if kind == "module":
                self.cipher.decrypt(key, ttl=3600)
            return Scope(kind, lab_id, agent_id)
        except (InvalidToken, ValueError):
            raise HTTPException(401, "Invalid or missing bearer token", headers={"WWW-Authenticate": "Bearer"}) from None
