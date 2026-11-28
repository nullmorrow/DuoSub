"""Small LAN HTTP service. Documents are accessed exclusively through Backend."""
from __future__ import annotations

from datetime import datetime
import gzip
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import select
import socket
import threading
import time
from urllib.parse import parse_qs, unquote, urlsplit

STREAM_STALL_SECONDS = 60.0   # a paused player keeps its connection; reconnects use Range anyway

from .pairing import PairingStore
from .protocol import (Backend, DEFAULT_PORT, MAX_FONT_BYTES, MAX_REQUEST_BYTES,
                       ProtocolError, SubtitleSnapshot, VideoAsset)


def _text(data, key, *, maximum=256):
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ProtocolError("invalid_request", f"Invalid {key}")
    return value


def _integer(query, key, default=None):
    values = query.get(key)
    if values is None and default is not None:
        return default
    if not values or len(values) != 1 or not re.fullmatch(r"[0-9]{1,15}", values[0]):
        raise ProtocolError("invalid_request", f"Invalid {key}")
    return int(values[0])


def _range(value: str, size: int) -> tuple[int, int]:
    match = re.fullmatch(r"bytes=([0-9]*)-([0-9]*)", value)
    if not match or not any(match.groups()) or size == 0:
        raise ValueError("Invalid range")
    first, last = match.groups()
    if not first:
        length = int(last)
        if not length:
            raise ValueError("Empty suffix")
        return max(0, size - length), size - 1
    start, end = int(first), min(int(last), size - 1) if last else size - 1
    if start >= size or start > end:
        raise ValueError("Unsatisfiable range")
    return start, end


_DIGESTS: dict[tuple[str, int, int], str] = {}   # (path, size, mtime_ns) -> sha256; fonts rarely change
_DIGESTS_LOCK = threading.Lock()


def _digest(path: Path, stream) -> tuple[int, str]:
    stat = os.fstat(stream.fileno())
    key = (str(path), stat.st_size, stat.st_mtime_ns)
    with _DIGESTS_LOCK:
        known = _DIGESTS.get(key)
    if known is None:
        if stat.st_size > MAX_FONT_BYTES:
            return stat.st_size, ""
        known = hashlib.file_digest(stream, "sha256").hexdigest()
        with _DIGESTS_LOCK:
            _DIGESTS[key] = known
    return stat.st_size, known


def _font_files(snapshot: SubtitleSnapshot) -> dict[str, tuple[Path, dict]]:
    # Backend resolves family candidates; defensively prefer the smallest here too.
    families = {}
    for font in snapshot.fonts:
        path = Path(font.path)
        size = path.stat().st_size
        for family in font.family_names:
            if family not in families or size < families[family][0]:
                families[family] = (size, path)
    paths = {}
    for family, (size, path) in families.items():
        if size > MAX_FONT_BYTES:
            raise ProtocolError("font_too_large", "A resolved font exceeds 64 MiB", 413)
        paths.setdefault(path, []).append(family)
    result = {}
    for path, names in paths.items():
        with path.open("rb") as stream:
            size, digest = _digest(path, stream)
            if size > MAX_FONT_BYTES:
                raise ProtocolError("font_too_large", "A resolved font exceeds 64 MiB", 413)
        if size > MAX_FONT_BYTES:
            raise ProtocolError("font_too_large", "A resolved font exceeds 64 MiB", 413)
        if digest in result:
            result[digest][1]["family_names"].extend(names)
        else:
            result[digest] = (path, {"family_names": list(names), "sha256": digest,
                                     "size": size, "file_name": path.name})
    for _, metadata in result.values():
        metadata["family_names"] = sorted(set(metadata["family_names"]))
    return result


