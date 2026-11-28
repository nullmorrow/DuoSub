"""Detached values and GUI-dispatch contract for the Qt-free tablet server."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

DEFAULT_PORT = 47321
MAX_FONT_BYTES = 64 * 1024 * 1024
MAX_REQUEST_BYTES = 1024 * 1024


class ProtocolError(Exception):
    """A safe, client-facing error; never include document paths or tracebacks."""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


@dataclass(frozen=True)
class FontFile:
    family_names: tuple[str, ...]
    path: Path


@dataclass(frozen=True)
class SubtitleSnapshot:
    revision: int
    ass_text: str
    playres: tuple[int, int]
    owners: dict[str, dict[str, Any]]
    fonts: tuple[FontFile, ...] = ()
    missing_fonts: tuple[str, ...] = ()   # families with no reachable file on the PC; the tablet falls back


@dataclass(frozen=True)
class VideoAsset:
    path: Path
    sidecar: Path


class Backend(Protocol):
    # Optional extensions, discovered with getattr (not required for old backends):
    # wait_revision(since, timeout) -> current revision, thread-safe and Qt-free.
    # wake_revision_waiters() wakes current waits without changing the revision.
    # A wait returns on change, timeout, wake or backend stop, using a condition
    # predicate to avoid missed publication between checking and sleeping; a
    # disabled backend may raise ProtocolError("disabled", ..., 503).
    def call(self, action: str, params: dict[str, Any], *, timeout: float) -> Any:
        """Marshal ONE action to the GUI thread and return a detached snapshot.

        Actions/parameters/results are specified in TABLET-PROTOCOL.md. Every call,
        including reads, must be marshalled by the implementation. Bound the wait
        by timeout; raise TimeoutError on expiry and cancel a queued action before
        it starts. An already-started mutation must complete atomically; retries
        use durable client IDs. Never return documents, locks or lazy iterators.
        HTTP threads hold no document locks. The GUI must not join HTTP threads
        while waiting for them to execute GUI work (cancel pending dispatch first).
        Memo deduplication is durable and atomic with edits, owned by the backend.
        """
        ...
