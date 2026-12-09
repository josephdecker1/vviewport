"""Persistent device state: identity, adoption, credentials, controller pin, last live view."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import uuid
from pathlib import Path
from typing import Any, Optional

DEFAULT_CREDENTIALS = (("ubnt", "ubnt"), ("ui", "ui"))


def _hash(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1).hex()


class State:
    """JSON file with atomic writes. Holds secrets, so it is mode 0600."""

    def __init__(self, state_dir: Path) -> None:
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "state.json"
        self.data: dict[str, Any] = {}
        if self.path.is_file():
            self.data = json.loads(self.path.read_text())
        if not self.data.get("anonymousId"):
            self.data["anonymousId"] = str(uuid.uuid4())
            self.save()

    # ------------------------------------------------------------------ basics
    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(self.data, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, **kw: Any) -> None:
        self.data.update(kw)
        self.save()

    @property
    def adopted(self) -> bool:
        return bool(self.data.get("adopted"))

    @property
    def anonymous_id(self) -> str:
        return str(self.data["anonymousId"])

    @property
    def hosts(self) -> list[str]:
        return list(self.data.get("hosts") or [])

    @property
    def token(self) -> Optional[str]:
        return self.data.get("token")

    @property
    def controller_id_hex(self) -> Optional[str]:
        """consoleId as 32 hex chars, for discovery TLV 0x26."""
        cid = self.data.get("consoleId")
        if not cid:
            return None
        try:
            return uuid.UUID(str(cid)).hex
        except ValueError:
            return None

    # ------------------------------------------------------------- credentials
    def check_password(self, username: Any, password: Any) -> bool:
        if not isinstance(username, str) or not isinstance(password, str):
            return False
        cred = self.data.get("credential")
        if not cred:
            # Factory state: ubnt/ubnt and ui/ui (spec/viewport-management.md).
            return any(
                hmac.compare_digest(username, u) and hmac.compare_digest(password, p)
                for u, p in DEFAULT_CREDENTIALS
            )
        # After a password change: (stored user, ui, ubnt) with the stored password.
        if username not in (cred.get("username"), "ui", "ubnt"):
            return False
        salt = bytes.fromhex(cred["salt"])
        return hmac.compare_digest(_hash(password, salt), cred["hash"])

    def set_password(self, username: str, password: str) -> None:
        salt = secrets.token_bytes(16)
        self.set(credential={"username": username, "salt": salt.hex(), "hash": _hash(password, salt)})

    # ------------------------------------------------------------- lifecycle
    def store_adoption(self, *, hosts: list[str], token: str, protocol: str, nvr: str,
                       console_id: Optional[str], console_name: Optional[str]) -> None:
        self.data.update(
            hosts=hosts, token=token, protocol=protocol or "wss", nvr=nvr or "UNKNOWN",
            consoleId=console_id, consoleName=console_name, adopted=False,
        )
        # A new adoption may come from a new console: forget the old pin and live view.
        self.data.pop("controllerPin", None)
        self.data.pop("configure", None)
        self.data.pop("lastUpdateId", None)
        self.save()

    def factory_reset(self) -> None:
        keep = {"anonymousId": self.data.get("anonymousId")}
        self.data = keep
        self.save()
        for name in ("device.crt", "device.key"):
            try:
                (self.dir / name).unlink()
            except FileNotFoundError:
                pass
