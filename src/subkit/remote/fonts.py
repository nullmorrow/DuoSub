"""Resolve subtitle font families to font files for the tablet, off the GUI thread.

Font library entries may point at a mapped network drive.  When that drive is offline, the first
``stat`` on it blocks for tens of seconds, so every network root is probed once with a short
timeout and skipped while it does not answer.  Local candidates are always preferred; a font found on a
network drive is copied into the project (``FontCache``) and that copy stands in while the drive is
offline.  A family with no reachable file and no copy is reported as missing instead of failing the
whole subtitle.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
from pathlib import Path
import threading
import time
from typing import Callable, Iterable, Mapping

from .protocol import MAX_FONT_BYTES

PROBE_TIMEOUT_S = 2.0      # a network root that does not answer within this is treated as offline
RETRY_S = 60.0             # offline roots and missing families are tried again after this long
DRIVE_REMOTE = 4


def _windows_remote(root: str) -> bool:
    if root.startswith(("\\\\", "//")):
        return True
    try:
        return ctypes.windll.kernel32.GetDriveTypeW(root) == DRIVE_REMOTE
    except (AttributeError, OSError):
        return False


class FontCache:
    """Project-local copies of fonts found on network drives (``<project>/cache/tablet/fonts``).

    A family resolved from a network drive is copied here, named by content hash; when the drive is
    offline later, the copy is used instead.  ``index.json`` maps casefolded family names to the copy and
    the source's path, size and modification time, so a changed source is copied again.
    """
    INDEX = "index.json"

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    def _index(self) -> dict:
        try:
            data = json.loads((self.root / self.INDEX).read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_index(self, data: dict) -> None:
        temporary = self.root / (self.INDEX + ".tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(temporary, self.root / self.INDEX)

    def lookup(self, family: str) -> Path | None:
        entry = self._index().get(family.casefold())
        if not isinstance(entry, dict) or not isinstance(entry.get("file"), str):
            return None
        path = self.root / Path(entry["file"]).name
        return path if path.is_file() else None

    def store(self, family: str, source: Path) -> Path:
        """Return the local copy of ``source`` for ``family``, copying it first when new or changed."""
        stat = source.stat()
        data = self._index()
        key = family.casefold()
        entry = data.get(key)
        if (isinstance(entry, dict) and entry.get("source") == str(source) and entry.get("size") == stat.st_size
                and entry.get("mtime_ns") == stat.st_mtime_ns and (self.root / str(entry.get("file"))).is_file()):
            return self.root / entry["file"]
        if stat.st_size > MAX_FONT_BYTES:
            return source                          # never sent to the tablet anyway
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = self.root / f"{os.getpid()}-{threading.get_ident()}.part"
        digest = hashlib.sha256()
        try:
            with source.open("rb") as reader, temporary.open("wb") as writer:
                while chunk := reader.read(1 << 20):
                    digest.update(chunk)
                    writer.write(chunk)
            name = digest.hexdigest() + source.suffix.lower()
            os.replace(temporary, self.root / name)
        finally:
            temporary.unlink(missing_ok=True)
        data[key] = {"file": name, "family": family, "source": str(source),
                     "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
        self._write_index(data)
        self._prune(data)
        return self.root / name

    def _prune(self, data: dict) -> None:
        keep = {self.INDEX} | {str(e.get("file")) for e in data.values() if isinstance(e, dict)}
        for path in self.root.iterdir():
            if path.is_file() and path.name not in keep and not path.name.endswith((".part", ".tmp")):
                try:
                    path.unlink()
                except OSError:
                    pass


def is_remote(path: Path | str) -> bool:
    root = Path(path).anchor
    if not root:
        return False
    return _windows_remote(root) if os.name == "nt" else False


class FontResolver:
    """Thread-safe; one instance per tablet backend keeps the offline-root memory between previews."""

    def __init__(self, *, probe_timeout: float = PROBE_TIMEOUT_S, retry_s: float = RETRY_S,
                 clock: Callable[[], float] = time.monotonic,
                 remote: Callable[[Path | str], bool] = is_remote) -> None:
        self.probe_timeout, self.retry_s, self.clock, self.remote = probe_timeout, retry_s, clock, remote
        self._lock = threading.Lock()
        self._roots: dict[str, tuple[bool, float]] = {}

    def reachable(self, path: Path | str) -> bool:
        root = Path(path).anchor
        now = self.clock()
        with self._lock:
            known = self._roots.get(root)
        if known is not None and (known[0] or now - known[1] < self.retry_s):
            return known[0]
        answer: list[bool] = []
        probe = threading.Thread(target=lambda: answer.append(os.path.isdir(root)), daemon=True,
                                 name="DuoSub font drive probe")
        probe.start()
        probe.join(self.probe_timeout)
        ok = bool(answer and answer[0])
        with self._lock:
            self._roots[root] = (ok, now)
        return ok

    def _existing(self, paths: Iterable[Path]) -> list[Path]:
        result = []
        for path in paths:
            try:
                if path.is_file():
                    result.append(path)
            except OSError:
                pass
        return result

    def resolve_one(self, candidates: Iterable[Path | str]) -> Path | None:
        unique = sorted({Path(p) for p in candidates}, key=str)
        local = [p for p in unique if not self.remote(p)]
        found = self._existing(local)
        if not found:
            found = self._existing(p for p in unique if p not in local and self.reachable(p))
        if not found:
            return None

        def size(p: Path) -> int:
            try:
                return p.stat().st_size
            except OSError:
                return 1 << 62
        return min(found, key=lambda p: (size(p), str(p)))

    def resolve(self, families: Iterable[str], registered: Mapping[str, Iterable[Path | str]],
                lookup: Callable[[str], Iterable[Path | str]],
                cache: FontCache | None = None) -> dict[str, Path | None]:
        """``registered`` maps casefolded family names to installed files; ``lookup`` is the font library.
        With ``cache``, fonts found on network drives are served from a local copy, which also stands in
        while the drive is offline."""
        result = {}
        for family in families:
            candidates = list(registered.get(family.casefold(), []))
            try:
                candidates += list(lookup(family))
            except (OSError, ValueError):
                pass
            path = self.resolve_one(candidates)
            if cache is not None:
                if path is not None and self.remote(path):
                    try:
                        path = cache.store(family, path)
                    except OSError:
                        pass                       # keep serving the network file; copy again next time
                elif path is None:
                    path = cache.lookup(family)
            result[family] = path
        return result
