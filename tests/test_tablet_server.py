"""Real loopback HTTP integration; no Qt backend or user project is opened."""
from __future__ import annotations

import gzip
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from subkit.remote.pairing import PairingStore, default_store_path
from subkit.remote.protocol import FontFile, MAX_FONT_BYTES, ProtocolError, SubtitleSnapshot, VideoAsset
from subkit.remote.server import TabletServer


class FakeBackend:
    """Detached fixtures plus a tiny durable memo ledger to exercise the contract."""

    def __init__(self, root):
        self.root = root
        self.calls = []
        self.failure = None
        self.revision = 3
        self.font = root / "small.otf"
        self.font.write_bytes(b"test font bytes")
        self.fonts = (FontFile(("Family A", "Family B"), self.font),)
        self.video = root / "preview.mp4"
        self.video.write_bytes(bytes(range(256)) * 4)
        self.sidecar = root / "preview.json"
        self.sidecar.write_text('{"verification":{"ok":true}}', encoding="utf-8")
        self.ledger = root / "fake-memos.json"
        self.memo_edits = 0

    def call(self, action, params, *, timeout):
        self.calls.append((action, params, timeout, threading.current_thread().name))
        if self.failure:
            raise self.failure
        if action == "state":
            return {"project_name": "Test Project", "episode_id": "EP01", "revision": self.revision}
        if action == "episodes":
            return {"episodes": [{"id": "EP01", "title": "First", "preview_video":
                                   {"status": "ready", "size": self.video.stat().st_size}}]}
        if action == "subtitle":
            return SubtitleSnapshot(self.revision, "[Script Info]\nTitle: 字幕\n" + "Dialogue: text\n" * 3000,
                                    (1920, 1080), {"0": {"member": "m1", "group": "g1",
                                                        "lane": "original", "kind": "text"}}, self.fonts)
        if action == "video":
            return VideoAsset(self.video, self.sidecar)
        if action == "geometry":
            return {"revision": self.revision, "events": [{"event_index": 0, "member": "m1",
                     "lines": [[1, 2, 30, 40]], "characters": [{"index": 0, "box": [1, 2, 3, 4]}]}]}
        if action == "group":
            return {"gid": params["gid"], "texts": {"original": "元", "translation": "译"},
                    "hidden_fillers": [], "flags": {}, "neighbours": {"previous": None, "next": "g2"},
                    "mark_note": ""}
        if action == "reading_candidates":
            return {"candidates": ["げん"], "a": params["a"], "b": params["b"]}
        if action == "diagnostics":
            return {"ok": True}
        if action == "memos":
            ledger = json.loads(self.ledger.read_text(encoding="utf-8")) if self.ledger.exists() else []
            accepted, duplicates = [], []
            for memo in params["memos"]:
                key = params["device_id"] + ":" + memo["client_memo_id"]
                if key in ledger:
                    duplicates.append(memo["client_memo_id"])
                else:
                    accepted.append(memo["client_memo_id"])
                    ledger.append(key)
                    self.memo_edits += 1
            self.ledger.write_text(json.dumps(ledger), encoding="utf-8")
            return {"ok": True, "revision": self.revision, "accepted": accepted, "duplicates": duplicates}
        if action in ("ops", "open_episode", "preview_video"):
            self.revision += 1
            return {"ok": True, "revision": self.revision, "message": "", "select": "g1"}
        raise AssertionError(action)


