"""Local device credentials; only SHA-256 digests are persisted."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import secrets
import tempfile
import threading
import time
from typing import Callable

from .protocol import ProtocolError


def default_store_path() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "DuoSub" / "tablet-devices.json"
    return Path.home() / ".local" / "share" / "DuoSub" / "tablet-devices.json"


class PairingStore:
    def __init__(self, path: Path | None = None, *, clock: Callable[[], float] = time.monotonic):
        self.path = Path(path) if path is not None else default_store_path()
        self._clock = clock
        self._lock = threading.RLock()
        self._enabled = False
        self._code = ""
        self._wrong = 0
        self._locked_until = 0.0
        self._devices: dict[str, dict] = {}
        if self.path.exists():
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data.get("version") != 1 or not isinstance(data.get("devices"), dict):
                raise ValueError("Invalid tablet credential store")
            self._devices = data["devices"]
            for device in self._devices.values():
                if (not isinstance(device, dict) or not isinstance(device.get("device_name"), str)
                        or len(device.get("token_sha256", "")) != 64
                        or not isinstance(device.get("last_seen"), (float, int))):
                    raise ValueError("Invalid tablet device record")

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=self.path.name + ".", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump({"version": 1, "devices": self._devices}, stream, ensure_ascii=False)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _rotate(self):
        previous = self._code
        while self._code == previous:
            self._code = f"{secrets.randbelow(1_000_000):06d}"

    def enable(self) -> str:
        with self._lock:
            if not self._enabled:
                self._enabled = True
                self._rotate()
            return self._code

    def disable(self):
        with self._lock:
            self._enabled = False
            self._code = ""

    @property
    def code(self) -> str:
        with self._lock:
            return self._code

    def require_enabled(self):
        with self._lock:
            if not self._enabled:
                raise ProtocolError("disabled", "Tablet connections are disabled", 503)

    def pair(self, code: str, device_name: str) -> dict:
        with self._lock:
            self.require_enabled()
            remaining = self._locked_until - self._clock()
            if remaining > 0:
                raise ProtocolError("pairing_locked", str(math.ceil(remaining)), 429)
            if self._locked_until:
                self._wrong = 0
                self._locked_until = 0
            if not hmac.compare_digest(code.encode("utf-8"), self._code.encode("ascii")):
                self._wrong += 1
                if self._wrong >= 5:
                    self._locked_until = self._clock() + 60
                    raise ProtocolError("pairing_locked", "60", 429)
                raise ProtocolError("invalid_code", "Incorrect pairing code", 401)
            token = secrets.token_urlsafe(32)
            device_id = secrets.token_hex(16)
            self._devices[device_id] = {"device_name": device_name,
                                        "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
                                        "last_seen": time.time()}
            try:
                self._save()
            except OSError:
                del self._devices[device_id]
                raise
            self._wrong = 0
            self._rotate()
            return {"token": token, "device_id": device_id}

    def authenticate(self, token: str) -> str:
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._lock:
            self.require_enabled()
            match = None
            for device_id, device in self._devices.items():
                if hmac.compare_digest(digest, device["token_sha256"]):
                    match = device_id
            if match is None:
                raise ProtocolError("unauthorized", "A paired device token is required", 401)
            device = self._devices[match]
            if time.time() - device["last_seen"] >= 30:
                device["last_seen"] = time.time()
                self._save()
            return match

    def devices(self) -> list[dict]:
        with self._lock:
            return [{"device_id": key, "device_name": value["device_name"],
                     "last_seen": value["last_seen"]} for key, value in self._devices.items()]

    def unpair(self, device_id: str) -> bool:
        with self._lock:
            device = self._devices.pop(device_id, None)
            if device is None:
                return False
            try:
                self._save()
            except OSError:
                self._devices[device_id] = device
                raise
            return True