class _HTTPServer(ThreadingHTTPServer):
    daemon_threads = False
    block_on_close = True
    allow_reuse_address = True

    def __init__(self, address, owner):
        self.owner = owner
        self.connections = set()
        self.connections_lock = threading.Lock()
        super().__init__(address, _Handler)

    def process_request(self, request, client_address):
        with self.connections_lock:
            self.connections.add(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            with self.connections_lock:
                self.connections.discard(request)
            raise

    def process_request_thread(self, request, client_address):
        threading.current_thread().name = "tablet-request"
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self.connections_lock:
                self.connections.discard(request)

    def close_connections(self):
        with self.connections_lock:
            for connection in tuple(self.connections):
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                connection.close()


class TabletServer:
    def __init__(self, backend: Backend, pairing: PairingStore | None = None, *,
                 host: str = "0.0.0.0", port: int = DEFAULT_PORT, backend_timeout: float = 10.0):
        if backend_timeout <= 0:
            raise ValueError("backend_timeout must be positive")
        self.backend = backend
        self.pairing = pairing if pairing is not None else PairingStore()
        self.host, self.port, self.backend_timeout = host, port, backend_timeout
        self._http = None
        self._thread = None
        self._lifecycle = threading.Lock()
        self._stopping = threading.Event()

    @property
    def address(self):
        return self._http.server_address if self._http else None

    def start(self):
        with self._lifecycle:
            if self._http is not None:
                return self.address
            http = _HTTPServer((self.host, self.port), self)
            try:
                self._stopping.clear()
                self.pairing.enable()
                thread = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.05},
                                          name="tablet-http", daemon=False)
                thread.start()
            except BaseException:
                http.server_close()
                self.pairing.disable()
                raise
            self._http, self._thread = http, thread
            return self.address

    def stop(self):
        """Cancel GUI dispatches before calling from the GUI thread (see Backend)."""
        with self._lifecycle:
            self.pairing.disable()
            if self._http is None:
                return
            self._stopping.set()
            wake = getattr(self.backend, "wake_revision_waiters", None)
            if wake is not None:
                wake()
            self._http.shutdown()
            self._http.close_connections()
            self._http.server_close()  # Joins request threads; Backend must honour timeout.
            self._thread.join()
            self._http = self._thread = None