class TabletServerTests(unittest.TestCase):
    def setUp(self):
        # Deliberately retained for bridge cleanup, not TemporaryDirectory recursion.
        self.root = Path(tempfile.mkdtemp(prefix="tablet-server-"))
        self.now = [100.0]
        self.store = PairingStore(self.root / "devices.json", clock=lambda: self.now[0])
        self.backend = FakeBackend(self.root)
        self.server = TabletServer(self.backend, self.store, host="127.0.0.1", port=0, backend_timeout=0.2)
        self.server.start()
        self.thread_errors = []
        self.server._http.handle_error = lambda request, address: self.thread_errors.append(sys.exc_info()[1])
        self.token = None

    def tearDown(self):
        self.server.stop()
        self.assertFalse([t.name for t in threading.enumerate() if t.name.startswith("tablet-")])
        self.assertEqual(self.thread_errors, [])

    def request(self, method, path, body=None, headers=None, raw=False):
        headers = dict(headers or {})
        if self.token is not None:
            headers.setdefault("Authorization", "Bearer " + self.token)
        if body is not None and not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers.setdefault("Content-Type", "application/json")
        connection = http.client.HTTPConnection(*self.server.address, timeout=3)
        try:
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            data = response.read()
            status, result_headers = response.status, dict(response.getheaders())
        finally:
            connection.close()
        if not raw and data:
            data = json.loads(data)
        return status, data, result_headers

    def pair(self):
        status, data, _ = self.request("POST", "/v1/pair", {"code": self.store.code, "device_name": "Tablet"})
        self.assertEqual(status, 200)
        self.token = data["token"]
        return data

    def test_diagnostics_auth_validation_and_byte_limits(self):
        record = {"kind": "crash", "created": "2026-11-10T03:00:00Z", "text": "stack"}
        self.assertEqual(self.request("POST", "/v1/diagnostics", {"records": [record]})[0], 401)
        self.pair()
        for bad in ([], [None], [{**record, "kind": "memo"}], [{**record, "created": "yesterday"}],
                    [{**record, "created": "2026-11-10T03:00:00"}], [{**record, "path": "../outside.txt"}],
                    [{**record, "text": 1}]):
            with self.subTest(records=bad):
                self.assertEqual(self.request("POST", "/v1/diagnostics", {"records": bad})[0], 400)
        self.assertEqual(self.request("POST", "/v1/diagnostics", {"records": [record] * 9})[0], 413)
        boundary = {**record, "text": "\u754c" * 87381 + "x"}
        self.assertEqual(len(boundary["text"].encode("utf-8")), 256 * 1024)
        self.assertEqual(self.request("POST", "/v1/diagnostics", {"records": [boundary]})[0], 200)
        self.assertEqual(self.backend.calls[-1][1]["device_name"], "Tablet")
        self.assertEqual(self.request("POST", "/v1/diagnostics",
                                      {"records": [{**boundary, "text": boundary["text"] + "x"}]})[0], 413)
        self.assertEqual(self.request("POST", "/v1/diagnostics", {"records": [record] * 8})[0], 200)

    def revision_waiter(self):
        condition = threading.Condition()
        entered = threading.Event()
        def wait(since, timeout):
            with condition:
                entered.set()
                condition.wait_for(lambda: self.backend.revision != since, timeout)
                return self.backend.revision
        self.backend.wait_revision = wait
        return condition, entered

    def async_request(self, path):
        results, errors = [], []
        def run():
            try:
                results.append(self.request("GET", path))
            except (OSError, http.client.HTTPException) as exc:
                errors.append(exc)
        thread = threading.Thread(target=run)
        thread.start()
        self.addCleanup(thread.join, 3)
        return thread, results, errors

    def test_long_poll_returns_on_revision_without_gui_dispatch(self):
        self.pair()
        condition, entered = self.revision_waiter()
        thread, results, errors = self.async_request("/v1/subtitle?since=3&wait=25")
        self.assertTrue(entered.wait(1))
        self.assertEqual(self.backend.calls, [])
        with condition:
            self.backend.revision = 4
            condition.notify_all()
        thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual((results[0][0], results[0][1]["revision"], results[0][1]["unchanged"]), (200, 4, False))
        self.assertEqual(len(self.backend.calls), 1)

    def test_long_poll_timeout_returns_unchanged(self):
        self.pair()
        self.revision_waiter()
        started = time.monotonic()
        status, data, _ = self.request("GET", "/v1/subtitle?since=3&wait=1")
        elapsed = time.monotonic() - started
        self.assertEqual((status, data), (200, {"revision": 3, "unchanged": True}))
        self.assertGreaterEqual(elapsed, .95)
        self.assertLess(elapsed, 2)
        self.assertEqual(len(self.backend.calls), 1)

    def test_server_stop_interrupts_long_poll_without_backend_wake_hook(self):
        self.pair()
        _, entered = self.revision_waiter()
        thread, _, _ = self.async_request("/v1/subtitle?since=3&wait=25")
        self.assertTrue(entered.wait(1))
        started = time.monotonic()
        self.server.stop()
        thread.join(1)
        self.assertLess(time.monotonic() - started, 1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.backend.calls, [])

    def test_wait_without_since_and_zero_wait_are_immediate(self):
        self.pair()
        def unexpected(*args):
            raise AssertionError("must not wait")
        self.backend.wait_revision = unexpected
        self.assertFalse(self.request("GET", "/v1/subtitle?wait=25")[1]["unchanged"])
        self.assertTrue(self.request("GET", "/v1/subtitle?since=3&wait=0")[1]["unchanged"])
        self.assertTrue(self.request("GET", "/v1/subtitle?since=3")[1]["unchanged"])

    def test_invalid_wait_is_400(self):
        self.pair()
        for query in ("wait=-1", "wait=26", "wait=1.5", "wait=", "wait=abc", "wait=1&wait=2",
                      "wait=0000000000000000"):
            for prefix in ("", "since=3&"):
                with self.subTest(query=prefix + query):
                    self.assertEqual(self.request("GET", "/v1/subtitle?" + prefix + query)[0], 400)
        self.assertEqual(self.backend.calls, [])

    def test_long_poll_authentication_precedes_wait(self):
        _, entered = self.revision_waiter()
        self.assertEqual(self.request("GET", "/v1/subtitle?since=3&wait=25")[0], 401)
        self.assertFalse(entered.is_set())
        self.assertEqual(self.backend.calls, [])

    def test_unpair_during_wait_can_finish_once(self):
        paired = self.pair()
        condition, entered = self.revision_waiter()
        thread, results, errors = self.async_request("/v1/subtitle?since=3&wait=25")
        self.assertTrue(entered.wait(1))
        self.store.unpair(paired["device_id"])
        with condition:
            self.backend.revision = 4
            condition.notify_all()
        thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(results[0][0], 200)
        self.assertEqual(self.request("GET", "/v1/subtitle?since=4&wait=25")[0], 401)

    def test_backend_without_wait_hook_keeps_polling_compatible(self):
        self.pair()
        started = time.monotonic()
        self.assertTrue(self.request("GET", "/v1/subtitle?since=3&wait=25")[1]["unchanged"])
        self.assertLess(time.monotonic() - started, .5)
        self.assertFalse(self.request("GET", "/v1/subtitle?since=2")[1]["unchanged"])

    def test_pair_rotates_code_and_persists_only_hash(self):
        old = self.store.code
        data = self.pair()
        self.assertRegex(old, r"^[0-9]{6}$")
        self.assertNotEqual(old, self.store.code)
        raw = self.store.path.read_text(encoding="utf-8")
        self.assertNotIn(data["token"], raw)
        self.assertNotIn('"code"', raw)
        self.assertIn(hashlib.sha256(data["token"].encode()).hexdigest(), raw)
        self.assertEqual(self.store.devices()[0]["device_name"], "Tablet")

    def test_five_wrong_codes_lock_even_correct_code_for_sixty_seconds(self):
        wrong = "000000" if self.store.code != "000000" else "111111"
        for index in range(5):
            status, _, headers = self.request("POST", "/v1/pair", {"code": wrong, "device_name": "T"})
            self.assertEqual(status, 429 if index == 4 else 401)
        self.assertEqual(headers["Retry-After"], "60")
        self.now[0] += 59.5
        status, _, headers = self.request("POST", "/v1/pair", {"code": self.store.code, "device_name": "T"})
        self.assertEqual(status, 429)
        self.assertEqual(headers["Retry-After"], "1")
        self.now[0] += 0.5
        self.pair()

    def test_lock_cannot_be_reset_by_switch_toggle(self):
        for _ in range(5):
            self.request("POST", "/v1/pair", {"code": "wrong", "device_name": "T"})
        self.server.stop()
        self.server.start()
        self.assertEqual(self.request("POST", "/v1/pair", {"code": self.store.code, "device_name": "T"})[0], 429)

    def test_auth_required_on_all_routes(self):
        for method, path in (("GET", "/v1/state"), ("GET", "/v1/episodes/EP01/video"),
                             ("GET", "/v1/fonts/" + "a" * 64), ("POST", "/v1/ops"),
                             ("POST", "/v1/memos"), ("HEAD", "/v1/state")):
            with self.subTest(path=path, method=method):
                self.assertEqual(self.request(method, path, {} if method == "POST" else None)[0], 401)
        self.token = "invalid"
        self.assertEqual(self.request("GET", "/v1/state")[0], 401)
        self.assertEqual(self.backend.calls, [])

    def test_disabled_rejects_pairing_and_authenticated_requests(self):
        self.pair()
        self.store.disable()
        self.assertEqual(self.request("GET", "/v1/state")[0], 503)
        self.assertEqual(self.request("POST", "/v1/pair", {"code": "123456", "device_name": "T"})[0], 503)

    def test_token_reload_last_seen_and_unpair(self):
        data = self.pair()
        self.server.stop()
        self.store = PairingStore(self.store.path)
        self.server = TabletServer(self.backend, self.store, host="127.0.0.1", port=0)
        self.server.start()
        self.assertEqual(self.request("GET", "/v1/state")[0], 200)
        self.assertTrue(self.store.unpair(data["device_id"]))
        self.assertFalse(self.store.unpair(data["device_id"]))
        self.assertEqual(self.request("GET", "/v1/state")[0], 401)
        self.assertEqual(PairingStore(self.store.path).devices(), [])

    def test_state_and_episode_dispatch(self):
        self.pair()
        self.assertEqual(self.request("GET", "/v1/state")[1]["project_name"], "Test Project")
        self.assertEqual(self.request("GET", "/v1/episodes")[1]["episodes"][0]["preview_video"]["status"], "ready")
        self.assertEqual(self.request("POST", "/v1/episodes/EP02/open", {})[0], 200)
        self.assertEqual(self.request("POST", "/v1/episodes/EP02/preview-video", {"mode": "cpu"})[0], 202)
        self.assertEqual(self.backend.calls[-1][:3], ("preview_video", {"episode_id": "EP02", "options": {"mode": "cpu"}}, 0.2))
        self.assertTrue(all(call[3] == "tablet-request" for call in self.backend.calls))

    def test_ops_dispatch_and_safe_errors(self):
        paired = self.pair()
        body = {"op": "edit_text", "args": {"gid": "g1", "text": "改字"}, "client_op_id": "op-1"}
        self.assertEqual(self.request("POST", "/v1/ops", body)[1]["revision"], 4)
        self.assertEqual(self.backend.calls[-1][1], {**body, "device_id": paired["device_id"]})
        self.backend.failure = ProtocolError("invalid_operation", "Cannot merge last group", 409)
        self.assertEqual(self.request("POST", "/v1/ops", body)[:2],
                         (409, {"error": {"code": "invalid_operation", "message": "Cannot merge last group"}}))
        self.backend.failure = RuntimeError("private path must never escape")
        status, data, _ = self.request("GET", "/v1/state")
        self.assertEqual(status, 500)
        self.assertNotIn("private", str(data))

    def test_backend_timeout(self):
        self.pair()
        self.backend.failure = TimeoutError()
        status, data, _ = self.request("GET", "/v1/state")
        self.assertEqual((status, data["error"]["code"]), (504, "backend_timeout"))

    def test_memo_idempotency_batch_and_server_restart(self):
        self.pair()
        memo = {"client_memo_id": "memo-1", "t_ms": 1234, "text": "", "shown_text": "字幕",
                "category": "读音", "gid": None, "created": "2026-11-04T12:00:00Z"}
        body = {"memos": [memo, memo]}
        result = self.request("POST", "/v1/memos", body)[1]
        self.assertEqual(result["accepted"], ["memo-1"])
        self.assertEqual(result["duplicates"], ["memo-1"])
        self.server.stop()
        self.server.start()
        result = self.request("POST", "/v1/memos", body)[1]
        self.assertEqual(result["accepted"], [])
        self.assertEqual(self.backend.memo_edits, 1)

    def test_subtitle_utf8_polling_and_gzip_quality(self):
        self.pair()
        status, data, headers = self.request("GET", "/v1/subtitle")
        self.assertEqual(status, 200)
        self.assertIn("字幕", data["ass"])
        self.assertEqual(data["playres"], [1920, 1080])
        self.assertEqual(data["owners"]["0"]["member"], "m1")
        self.assertEqual(self.request("GET", "/v1/subtitle?since=3")[1], {"revision": 3, "unchanged": True})
        _, compressed, headers = self.request("GET", "/v1/subtitle", headers={"Accept-Encoding": "gzip"}, raw=True)
        self.assertEqual(headers["Content-Encoding"], "gzip")
        self.assertEqual(json.loads(gzip.decompress(compressed)), data)
        _, plain, headers = self.request("GET", "/v1/subtitle", headers={"Accept-Encoding": "gzip;q=0"}, raw=True)
        self.assertNotIn("Content-Encoding", headers)
        self.assertEqual(json.loads(plain), data)

    def test_fonts_deduplicate_hash_and_families(self):
        self.pair()
        twin = self.root / "twin.otf"
        twin.write_bytes(self.backend.font.read_bytes())
        self.backend.fonts += (FontFile(("Family C", "Family A"), twin),)
        fonts = self.request("GET", "/v1/subtitle")[1]["fonts"]
        self.assertEqual(len(fonts), 1)
        self.assertEqual(fonts[0]["family_names"], ["Family A", "Family B", "Family C"])
        self.assertEqual(fonts[0]["size"], len(self.backend.font.read_bytes()))
        self.assertEqual(fonts[0]["file_name"], "small.otf")
        self.assertEqual(self.request("GET", "/v1/fonts/" + fonts[0]["sha256"], raw=True)[1], self.backend.font.read_bytes())
        self.assertEqual(self.request("GET", "/v1/fonts/" + "0" * 64)[0], 404)

    def test_fonts_choose_smallest_before_applying_cap(self):
        self.pair()
        large = self.root / "large.ttc"
        with large.open("wb") as stream:
            stream.truncate(162 * 1024 * 1024)
        self.backend.fonts = (FontFile(("Family A",), large), FontFile(("Family A",), self.backend.font))
        self.assertEqual(self.request("GET", "/v1/subtitle")[1]["fonts"][0]["file_name"], "small.otf")
        self.backend.fonts = (FontFile(("Family A",), large),)
        status, data, _ = self.request("GET", "/v1/subtitle")
        self.assertEqual((status, data["error"]["code"]), (413, "font_too_large"))

    def test_font_exact_64_mib_boundary(self):
        self.pair()
        with self.backend.font.open("wb") as stream:
            stream.truncate(MAX_FONT_BYTES)
        self.assertEqual(self.request("GET", "/v1/subtitle")[1]["fonts"][0]["size"], MAX_FONT_BYTES)
        with self.backend.font.open("ab") as stream:
            stream.write(b"x")
        self.assertEqual(self.request("GET", "/v1/subtitle")[0], 413)

    def test_geometry_group_and_reading_routes(self):
        self.pair()
        self.assertEqual(self.request("GET", "/v1/geometry?t=120&span=50")[1]["events"][0]["characters"][0]["index"], 0)
        self.assertEqual(self.backend.calls[-1][1], {"t_ms": 120, "span_ms": 50})
        self.assertEqual(self.request("GET", "/v1/groups/g1")[1]["gid"], "g1")
        self.assertEqual(self.request("GET", "/v1/readings/candidates?member=m1&a=0&b=1")[1]["candidates"], ["げん"])

    def test_invalid_queries_and_unknown_routes(self):
        self.pair()
        for path in ("/v1/subtitle?since=-1", "/v1/subtitle?since=1&since=2", "/v1/geometry?t=1",
                     "/v1/geometry?t=x&span=1", "/v1/readings/candidates?member=m1&a=2&b=1"):
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path)[0], 400)
        self.assertEqual(self.request("GET", "/v1/fonts/../../secret")[0], 404)
        self.assertEqual(self.request("GET", "/unknown")[0], 404)
        self.assertEqual(self.backend.calls, [])

    def test_invalid_json_and_body_limits(self):
        self.pair()
        for body in (b"{", b"[]", b'{"args":NaN}', b"\xff"):
            with self.subTest(body=body):
                self.assertEqual(self.request("POST", "/v1/ops", body, {"Content-Type": "application/json"})[0], 400)
        self.assertEqual(self.request("POST", "/v1/ops", b"{}", {"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.request("POST", "/v1/ops", b"{}", {"Content-Length": "1048577", "Content-Type": "application/json"})[0], 413)
        for body in ({"op": "undo", "args": {}}, {"op": "undo", "args": [], "client_op_id": "x"}):
            self.assertEqual(self.request("POST", "/v1/ops", body)[0], 400)
        self.assertEqual(self.request("POST", "/v1/memos", {"memos": []})[0], 400)
        self.assertEqual(self.backend.calls, [])

    def test_video_range_first_middle_suffix_and_open_end(self):
        self.pair()
        full = self.backend.video.read_bytes()
        for value, start, end in (("bytes=0-9", 0, 9), ("bytes=100-199", 100, 199),
                                  ("bytes=-10", 1014, 1023), ("bytes=1000-", 1000, 1023),
                                  ("bytes=1020-9000", 1020, 1023), ("bytes=-9000", 0, 1023)):
            with self.subTest(value=value):
                status, data, headers = self.request("GET", "/v1/episodes/EP01/video", headers={"Range": value}, raw=True)
                self.assertEqual(status, 206)
                self.assertEqual(data, full[start:end+1])
                self.assertEqual(headers["Content-Range"], f"bytes {start}-{end}/1024")
                self.assertEqual(int(headers["Content-Length"]), len(data))

    def test_video_invalid_ranges(self):
        self.pair()
        for value in ("bytes=1024-", "bytes=2-1", "bytes=-0", "bytes=-", "bytes=0-1,3-4", "bad", "bytes=+1-3"):
            with self.subTest(value=value):
                status, _, headers = self.request("GET", "/v1/episodes/EP01/video", headers={"Range": value})
                self.assertEqual(status, 416)
                self.assertEqual(headers["Content-Range"], "bytes */1024")

    def test_video_etag_if_range_and_head(self):
        self.pair()
        status, data, headers = self.request("GET", "/v1/episodes/EP01/video", raw=True)
        self.assertEqual((status, data), (200, self.backend.video.read_bytes()))
        etag = headers["ETag"]
        self.assertEqual(etag, '"' + hashlib.sha256(self.backend.sidecar.read_bytes()).hexdigest() + '"')
        self.assertEqual(self.request("GET", "/v1/episodes/EP01/video", headers={"If-None-Match": etag}, raw=True)[0], 304)
        self.assertEqual(self.request("GET", "/v1/episodes/EP01/video", headers={"If-Range": '"old"', "Range": "bytes=0-9"}, raw=True)[0], 200)
        self.assertEqual(self.request("GET", "/v1/episodes/EP01/video", headers={"If-Range": etag, "Range": "bytes=0-9"}, raw=True)[0], 206)
        status, data, headers = self.request("HEAD", "/v1/episodes/EP01/video", raw=True)
        self.assertEqual((status, data, headers["Content-Length"]), (200, b"", "1024"))

    def test_unverified_video_never_served(self):
        self.pair()
        self.backend.sidecar.write_text('{"verification":{"ok":false}}', encoding="utf-8")
        self.assertEqual(self.request("GET", "/v1/episodes/EP01/video")[0], 409)

    def test_start_stop_closes_idle_keepalive_and_listening_sockets(self):
        self.pair()
        address = self.server.address
        keepalive = http.client.HTTPConnection(*address, timeout=2)
        idle = socket.create_connection(address, timeout=2)
        try:
            keepalive.request("GET", "/v1/state", headers={"Authorization": "Bearer " + self.token})
            keepalive.getresponse().read()
            start = time.monotonic()
            self.server.stop()
            self.assertLess(time.monotonic() - start, 1)
            self.assertIsNone(self.server.address)
            self.assertFalse([t for t in threading.enumerate() if t.name.startswith("tablet-")])
            with self.assertRaises(OSError):
                socket.create_connection(address, timeout=0.2)
            with socket.socket() as rebound:
                rebound.bind(address)
            self.server.stop()
            self.server.start()
            self.assertEqual(self.request("GET", "/v1/state")[0], 200)
        finally:
            idle.close()
            keepalive.close()

    def test_stop_interrupts_blocked_video_stream(self):
        self.pair()
        with self.backend.video.open("wb") as stream:
            stream.truncate(16 * 1024 * 1024)
        client = socket.create_connection(self.server.address, timeout=2)
        try:
            client.sendall(("GET /v1/episodes/EP01/video HTTP/1.1\r\nHost: localhost\r\n"
                            "Authorization: Bearer " + self.token + "\r\n\r\n").encode("ascii"))
            self.assertIn(b"200", client.recv(4096))
            start = time.monotonic()
            self.server.stop()
            self.assertLess(time.monotonic() - start, 1)
        finally:
            client.close()

    def test_video_stream_survives_reader_pause(self):
        # A player stops reading while its buffer is full; the stream must resume, not drop.
        self.pair()
        payload = os.urandom(8 * 1024 * 1024)
        self.backend.video.write_bytes(payload)
        client = socket.create_connection(self.server.address, timeout=5)
        try:
            client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
            client.sendall(("GET /v1/episodes/EP01/video HTTP/1.1\r\nHost: localhost\r\n"
                            "Authorization: Bearer " + self.token + "\r\n\r\n").encode("ascii"))
            received = client.recv(4096)
            time.sleep(1.5)
            while b"\r\n\r\n" not in received:
                received += client.recv(65536)
            head, body = received.split(b"\r\n\r\n", 1)
            self.assertIn(b"200", head.split(b"\r\n", 1)[0])
            while len(body) < len(payload):
                chunk = client.recv(1024 * 1024)
                if not chunk:
                    break
                body += chunk
            self.assertEqual(len(body), len(payload))
            self.assertEqual(body, payload)
        finally:
            client.close()

    def test_stop_waits_for_bounded_backend_dispatch(self):
        self.pair()
        entered = threading.Event()
        original = self.backend.call

        def bounded(action, params, *, timeout):
            entered.set()
            threading.Event().wait(timeout)
            raise TimeoutError()

        self.backend.call = bounded
        client = socket.create_connection(self.server.address, timeout=2)
        try:
            client.sendall(("GET /v1/state HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer "
                            + self.token + "\r\n\r\n").encode("ascii"))
            self.assertTrue(entered.wait(1))
            start = time.monotonic()
            self.server.stop()
            self.assertLess(time.monotonic() - start, 1)
        finally:
            self.backend.call = original
            client.close()

    def test_import_is_qt_free_in_clean_python(self):
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
        result = subprocess.run([sys.executable, "-B", "-c", "import sys; import subkit.remote.server; "
                                 "assert not any(n.startswith('PySide6') for n in sys.modules)"],
                                env=env, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", errors="replace"))

    def test_default_store_uses_local_app_data(self):
        from unittest.mock import patch
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root)}):
            self.assertEqual(default_store_path(), self.root / "DuoSub" / "tablet-devices.json")


if __name__ == "__main__":
    unittest.main()
