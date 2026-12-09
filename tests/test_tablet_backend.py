"""Loopback HTTP, real Qt/editor/history, isolated soma copy and player double."""
from copy import deepcopy
import hashlib
import http.client
import json
from pathlib import Path
import shutil
import threading
import time
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QTimer

from tests import test_convert_ui as fixtures
from subkit.ass import AssDocument
from subkit.core.ops import Editor
from subkit.core.readings import annotate_member
from subkit.core.workspace import Project
from subkit.model.serialize import document_to_json, load_document, save_document
from subkit.remote.pairing import PairingStore
from subkit_app.tablet import TabletBackend
from subkit_app.views.tablet_dialog import TabletDialog


class TabletBackendTests(unittest.TestCase):
    setUpClass = fixtures.ConversionUI.__dict__["setUpClass"]
    _dispose = fixtures.ConversionUI._dispose
    group = fixtures.ConversionUI.group

    def setUp(self):
        fixtures.ConversionUI.setUp(self)
        self.cn = self.group("g1", text="翻译一")
        self.jp = self.group("temporary", text="私だ。次だ。")
        self.doc.groups.pop()
        self.jp.group, self.jp.lane, self.jp.lang, self.jp.style = "g1", "original", "ja", "JP"
        self.doc.groups[0].members.append(self.jp.id)
        self.next = self.group("g2", text="翻译二", start=4000)
        self.jp2 = self.group("temporary2", text="他だ。後だ。", start=4000)
        self.doc.groups.pop()
        self.jp2.group, self.jp2.lane, self.jp2.lang, self.jp2.style = "g2", "original", "ja", "JP"
        self.doc.groups[1].members.append(self.jp2.id)
        self.doc.structure_changed()
        for member in (self.jp, self.jp2):
            annotate_member(self.doc, member, self.window._engine())
        root = self.path / "soma"
        shutil.copytree(fixtures.ROOT / "test_projects" / "soma", root, ignore=shutil.ignore_patterns("cache"))
        self.real_project = Project.open(root)
        self.real_episode = self.real_project.episode(self.real_project.episode_ids()[0])
        self.project.root = root
        self.project.data["episodes"] = self.real_project.data["episodes"]
        self.project.dict_path = self.real_project.dict_path
        self.project.episode_ids = self.real_project.episode_ids
        self.project.episode = self.real_project.episode
        self.episode.data = {"media": {"audio_track": None}}
        self.episode.dir = self.real_episode.dir
        self.real_episode.document = self.doc
        self.episode.save = lambda: save_document(self.doc, self.episode.dir / "document.json")
        self.window.select_group("g1")
        self.backend = TabletBackend(self.window, pairing=PairingStore(self.path / "devices.json"))
        self.window.tablet = self.backend
        self.backend.start(0, "127.0.0.1")
        self.addCleanup(self.backend.stop)
        _, result = self.http("POST", "/v1/pair", {"code": self.backend.pairing.code, "device_name": "test tablet"}, auth=False)
        self.token = result["token"]
        self.serial = 0

    def http(self, method, path, body=None, *, auth=True):
        result = []
        error = []
        address = self.backend.server.address
        def run():
            connection = http.client.HTTPConnection(*address, timeout=3)
            try:
                headers = {"Content-Type": "application/json"}
                if auth:
                    headers["Authorization"] = "Bearer " + self.token
                connection.request(method, path, json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None, headers)
                response = connection.getresponse()
                payload = response.read()
                result.append((response.status, json.loads(payload) if response.getheader("Content-Type", "").startswith("application/json") else payload))
            except Exception as exc:
                error.append(exc)
            finally:
                connection.close()
        thread = threading.Thread(target=run)
        thread.start()
        deadline = time.monotonic() + 5
        while thread.is_alive() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.001)
        thread.join(1)
        self.assertFalse(thread.is_alive())
        if error:
            raise error[0]
        return result[0]

    def test_diagnostics_writes_safe_utf8_files_without_session_or_gui_dispatch(self):
        folder = self.path / "logs"
        before = self.snapshot()
        session = self.window.session
        revision = self.backend._revision
        record = {"kind": "crash", "created": "2026-11-10T03:00:00Z", "text": "App: 0.34.2\n\u5806\u6808"}
        with patch("subkit_app.crash_log.log_dir", return_value=folder), \
                patch.object(self.backend, "attach", side_effect=AssertionError("must not attach")), \
                patch.object(self.backend, "_require_session", side_effect=AssertionError("must not use session")), \
                patch.object(session, "request_preview", side_effect=AssertionError("must not start preview")), \
                patch("subkit_app.tablet.deepcopy", side_effect=AssertionError("must not copy shared objects")):
            self.window.session = None
            try:
                for _ in range(2):
                    self.assertEqual(self.http("POST", "/v1/diagnostics", {"records": [record, record]}),
                                     (200, {"ok": True}))
                self.assertEqual(self.http("POST", "/v1/diagnostics",
                                          {"records": [{**record, "path": "../escape.txt"}]})[0], 400)
            finally:
                self.window.session = session
        files = list(folder.iterdir())
        self.assertEqual(len(files), 4)
        for path in files:
            self.assertRegex(path.name, r"^tablet-crash-[0-9]{8}-[0-9]{6}(?:-[0-9]+)?\.txt$")
            self.assertEqual(path.read_text(encoding="utf-8"), "test tablet\n" + record["created"] + "\n" + record["text"])
        self.assertFalse((self.path / "escape.txt").exists())
        self.assertEqual(self.backend._revision, revision)
        self.assertEqual(self.snapshot(), before)

    def op(self, op, args=None, ident=None):
        self.serial += 1
        return self.http("POST", "/v1/ops", {"op": op, "args": args or {}, "client_op_id": ident or str(self.serial)})

    def snapshot(self):
        data = deepcopy(document_to_json(self.doc))
        for key in ("revision", "tablet_ops", "tablet_memos"):
            data.pop(key, None)
        annotations = list(data["annotations"].values())
        for annotation in annotations:
            annotation.pop("id", None)
        data["annotations"] = sorted(annotations, key=lambda a: (a["member"], a["base"], a["text"]))
        return data

    def start_revision_wait(self):
        revision = self.backend._revision
        entered, results = threading.Event(), []
        def run():
            entered.set()
            try:
                results.append(self.backend.wait_revision(revision, 5))
            except Exception as exc:
                results.append(exc)
        thread = threading.Thread(target=run)
        thread.start()
        self.addCleanup(thread.join, 1)
        self.assertTrue(entered.wait(1))
        return thread, results, revision

    def test_revision_wait_wakes_on_publication_attach_late_font_and_stop(self):
        self.font_preview()
        self.wait_fonts()
        thread, results, revision = self.start_revision_wait()
        # An already prepared candidate is published atomically before notifying.
        self.backend._candidate = deepcopy(self.backend._preview)
        self.backend._publish_ready()
        thread.join(1)
        self.assertEqual(results, [revision + 1])
        self.assertEqual(self.backend._preview.snapshot.revision, results[0])
        thread, results, revision = self.start_revision_wait()
        family = self.backend._preview.families[0]
        font = self.path / "late-font.otf"
        font.write_bytes(b"font")
        self.backend._font_paths[family] = (None, time.monotonic())
        self.backend._fonts_resolved((self.backend._epoch, (family,)), {family: font})
        thread.join(1)
        self.assertEqual(results, [revision + 1])
        thread, results, revision = self.start_revision_wait()
        other = Mock()
        self.backend.attach(other)
        thread.join(1)
        self.assertEqual(results, [revision + 1])
        self.assertIsNone(self.backend._preview)
        thread, results, revision = self.start_revision_wait()
        self.backend.stop()
        thread.join(1)
        self.assertEqual(len(results), 1)
        self.assertEqual((results[0].code, results[0].status), ("disabled", 503))

    def test_server_stop_wakes_backend_wait_without_gui_dispatch(self):
        address = self.backend.server.address
        entered, errors = threading.Event(), []
        wait_revision = self.backend.wait_revision
        def wait(since, timeout):
            entered.set()
            return wait_revision(since, timeout)
        def request():
            connection = http.client.HTTPConnection(*address, timeout=2)
            try:
                connection.request("GET", f"/v1/subtitle?since={self.backend._revision}&wait=25",
                                   headers={"Authorization": "Bearer " + self.token})
                response = connection.getresponse()
                response.read()
                if response.status != 503:
                    errors.append(response.status)
            except (OSError, http.client.HTTPException):
                pass                       # shutdown may close the socket before its 503
            finally:
                connection.close()
        with patch.object(self.backend, "wait_revision", side_effect=wait):
            thread = threading.Thread(target=request)
            thread.start()
            self.addCleanup(thread.join, 2)
            self.assertTrue(entered.wait(1))
            started = time.monotonic()
            # Deliberately do not pump Qt: stop cannot depend on a GUI dispatch.
            self.backend.server.stop()
            thread.join(1)
            self.assertFalse(thread.is_alive())
            self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(errors, [])
        self.assertEqual(self.backend._pending, set())

    def test_tablet_ops_never_start_the_preview_themselves(self):
        # The session's debounce keeps the preview thread away from an edit still in progress on the GUI
        # thread; a tablet op that started the preview directly crashed the program (2026-11-10).
        with patch.object(self.session, "_start_preview") as start:
            self.assertEqual(self.op("edit_text", {"gid": "g1", "lane": "translation", "text": "改"}, "flush")[0], 200)
            self.assertEqual(self.op("undo")[0], 200)
            self.assertEqual(self.op("redo")[0], 200)
            start.assert_not_called()

    def test_edit_and_retry_and_undo_redo(self):
        original = self.cn.text
        self.assertEqual(self.op("edit_text", {"gid": "g1", "lane": "translation", "text": "修改"}, "edit")[0], 200)
        self.assertEqual(self.cn.text, "修改")
        count = len(self.session.editor.history.done)
        self.assertEqual(self.op("edit_text", {"gid": "g1", "lane": "translation", "text": "不应覆盖"}, "edit")[0], 200)
        self.assertEqual(len(self.session.editor.history.done), count)
        self.assertEqual(self.op("undo")[0], 200)
        self.assertEqual(self.doc.members[self.cn.id].text, original)
        self.assertEqual(self.op("redo")[0], 200)
        self.assertEqual(self.doc.members[self.cn.id].text, "修改")

    def test_confirm_hide_merge_split_and_boundaries_equal_editor(self):
        for op, args in [("confirm", {"gid": "g1"}), ("hide_group", {"gid": "g1"}),
                         ("merge", {"gid": "g1"}), ("merge_previous", {"gid": "g2"}),
                         ("split", {"gid": "g1", "jp_at": 3, "cn_at": 2}),
                         *[(name, {"gid": gid}) for name, gid in (("head_to_prev", "g2"), ("tail_to_next", "g1"),
                                                               ("take_from_prev", "g2"), ("take_from_next", "g1"))]]:
            with self.subTest(op=op):
                before = self.snapshot()
                count = len(self.session.editor.history.done)
                status, data = self.op(op, args)
                self.assertEqual(status, 200, data)
                self.assertEqual(len(self.session.editor.history.done), count + 1)
                if op == "confirm":
                    self.assertEqual(self.window.current_gid, "g1")
                    self.assertEqual(self.doc.group("g1").state, "confirmed")
                self.op("undo")
                self.assertEqual(self.snapshot(), before)

    def test_restore_hidden_filler(self):
        cid = self.session.editor.hide_range(self.jp.id, 0, 1)
        before = self.jp.text
        status, data = self.http("GET", "/v1/groups/g1")
        self.assertEqual(status, 200)
        self.assertEqual(data["hidden_fillers"][0]["id"], cid)
        self.assertEqual(self.op("restore_filler", {"gid": "g1", "id": cid})[0], 200)
        self.op("undo")
        self.assertEqual(self.doc.members[self.jp.id].text, before)

    def test_reading_typed_scopes_and_no_ruby(self):
        for scope in ("only-here", "episode", "project"):
            with self.subTest(scope=scope):
                before = len(self.session.editor.history.done)
                status, result = self.op("set_reading", {"member": self.jp.id, "a": 0, "b": 1,
                                                        "reading": "watashi", "typed": True, "scope": scope})
                self.assertEqual(status, 200, result)
                self.assertEqual(len(self.session.editor.history.done), before + 1)
                self.assertTrue(any(a.text == "わたし" for a in self.doc.annotations_of(self.jp.id)))
                self.op("undo")
        status, result = self.http("GET", f"/v1/readings/candidates?member={self.jp.id}&a=0&b=1")
        self.assertEqual(status, 200, result)
        self.assertIn("わたし", result["candidates"])
        self.assertEqual(self.op("no_ruby", {"member": self.jp.id, "a": 0, "b": 1})[0], 200)

    def test_set_reading_selects_member_group_and_receipt_when_pc_selected_elsewhere(self):
        before = self.snapshot()
        count = len(self.session.editor.history.done)
        self.assertEqual(self.window.current_gid, "g1")
        status, result = self.op("set_reading", {"member": self.jp2.id, "a": 0, "b": 1,
                                                "reading": "かれ", "scope": "only-here"}, "other-reading")
        self.assertEqual(status, 200, result)
        self.assertEqual(result["select"], "g2")
        self.assertEqual(self.window.current_gid, "g2")
        self.assertTrue(any(a.base == "他" and a.text == "かれ" and a.status != "hidden"
                            for a in self.doc.annotations_of(self.jp2.id)))
        self.assertEqual(len(self.session.editor.history.done), count + 1)
        saved = load_document(self.episode.dir / "document.json")
        receipt = next(value for key, value in saved.extra["tablet_ops"].items() if key.endswith(":other-reading"))
        self.assertEqual(receipt["select"], "g2")
        # An ambiguous retry returns the same durable selection without a second edit.
        self.window.select_group("g1")
        self.assertEqual(self.op("set_reading", {"member": self.jp2.id, "a": 0, "b": 1,
                                                "reading": "かれ"}, "other-reading"), (200, result))
        self.assertEqual(len(self.session.editor.history.done), count + 1)
        self.window.undo()
        self.assertEqual(self.snapshot(), before)

    def test_no_ruby_selects_member_group_and_undo_restores_annotation(self):
        before = self.snapshot()
        count = len(self.session.editor.history.done)
        annotation = next(a for a in self.doc.annotations_of(self.jp2.id) if a.base == "他")
        self.assertNotEqual(annotation.status, "hidden")
        self.assertEqual(self.window.current_gid, "g1")
        status, result = self.op("no_ruby", {"member": self.jp2.id, "a": 0, "b": 1}, "other-hide")
        self.assertEqual(status, 200, result)
        self.assertEqual(result["select"], "g2")
        self.assertEqual(self.window.current_gid, "g2")
        self.assertEqual(self.doc.annotations[annotation.id].status, "hidden")
        self.assertEqual(len(self.session.editor.history.done), count + 1)
        saved = load_document(self.episode.dir / "document.json")
        receipt = next(value for key, value in saved.extra["tablet_ops"].items() if key.endswith(":other-hide"))
        self.assertEqual(receipt["select"], "g2")
        self.window.undo()
        self.assertEqual(self.snapshot(), before)

    def test_reading_ops_reject_mismatched_group_before_selecting_or_editing(self):
        self.window.select_group("g2")
        for operation in ("set_reading", "no_ruby"):
            with self.subTest(operation=operation):
                before = self.snapshot()
                count = len(self.session.editor.history.done)
                status, result = self.op(operation, {"gid": "g1", "member": self.jp2.id,
                                                     "a": 0, "b": 1, "reading": "かれ"})
                self.assertEqual(status, 409, result)
                self.assertEqual(result["error"]["code"], "invalid_operation")
                self.assertEqual(self.window.current_gid, "g2")
                self.assertEqual(len(self.session.editor.history.done), count)
                self.assertEqual(self.snapshot(), before)

    def test_memo_note_without_category_or_text(self):
        memos = [{"client_memo_id": "plain", "created": "2026-11-04", "gid": "g1", "category": "",
                  "text": " 只有文字 ", "shown_text": "", "t_ms": 0},
                 {"client_memo_id": "tag", "created": "2026-11-04", "gid": "g1", "category": "拆合",
                  "text": "", "shown_text": "", "t_ms": 0}]
        status, result = self.http("POST", "/v1/memos", {"memos": memos})
        self.assertEqual((status, result["accepted"]), (200, ["plain", "tag"]))
        self.assertEqual(self.doc.group("g1").extra["mark_note"], "[平板] 只有文字｜[平板 拆合]")

    def test_memos_durable_batch_duplicate_undo_and_resolution(self):
        memos = [{"client_memo_id": str(n), "created": "2026-11-04", "gid": gid,
                  "category": "读音", "text": "核对", "shown_text": "原样", "t_ms": t}
                 for n, gid, t in ((1, "g1", 999999), (2, None, 4200), (3, "deleted", 0))]
        before = self.snapshot()
        count = len(self.session.editor.history.done)
        status, result = self.http("POST", "/v1/memos", {"memos": memos + [memos[0]]})
        self.assertEqual(status, 200, result)
        self.assertEqual(result["accepted"], ["1", "2", "3"])
        self.assertEqual(result["duplicates"], ["1"])
        self.assertEqual(len(self.session.editor.history.done), count + 1)
        self.assertIn("@0:04 [平板 读音] 核对", self.doc.group("g2").extra["mark_note"])
        saved = load_document(self.episode.dir / "document.json")
        self.assertEqual(len(saved.extra["tablet_memos"]), 3)
        self.op("undo")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.http("POST", "/v1/memos", {"memos": memos})[1]["accepted"], [])
        # Simulate restart by loading the atomic document, including durable IDs.
        reloaded = load_document(self.episode.dir / "document.json")
        self.doc.extra = reloaded.extra
        self.assertEqual(self.http("POST", "/v1/memos", {"memos": memos})[1]["duplicates"], ["1", "2", "3"])

    def test_invalid_batch_rolls_back_and_save_failure_rolls_back(self):
        before = self.snapshot()
        with patch("subkit_app.tablet.save_document", side_effect=OSError("test failure")):
            self.assertEqual(self.op("edit_text", {"gid": "g1", "lane": "translation", "text": "失败"})[0], 500)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.op("split", {"gid": "g1", "jp_at": -1})[0], 409)

    def test_subtitle_exact_preview_and_smallest_font_hash(self):
        path = self.path / "preview.ass"
        ass = AssDocument.parse(self.template.serialize())
        from subkit.ass.document import Event
        ass.events.append(Event(start=100, end=300, style=ass.styles[0].name, text="text"))
        for style in ass.styles:
            style.set("Fontname", "test family")
        path.write_text(ass.serialize(), encoding="utf-8")
        small, large = self.path / "small.otf", self.path / "large.ttc"
        small.write_bytes(b"font")
        with large.open("wb") as stream:
            stream.truncate(162 * 1024 * 1024)
        self.library_returns([str(small)])
        with patch("subkit_app.tablet.installed_font_files", return_value={"test family": [large]}):
            self.backend._set_preview(path.read_text("utf-8"), ass, [{"member": self.jp.id, "group": "g1", "kind": "base"}])
            self.wait_fonts()
        status, data = self.http("GET", "/v1/subtitle")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["ass"], path.read_text("utf-8"))
        self.assertEqual(data["fonts"][0]["sha256"], hashlib.sha256(b"font").hexdigest())
        self.assertEqual(data["missing_fonts"], [])
        self.assertEqual(self.http("GET", f"/v1/subtitle?since={data['revision']}")[1]["unchanged"], True)

    def library_returns(self, paths):
        library = self.path / "fonts.json"
        library.write_text(json.dumps([{"path": p, "families": ["test family"]} for p in paths]), encoding="utf-8")
        self.window._font_library_index = Mock(return_value=Mock(path=library))

    def wait_fonts(self):
        # The font thread reads every installed font; with ~2,500 registered fonts that alone takes ~3.5 s.
        deadline = time.monotonic() + 20
        while (self.backend._font_thread is not None or self.backend._preparations or self.backend._candidate is not None) and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.005)
        self.app.processEvents()
        self.assertIsNone(self.backend._font_thread)

    def font_preview(self):
        ass = AssDocument.parse(self.template.serialize())
        from subkit.ass.document import Event
        ass.events.append(Event(start=100, end=300, style=ass.styles[0].name, text="text"))
        for style in ass.styles:
            style.set("Fontname", "test family")
        self.backend._set_preview(ass.serialize(), ass, [{"member": self.jp.id, "group": "g1", "kind": "base"}])

    def test_missing_font_is_reported_and_found_later_bumps_revision(self):
        self.library_returns([str(self.path / "not-there.otf")])
        with patch("subkit_app.tablet.installed_font_files", return_value={}):
            self.font_preview()
            self.wait_fonts()
        status, data = self.http("GET", "/v1/subtitle")
        self.assertEqual(status, 200, data)
        self.assertEqual((data["fonts"], data["missing_fonts"]), ([], ["test family"]))
        (self.path / "not-there.otf").write_bytes(b"late font")
        with patch("subkit_app.tablet.FONT_RETRY_S", 0), \
                patch("subkit_app.tablet.installed_font_files", return_value={}):
            self.http("GET", f"/v1/subtitle?since={data['revision'] - 1}")   # a full snapshot retries missing ones
            self.wait_fonts()
        _, again = self.http("GET", f"/v1/subtitle?since={data['revision']}")
        self.assertFalse(again.get("unchanged"), again)
        self.assertGreater(again["revision"], data["revision"])
        self.assertEqual(again["missing_fonts"], [])
        self.assertEqual(again["fonts"][0]["sha256"], hashlib.sha256(b"late font").hexdigest())

    def test_offline_network_font_drive_does_not_block_gui_thread(self):
        offline = Path("Z:/offline share/font.otf")
        self.library_returns([str(offline)])
        gate = threading.Event()
        self.addCleanup(gate.set)
        resolver = self.backend._font_resolver
        resolver.probe_timeout = 0.05
        resolver.remote = lambda path: str(path).startswith(("Z:", "z:"))
        beats = []
        timer = QTimer()
        timer.timeout.connect(lambda: beats.append(time.monotonic()))
        timer.start(10)
        self.addCleanup(timer.stop)
        with patch("subkit.remote.fonts.os.path.isdir", side_effect=lambda root: gate.wait(10)), \
                patch("subkit_app.tablet.installed_font_files", return_value={}):
            started = time.monotonic()
            self.font_preview()
            self.wait_fonts()
        self.assertLess(time.monotonic() - started, 2)
        self.assertTrue(beats)
        self.assertLess(max(b - a for a, b in zip([started] + beats, beats)), 0.5)
        status, data = self.http("GET", "/v1/subtitle")
        self.assertEqual((status, data["missing_fonts"]), (200, ["test family"]))

    def test_episode_list_survives_unreadable_episode(self):
        with patch.object(self.window._tablet_videos(), "status", side_effect=FileNotFoundError("episode.json")):
            status, data = self.http("GET", "/v1/episodes")
        self.assertEqual(status, 200, data)
        self.assertTrue(data["episodes"])
        self.assertTrue(all(e["preview_video"] == {"status": "none"} for e in data["episodes"]))

    def test_queued_timeout_and_stop_cancel_without_execution(self):
        results = []
        def call():
            try:
                self.backend.call("ops", {"op": "confirm", "args": {"gid": "g1"},
                                           "device_id": "test", "client_op_id": "late"}, timeout=.03)
            except Exception as exc:
                results.append(exc)
        thread = threading.Thread(target=call)
        thread.start()
        thread.join(1)
        self.app.processEvents()
        self.assertIsInstance(results[0], TimeoutError)
        self.assertNotEqual(self.doc.group("g1").state, "confirmed")
        self.backend.stop()
        self.assertFalse(any(t.name.startswith("tablet-") for t in threading.enumerate()))

    def test_dialog_off_and_owner_close(self):
        dialog = TabletDialog(self.backend, self.settings, self.window)
        self.addCleanup(dialog.deleteLater)
        dialog.enabled.setChecked(False)
        self.assertIsNone(self.backend.server)
        self.assertFalse(self.settings.contains("tablet/enabled"))
        self.backend.start(0, "127.0.0.1")
        self.assertEqual(self.http("POST", "/v1/episodes/missing/open", {})[1]["error"]["code"], "invalid_operation")
        self.session.dirty = False
        self.window.close()
        self.assertIsNone(self.backend.server)

    def wait_video(self, videos):
        deadline = time.monotonic() + 3
        while videos.job is not None and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.005)
        self.assertIsNone(videos.job)
        self.assertEqual(videos.widgets, [])

    def video_episode(self):
        episode = self.real_project.episode(self.real_project.episode_ids()[0])
        source = self.path / "source.mkv"
        source.write_bytes(b"read-only test video")
        episode.set_video(source, audio_track=2)
        episode.save()
        return episode, source

    def test_preview_video_http_background_progress_ready_stale_and_video(self):
        from dataclasses import asdict
        from types import SimpleNamespace
        from subkit.remote.preview_video import PreviewVideoOptions
        from subkit_app import tablet_video
        episode, source = self.video_episode()
        videos = self.window._tablet_videos()
        threads = []
        release = threading.Event()
        self.addCleanup(release.set)
        def generate(src, cache, eid, options, *, progress, runner):
            threads.append(threading.get_ident())
            self.assertEqual(options, PreviewVideoOptions("cpu", "720p", 2))
            progress(.42)
            while not release.wait(.005):
                runner.check_cancelled()
            folder = cache / "tablet"
            folder.mkdir(exist_ok=True)
            output, sidecar = folder / f"{eid}.mp4", folder / f"{eid}.json"
            output.write_bytes(b"verified MP4 test double")
            stat, out = src.stat(), output.stat()
            sidecar.write_text(json.dumps({"source_size": stat.st_size, "source_mtime_ns": stat.st_mtime_ns,
                                          "output_size": out.st_size, "output_mtime_ns": out.st_mtime_ns,
                                          "options": asdict(options), "verification": {"ok": True}}), encoding="utf-8")
            return SimpleNamespace(path=output, actual_size=out.st_size, elapsed_seconds=.1, encoder="libx264")
        with patch.object(tablet_video, "generate_preview", side_effect=generate):
            status, data = self.http("POST", f"/v1/episodes/{episode.id}/preview-video", {"mode": "cpu", "size": "720p"})
            self.assertEqual(status, 202, data)
            self.assertEqual(self.http("GET", "/v1/episodes")[1]["episodes"][0]["preview_video"]["status"], "generating")
            self.assertEqual(self.http("GET", f"/v1/episodes/{episode.id}/video")[0], 409)
            release.set()
            self.wait_video(videos)
        self.assertNotEqual(threads[0], threading.get_ident())
        self.assertEqual(self.http("GET", "/v1/episodes")[1]["episodes"][0]["preview_video"]["status"], "ready")
        self.assertEqual(self.http("GET", f"/v1/episodes/{episode.id}/video"), (200, b"verified MP4 test double"))
        self.assertIn("MiB", videos.report)
        source.write_bytes(b"changed source copy")
        self.assertEqual(self.http("GET", "/v1/episodes")[1]["episodes"][0]["preview_video"]["status"], "stale")
        self.assertEqual(self.http("GET", f"/v1/episodes/{episode.id}/video")[0], 409)

    def test_preview_video_cancel_failure_and_invalid_options(self):
        from subkit_app import tablet_video
        episode, source = self.video_episode()
        videos = self.window._tablet_videos()
        def generate(*args, progress, runner):
            while True:
                runner.check_cancelled()
                time.sleep(.005)
        with patch.object(tablet_video, "generate_preview", side_effect=generate):
            videos.start([episode.id])
            job = videos.job
            videos.cancel()
            self.wait_video(videos)
            self.assertTrue(job.finished.is_set())
            self.assertTrue(job.cancelled)
            self.assertIn("已取消", videos.report)
        with patch.object(tablet_video, "generate_preview", side_effect=ValueError("alignment failed")):
            videos.start([episode.id])
            self.wait_video(videos)
        self.assertIn("alignment failed", videos.report)
        self.assertEqual(self.http("POST", f"/v1/episodes/{episode.id}/preview-video", {"mode": "invalid"})[0], 409)
        self.assertEqual(self.http("POST", f"/v1/episodes/{episode.id}/preview-video", {"audio_track": 0})[0], 409)
        self.assertIsNone(videos.job)

    def test_season_job_serial_audio_tracks_and_close_cancels(self):
        from types import SimpleNamespace
        from subkit_app import tablet_video
        first, source = self.video_episode()
        second = self.real_project.add_episode("E02")
        second.set_video(source, audio_track=1)
        second.save()
        self.project.data["episodes"] = self.real_project.data["episodes"]
        videos = self.window._tablet_videos()
        calls = []
        def generate(src, cache, eid, options, *, progress, runner):
            calls.append((eid, options.audio_track))
            progress(1)
            return SimpleNamespace(path=cache / f"{eid}.mp4", actual_size=100, elapsed_seconds=.1, encoder="test")
        with patch.object(tablet_video, "generate_preview", side_effect=generate):
            videos.start([first.id, second.id])
            self.wait_video(videos)
        self.assertEqual(calls, [(first.id, 2), (second.id, 1)])
        def pending(*args, progress, runner):
            while True:
                runner.check_cancelled()
                time.sleep(.005)
        with patch.object(tablet_video, "generate_preview", side_effect=pending):
            videos.start([first.id])
            job = videos.job
            self.assertEqual(self.http("POST", f"/v1/episodes/{first.id}/preview-video", {})[0], 409)
            self.window.close()
        self.assertTrue(job.finished.is_set())
        self.assertIsNone(videos.job)
        self.assertEqual(videos.widgets, [])
        self.assertIsNone(self.backend.server)

    def test_open_episode_commits_and_saves_before_switch_without_prompt(self):
        from subkit_app.session import EpisodeSession
        target = self.real_project.add_episode("E02")
        target.document = deepcopy(self.doc)
        target.save()
        from subkit_app.views.group_editor import LineEdit
        edit = next(e for e in self.window.editor.findChildren(LineEdit) if e.toPlainText() == self.cn.text)
        edit.setPlainText("正在输入的修改")
        self.window.project = self.real_project
        self.window.ep_box.addItems(["E01", "E02"])
        self.session.dirty = True
        with patch.object(self.window, "_ask_save", side_effect=AssertionError("remote save prompt")), \
                patch.object(self.window, "_load_media"), \
                patch.object(EpisodeSession, "request_preview"):
            status, data = self.http("POST", "/v1/episodes/E02/open", {})
        self.assertEqual(status, 200, data)
        self.assertEqual(self.window.session.episode.id, "E02")
        self.assertTrue(self.session._closed)
        self.assertEqual(load_document(self.episode.dir / "document.json").members[self.cn.id].text, "正在输入的修改")
        self.assertIs(self.backend._session, self.window.session)
        self.window.session.close()

    def test_open_episode_save_failure_keeps_current_session(self):
        self.session.dirty = True
        with patch.object(self.session, "save", side_effect=OSError("disk full")):
            status, data = self.http("POST", "/v1/episodes/S01E001/open", {})
        self.assertEqual(status, 500, data)
        self.assertIs(self.window.session, self.session)
        self.assertFalse(self.session._closed)

    def test_preview_options_dialog_and_menu_remember_local_settings(self):
        from subkit_app.views.tablet_dialog import PreviewVideoDialog
        from PySide6.QtWidgets import QDialog
        self.settings.setValue("tablet/video_mode", "cpu")
        self.settings.setValue("tablet/video_size", "720p")
        dialog = PreviewVideoDialog(self.settings, self.window)
        dialog.season.setChecked(True)
        self.assertEqual(dialog.help_anchor, "tablet")
        self.assertEqual(dialog.values(), {"mode": "cpu", "size": "720p"})
        dialog.mode.setCurrentIndex(1)
        videos = self.window._tablet_videos()
        with patch("subkit_app.views.tablet_dialog.PreviewVideoDialog", return_value=dialog), \
                patch.object(dialog, "exec", return_value=QDialog.DialogCode.Accepted), \
                patch.object(videos, "start") as start:
            self.window._tablet_preview_video()
        start.assert_called_once_with(self.project.episode_ids(), {"mode": "nvenc", "size": "720p"})
        self.assertEqual(self.settings.value("tablet/video_mode"), "nvenc")

    def test_geometry_uses_watch_job_off_gui_thread_and_closes_index(self):
        from subkit.ass.document import Event
        from subkit.core.layout_index import LineGeom, Rect
        ass = deepcopy(self.template)
        ass.events = [Event(start=100, end=300, style=ass.styles[0].name, text="私")]
        self.backend._set_preview(ass.serialize(), ass, [{"member": self.jp.id, "group": "g1", "kind": "base"}])
        self.wait_fonts()
        self.backend._geometry_serial = 2 ** 31 - 1
        threads = []
        geometry = LineGeom(0, self.jp.id, "g1", "base", 0, Rect(1, 2, 3, 4), [Rect(1, 2, 3, 4)])
        index = Mock()
        index.geometry.side_effect = lambda indices: (threads.append(threading.get_ident()) or [geometry])
        index.precise_geometry.return_value = [geometry]
        with patch("subkit_app.watch.LayoutIndex", return_value=index):
            status, data = self.http("GET", "/v1/geometry?t=1000&span=0")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["events"][0]["characters"], [{"index": 0, "box": [1, 2, 3, 4]}])
        self.assertNotEqual(threads[0], threading.get_ident())
        index.close.assert_called_once()
        with patch("subkit_app.watch.LayoutIndex", return_value=index):
            self.assertEqual(self.http("GET", "/v1/geometry?t=1100&span=0"), (200, data))   # same lines: cached
            self.assertEqual(len(threads), 1)
            self.backend._set_preview(ass.serialize(), ass, [{"member": self.jp.id, "group": "g1", "kind": "base"}])
            self.wait_fonts()
            status, fresh = self.http("GET", "/v1/geometry?t=1100&span=0")
        self.assertEqual((status, len(threads)), (200, 1))
        self.assertGreater(fresh["revision"], data["revision"])

    def test_previous_revision_served_and_older_preparation_cannot_replace_newer(self):
        self.font_preview()
        self.wait_fonts()
        original = self.backend._preview.snapshot
        jobs = []
        with patch("subkit_app.tablet.pool.start", side_effect=jobs.append):
            self.backend._set_preview("older", self.template, [])
            self.backend._set_preview("newer", self.template, [])
        self.assertIs(self.backend._execute("subtitle", {"since": -1}), original)
        # Force completion in reverse order, including a worker already past cancellation.
        jobs[1].run()
        self.app.processEvents()
        self.assertEqual(self.backend._preview.snapshot.ass_text, "newer")
        jobs[0].cancelled = False
        jobs[0].run()
        self.app.processEvents()
        self.assertEqual(self.backend._preview.snapshot.ass_text, "newer")
        self.assertGreater(self.backend._preview.snapshot.revision, original.revision)

    def test_attach_discards_published_and_inflight_preview(self):
        self.font_preview()
        self.wait_fonts()
        jobs = []
        with patch("subkit_app.tablet.pool.start", side_effect=jobs.append):
            self.backend._set_preview("old session", self.template, [])
        other_session = Mock()
        self.backend.attach(other_session)
        other_session.request_preview.assert_called_once()
        jobs[0].cancelled = False
        jobs[0].run()
        self.app.processEvents()
        self.assertIsNone(self.backend._preview)
        with self.assertRaises(Exception) as raised:
            self.backend._execute("subtitle", {"since": -1})
        self.assertEqual(raised.exception.code, "preview_pending")

    def geometry_preview(self):
        from subkit.ass.document import Event
        ass = deepcopy(self.template)
        ass.events = [Event(start=100, end=300, text="one"), Event(start=400, end=600, text="two")]
        owners = [{"member": self.jp.id, "group": "g1", "kind": "base"},
                  {"member": self.jp2.id, "group": "g2", "kind": "base"}]
        self.backend._set_preview(ass.serialize(), ass, owners)
        self.wait_fonts()
        return ass, owners

    def test_geometry_window_populates_per_event_cache_and_reuses_unchanged_event(self):
        from subkit.core.layout_index import LineGeom, Rect
        ass, owners = self.geometry_preview()
        index = Mock()
        geoms = [LineGeom(i, o["member"], o["group"], "base", 0, Rect(1, 2, 3, 4), [])
                 for i, o in enumerate(owners)]
        index.geometry.side_effect = lambda indices: [geoms[i] for i in indices]
        index.precise_geometry.side_effect = index.geometry.side_effect
        with patch("subkit_app.watch.LayoutIndex", return_value=index):
            self.assertEqual(len(self.http("GET", "/v1/geometry?t=1000&span=5000")[1]["events"]), 2)
        with patch("subkit_app.tablet.pool.start", side_effect=AssertionError("cache hit started a job")):
            self.assertEqual(len(self.http("GET", "/v1/geometry?t=1500&span=0")[1]["events"]), 1)
        ass.events[1].text = "changed"
        ass.events[0].start += 10  # Timing alone does not invalidate layout.
        self.backend._set_preview(ass.serialize(), ass, owners)
        self.wait_fonts()
        with patch("subkit_app.tablet.pool.start", side_effect=AssertionError("unchanged event started a job")):
            data = self.http("GET", "/v1/geometry?t=1500&span=0")[1]
        self.assertEqual(data["revision"], self.backend._preview.snapshot.revision)
        self.assertEqual(len(data["events"]), 1)
        self.assertNotEqual(self.backend._preview.keys[1], next(reversed(self.backend._geometry_cache)))

    def test_geometry_span_is_clamped_to_sixty_seconds(self):
        ass, owners = self.geometry_preview()
        ass.events[1].start, ass.events[1].end = 6201, 6300
        self.backend._set_preview(ass.serialize(), ass, owners)
        self.wait_fonts()
        jobs = []
        with patch("subkit_app.tablet.pool.start", side_effect=jobs.append):
            from subkit_app.tablet import _Request
            request = _Request("geometry", {"t_ms": 1000, "span_ms": 999999}, time.monotonic() + 1)
            self.backend._geometry(request)
        self.assertEqual(jobs[0].indices, [0])
        jobs[0].cancel()
        jobs[0].run()

    def test_geometry_overlapping_requests_share_job_and_cache_survives_timeout(self):
        from subkit_app.tablet import _Request
        from subkit.core.layout_index import LineGeom, Rect
        ass, owners = self.geometry_preview()
        first = _Request("geometry", {"t_ms": 1000, "span_ms": 5000}, time.monotonic() + 1)
        second = _Request("geometry", {"t_ms": 1500, "span_ms": 0}, time.monotonic() + 1)
        jobs = []
        with patch("subkit_app.tablet.pool.start", side_effect=jobs.append):
            self.backend._geometry(first)
            self.backend._geometry(second)
        self.assertEqual(len(jobs), 1)
        first.done.set()  # HTTP timed out while the worker was still calculating.
        geometry = {i: LineGeom(i, o["member"], o["group"], "base", 0, Rect(1, 2, 3, 4), [])
                    for i, o in enumerate(owners)}
        jobs[0].finished.set()  # The pool is doubled, no native worker owns this job.
        self.backend._geometry_done(jobs[0].serial, geometry, {})
        self.assertTrue(second.done.is_set())
        with patch("subkit_app.tablet.pool.start", side_effect=AssertionError("timeout lost the cache")):
            self.assertEqual(len(self.http("GET", "/v1/geometry?t=4500&span=0")[1]["events"]), 1)

    def test_failed_geometry_job_answers_but_is_measured_again(self):
        from subkit_app.tablet import _Request
        from subkit.core.layout_index import LineGeom, Rect
        ass, owners = self.geometry_preview()
        request = _Request("geometry", {"t_ms": 1000, "span_ms": 5000}, time.monotonic() + 1)
        jobs = []
        with patch("subkit_app.tablet.pool.start", side_effect=jobs.append):
            self.backend._geometry(request)
            jobs[0].finished.set()
            self.backend._geometry_done(jobs[0].serial, {}, {})   # what GeometryJob emits after an exception
            self.assertTrue(request.done.is_set())
            self.assertEqual(request.result["events"], [])
            self.assertEqual(self.backend._geometry_cache, {})
            retry = _Request("geometry", {"t_ms": 1000, "span_ms": 5000}, time.monotonic() + 1)
            self.backend._geometry(retry)
        self.assertEqual(len(jobs), 2)
        geometry = {i: LineGeom(i, o["member"], o["group"], "base", 0, Rect(1, 2, 3, 4), [])
                    for i, o in enumerate(owners)}
        jobs[1].finished.set()
        self.backend._geometry_done(jobs[1].serial, geometry, {})
        self.assertEqual(len(retry.result["events"]), 2)

    def test_geometry_cache_key_tracks_styles_owners_and_script_settings(self):
        ass, owners = self.geometry_preview()
        original = self.backend._preview.keys[0]
        ass.styles[0].set("Fontsize", 99)
        self.backend._set_preview(ass.serialize(), ass, owners)
        self.wait_fonts()
        styled = self.backend._preview.keys[0]
        self.assertNotEqual(styled, original)
        owners[0]["member"] = "another member"
        self.backend._set_preview(ass.serialize(), ass, owners)
        self.wait_fonts()
        owned = self.backend._preview.keys[0]
        self.assertNotEqual(owned, styled)
        ass.script_info.append(("LayoutResY", "720"))
        self.backend._set_preview(ass.serialize(), ass, owners)
        self.wait_fonts()
        self.assertNotEqual(self.backend._preview.keys[0], owned)

    def test_preparation_preserves_preview_text_and_reuses_font_runs(self):
        ass, owners = self.geometry_preview()
        path = self.path / "exact-preview.ass"
        ass.save(path)
        with patch("subkit_app.tablet.font_runs", side_effect=AssertionError("unchanged event rescanned fonts")):
            self.backend._set_preview(None, ass, owners)
            self.wait_fonts()
        self.assertEqual(self.backend._preview.snapshot.ass_text, path.read_text(encoding="utf-8-sig"))

    def test_stop_restart_keeps_published_preview_usable_for_new_geometry(self):
        from subkit.core.layout_index import LineGeom, Rect
        ass, owners = self.geometry_preview()
        preview = self.backend._preview
        self.backend.stop()
        self.backend.start(0, "127.0.0.1")
        self.assertIs(self.backend._preview, preview)
        geometry = LineGeom(0, self.jp.id, "g1", "base", 0, Rect(1, 2, 3, 4), [])
        index = Mock()
        index.geometry.return_value = index.precise_geometry.return_value = [geometry]
        with patch("subkit_app.watch.LayoutIndex", return_value=index):
            status, data = self.http("GET", "/v1/geometry?t=1500&span=0")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["events"][0]["member"], self.jp.id)


if __name__ == "__main__":
    unittest.main()