class _SocketReader(io.RawIOBase):
    """Poll reads so Windows timeout-mode select cannot delay socket shutdown."""

    def __init__(self, connection):
        self.connection = connection

    def readable(self):
        return True

    def readinto(self, buffer):
        deadline = time.monotonic() + 10
        while self.connection.fileno() >= 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Request read timed out")
            try:
                ready, _, _ = select.select([self.connection], [], [], min(0.1, remaining))
                if ready:
                    return self.connection.recv_into(buffer)
            except (OSError, ValueError):
                return 0
        return 0


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "DuoSubTablet/1"
    sys_version = ""

    def setup(self):
        super().setup()
        self.rfile.close()
        self.rfile = io.BufferedReader(_SocketReader(self.connection))
        self.connection.settimeout(0.2)  # Also bounds blocked writes during stop.

    def log_message(self, format, *args):
        pass  # Do not log credentials, query text or document data.

    def do_GET(self):
        self._handle()

    def do_HEAD(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def end_headers(self):
        self._response_started = True
        super().end_headers()

    def _error(self, status, payload, headers):
        # A failed download is truncated and retried using Range; never append a
        # second HTTP response to a partially transmitted MP4 or closed socket.
        if getattr(self, "_response_started", False) or self.connection.fileno() < 0:
            return
        try:
            self._json(status, payload, headers)
        except OSError:
            pass

    def _json(self, status, payload, headers=None):
        raw = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        extra = dict(headers or {})
        if self.path.split("?", 1)[0] == "/v1/subtitle":
            extra["Vary"] = "Accept-Encoding"
            for item in self.headers.get("Accept-Encoding", "").split(","):
                parts = item.strip().split(";")
                if parts[0].strip().lower() == "gzip":
                    quality = 1.0
                    try:
                        for parameter in parts[1:]:
                            key, value = parameter.strip().split("=", 1)
                            if key == "q":
                                quality = float(value)
                    except ValueError:
                        quality = 0
                    if 0 < quality <= 1:
                        raw = gzip.compress(raw, mtime=0)
                        extra["Content-Encoding"] = "gzip"
                    break
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in extra.items():
            self.send_header(key, str(value))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(raw)

    def _body(self):
        if self.headers.get("Transfer-Encoding"):
            raise ProtocolError("invalid_request", "Transfer-Encoding is unsupported")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
            raise ProtocolError("invalid_request", "One Content-Length is required")
        length = int(lengths[0])
        if length > MAX_REQUEST_BYTES:
            raise ProtocolError("request_too_large", "JSON request exceeds 1 MiB", 413)
        if self.headers.get_content_type() != "application/json":
            raise ProtocolError("invalid_request", "Expected application/json", 415)
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ProtocolError("invalid_request", "Incomplete request body")
        try:
            data = json.loads(raw.decode("utf-8"), parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
        except (ValueError, RecursionError):
            raise ProtocolError("invalid_request", "Invalid UTF-8 JSON") from None
        if not isinstance(data, dict):
            raise ProtocolError("invalid_request", "Expected a JSON object")
        return data

    def _call(self, action, params=None):
        try:
            return self.server.owner.backend.call(action, params or {}, timeout=self.server.owner.backend_timeout)
        except TimeoutError:
            raise ProtocolError("backend_timeout", "GUI dispatch timed out", 504) from None

    def _handle(self):
        self._response_started = False
        try:
            # Consume bounded POST input before closing on an auth error. Closing
            # with unread input can reset Windows sockets before the 401 arrives.
            data = self._body() if self.command == "POST" else None
            self.server.owner.pairing.require_enabled()
            parsed = urlsplit(self.path)
            path = unquote(parsed.path)
            query = parse_qs(parsed.query, keep_blank_values=True)
            if path == "/v1/pair" and self.command == "POST":
                code, name = _text(data, "code", maximum=6), _text(data, "device_name", maximum=128)
                self._json(200, self.server.owner.pairing.pair(code, name))
                return
            auth = self.headers.get_all("Authorization", [])
            if len(auth) != 1 or not auth[0].startswith("Bearer ") or len(auth[0]) > 512:
                raise ProtocolError("unauthorized", "A paired device token is required", 401)
            device_id = self.server.owner.pairing.authenticate(auth[0][7:])
            if self.command in ("GET", "HEAD"):
                self._get(path, query)
            else:
                self._post(path, data, device_id)
        except ProtocolError as error:
            self.close_connection = True
            headers = {"Connection": "close"}
            if error.status == 401:
                headers["WWW-Authenticate"] = "Bearer"
            if error.code == "pairing_locked":
                headers["Retry-After"] = error.message
            self._error(error.status, {"error": {"code": error.code, "message": error.message}}, headers)
        except TimeoutError:
            self.close_connection = True
            self._error(408, {"error": {"code": "request_timeout", "message": "Request timed out"}},
                       {"Connection": "close"})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
        except Exception:
            self.close_connection = True
            self._error(500, {"error": {"code": "internal_error", "message": "Request failed"}},
                       {"Connection": "close"})

    def _get(self, path, query):
        if path in ("/v1/state", "/v1/episodes"):
            self._json(200, self._call(path.rsplit("/", 1)[1]))
        elif path == "/v1/subtitle":
            since = _integer(query, "since", -1)
            wait = _integer(query, "wait", 0)
            if wait > 25:
                raise ProtocolError("invalid_request", "Invalid wait")
            wait_revision = getattr(self.server.owner.backend, "wait_revision", None)
            if since >= 0 and wait and wait_revision is not None:
                deadline = time.monotonic() + wait
                # Short condition waits also bound shutdown for optional backends
                # without a wake hook, including a waiter racing with stop().
                while not self.server.owner._stopping.is_set():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or wait_revision(since, min(remaining, 0.1)) != since:
                        break
                if self.server.owner._stopping.is_set():
                    raise ProtocolError("disabled", "Tablet connections are disabled", 503)
            snapshot = self._call("subtitle", {"since": since})
            if since == snapshot.revision:
                self._json(200, {"revision": snapshot.revision, "unchanged": True})
            else:
                fonts = _font_files(snapshot)
                self._json(200, {"revision": snapshot.revision, "unchanged": False,
                                 "ass": snapshot.ass_text, "playres": list(snapshot.playres),
                                 "owners": snapshot.owners, "fonts": [v[1] for v in fonts.values()],
                                 "missing_fonts": list(snapshot.missing_fonts)})
        elif path == "/v1/geometry":
            t, span = _integer(query, "t"), _integer(query, "span")
            self._json(200, self._call("geometry", {"t_ms": t, "span_ms": span}))
        elif path == "/v1/readings/candidates":
            member = query.get("member", [])
            if len(member) != 1 or not member[0] or len(member[0]) > 256:
                raise ProtocolError("invalid_request", "Invalid member")
            a, b = _integer(query, "a"), _integer(query, "b")
            if a >= b:
                raise ProtocolError("invalid_request", "Expected a < b")
            self._json(200, self._call("reading_candidates", {"member": member[0], "a": a, "b": b}))
        elif match := re.fullmatch(r"/v1/groups/([^/]+)", path):
            self._json(200, self._call("group", {"gid": match[1]}))
        elif match := re.fullmatch(r"/v1/episodes/([^/]+)/video", path):
            asset = self._call("video", {"episode_id": match[1]})
            if not isinstance(asset, VideoAsset):
                raise TypeError("Expected VideoAsset")
            sidecar = asset.sidecar.read_bytes()
            if not json.loads(sidecar).get("verification", {}).get("ok"):
                raise ProtocolError("video_unavailable", "Preview verification has not passed", 409)
            self._file(asset.path, '"' + hashlib.sha256(sidecar).hexdigest() + '"', "video/mp4")
        elif match := re.fullmatch(r"/v1/fonts/([0-9a-f]{64})", path):
            fonts = _font_files(self._call("subtitle", {"since": -1}))
            if match[1] not in fonts:
                raise ProtocolError("not_found", "Font is not in the current subtitle", 404)
            self._file(fonts[match[1]][0], '"' + match[1] + '"', "application/octet-stream")
        else:
            raise ProtocolError("not_found", "Unknown endpoint", 404)

    def _post(self, path, data, device_id):
        if match := re.fullmatch(r"/v1/episodes/([^/]+)/(open|preview-video)", path):
            action = "open_episode" if match[2] == "open" else "preview_video"
            self._json(200 if action == "open_episode" else 202,
                       self._call(action, {"episode_id": match[1], "options": data}))
        elif path == "/v1/ops":
            _text(data, "op")
            _text(data, "client_op_id")
            if not isinstance(data.get("args"), dict):
                raise ProtocolError("invalid_request", "Expected args object")
            self._json(200, self._call("ops", {**data, "device_id": device_id}))
        elif path == "/v1/diagnostics":
            records = data.get("records")
            if not isinstance(records, list) or not records:
                raise ProtocolError("invalid_request", "Expected diagnostic records")
            if len(records) > 8:
                raise ProtocolError("request_too_large", "At most 8 diagnostic records", 413)
            total = 0
            for record in records:
                if (not isinstance(record, dict) or set(record) != {"kind", "created", "text"}
                        or record.get("kind") != "crash" or not isinstance(record.get("text"), str)):
                    raise ProtocolError("invalid_request", "Invalid diagnostic record")
                created = _text(record, "created", maximum=64)
                try:
                    stamp = datetime.fromisoformat(created.replace("Z", "+00:00"))
                    if "T" not in created or stamp.tzinfo is None:
                        raise ValueError()
                    total += len(record["text"].encode("utf-8"))
                except (ValueError, UnicodeError):
                    raise ProtocolError("invalid_request", "Invalid diagnostic text or timestamp") from None
            if total > 256 * 1024:
                raise ProtocolError("request_too_large", "Diagnostic text exceeds 256 KiB", 413)
            device = next(d for d in self.server.owner.pairing.devices() if d["device_id"] == device_id)
            self._json(200, self._call("diagnostics", {"records": records, "device_name": device["device_name"]}))
        elif path == "/v1/memos":
            memos = data.get("memos")
            if not isinstance(memos, list) or not 1 <= len(memos) <= 100:
                raise ProtocolError("invalid_request", "Expected 1..100 memos")
            for memo in memos:
                if not isinstance(memo, dict):
                    raise ProtocolError("invalid_request", "Expected memo object")
                _text(memo, "client_memo_id")
                _text(memo, "created", maximum=64)
                if type(memo.get("t_ms")) is not int or memo["t_ms"] < 0:
                    raise ProtocolError("invalid_request", "Invalid t_ms")
                for key in ("text", "shown_text"):
                    if not isinstance(memo.get(key), str):
                        raise ProtocolError("invalid_request", f"Invalid {key}")
                for key in ("gid", "category"):
                    if memo.get(key) is not None and not isinstance(memo[key], str):
                        raise ProtocolError("invalid_request", f"Invalid {key}")
            self._json(200, self._call("memos", {"memos": memos, "device_id": device_id}))
        else:
            raise ProtocolError("not_found", "Unknown endpoint", 404)

    def _file(self, path, etag, content_type):
        with Path(path).open("rb") as stream:
            size = stream.seek(0, 2)
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.end_headers()
                return
            start, end, status = 0, size - 1, 200
            value = self.headers.get("Range")
            if value and self.headers.get("If-Range", etag) == etag:
                try:
                    start, end = _range(value, size)
                except ValueError:
                    self._json(416, {"error": {"code": "invalid_range", "message": "Unsatisfiable range"}},
                               {"Content-Range": f"bytes */{size}", "ETag": etag})
                    return
                status = 206
            length = max(0, end - start + 1)
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            self.send_header("ETag", etag)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "private, no-cache")
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if self.command == "HEAD":
                return
            stream.seek(start)
            while length:
                chunk = stream.read(min(length, 256 * 1024))
                if not chunk:
                    self.close_connection = True
                    return
                self._stream_write(chunk)
                length -= len(chunk)

    def _stream_write(self, data):
        """Players stop reading for many seconds when their buffer is full; the 0.2 s socket
        timeout must not cut such a stream. Wait for writability in short polls (so stop()
        still closes promptly) and give up only after STREAM_STALL_SECONDS without progress."""
        view = memoryview(data)
        last_progress = time.monotonic()
        while view:
            if self.connection.fileno() < 0:
                raise ConnectionError("Connection closed")
            _, writable, _ = select.select([], [self.connection], [], 0.1)
            if not writable:
                if time.monotonic() - last_progress > STREAM_STALL_SECONDS:
                    raise TimeoutError("Client stopped reading")
                continue
            sent = self.connection.send(view)
            view = view[sent:]
            last_progress = time.monotonic()
