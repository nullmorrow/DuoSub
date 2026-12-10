"""GUI-owned tablet adapter. HTTP workers only receive detached values."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import threading
import time

from PySide6.QtCore import QObject, QRunnable, QThread, Qt, Signal, Slot
from PySide6.QtWidgets import QApplication

from subkit.ass.document import AssDocument
from subkit.core.editor_text import editing_text
from subkit.core.fontcheck import FontLibrary, installed_font_files, font_runs
from subkit.core.readings import visible_map, anchor_positions
from subkit.model.serialize import save_document, read_json
from subkit.remote.fonts import FontCache, FontResolver, RETRY_S as FONT_RETRY_S
from subkit.remote.protocol import FontFile, ProtocolError, SubtitleSnapshot
from subkit.remote.server import TabletServer

from . import pool
from .watch import GeometryJob


@dataclass(eq=False)
class _Request:
    action: str
    params: dict
    deadline: float
    done: threading.Event = field(default_factory=threading.Event)
    result: object = None
    error: Exception | None = None
    started: bool = False


@dataclass(eq=False)
class _Preview:
    text: str
    ass: object
    owners: tuple
    families: tuple
    keys: tuple
    snapshot: SubtitleSnapshot | None = None
    json_owners: dict = field(default_factory=dict)
    epoch: int = 0
    font_runs: dict = field(default_factory=dict)


class _PreviewSignals(QObject):
    done = Signal(object, object)


class _PreviewJob(QRunnable):
    def __init__(self, serial, text, ass, owners, previous=None):
        super().__init__()
        self.setAutoDelete(False)
        self.serial, self.text, self.ass, self.owners = serial, text, ass, owners
        self.previous = previous
        self.signals = _PreviewSignals()
        self.finished = threading.Event()
        self.cancelled = False

    def cancel(self):
        self.cancelled = True

    def run(self):
        preview = None
        try:
            if self.cancelled:
                return
            # The emitted document is shared with the desktop preview and its background jobs. The C pickler
            # borrows references while it walks containers, so pickling an object another thread may touch can
            # corrupt memory. Serialising is plain Python; parsing the text back gives a document nobody else
            # holds, built from the same text the tablet parses. (The next export may replace the file on disk,
            # so the text comes from the document, not from its path.)
            source = self.ass.serialize()
            ass = AssDocument.parse(source)
            if len(ass.events) != len(self.ass.events):     # owners are matched to events by position
                ass = deepcopy(self.ass)
            owners = [dict(owner) for owner in self.owners]
            text = self.text if self.text is not None else source.replace('\r\n', '\n')
            # LayoutIndex probes each event independently. Include all script/style state
            # (including named resets), but exclude timing, which probes do not use.
            context = json.dumps([ass.script_info, ass.style_format, [s.values for s in ass.styles],
                                  ass.event_format], sort_keys=True, ensure_ascii=False)
            old_runs = self.previous.font_runs if self.previous is not None else {}
            runs, families = {}, set()
            for event in ass.events:
                if self.cancelled:
                    return
                if event.kind != "Dialogue":
                    continue
                key = (context, event.style, event.text)
                found = old_runs.get(key)
                if found is None:
                    found = tuple({family for family, run in font_runs(event, ass) if family and run})
                runs[key] = found
                families.update(found)
            keys = []
            for event, owner in zip(ass.events, owners):
                fields = {k: v for k, v in vars(event).items() if k not in ("start", "end")}
                keys.append((context, json.dumps([fields, owner], sort_keys=True, ensure_ascii=False)))
            preview = _Preview(text, ass, tuple(owners), tuple(sorted(families)), tuple(keys),
                               json_owners={str(i): o for i, o in enumerate(owners)}, font_runs=runs)
        finally:
            self.finished.set()
            self.signals.done.emit(self.serial, preview)


class TabletBackend(QObject):
    requested = Signal(object)
    changed = Signal()
    fontsResolved = Signal(object, object)   # (families asked, {family: Path | None}), from the font thread
    GEOMETRY_CACHE = 8192

    def __init__(self, window, *, pairing=None):
        super().__init__(window)
        self.window = window
        self.pairing = pairing
        self.server = None
        self._lock = threading.Lock()
        self._revision_changed = threading.Condition(self._lock)
        self._revision_wake_serial = 0
        self._pending = set()
        self._enabled = False
        self._session = None
        self._preview = None
        self._revision = 0
        self._jobs = {}
        self._geometry_serial = 0
        self._geometry_cache = {}          # layout key -> JSON geometry, without the event index
        self._geometry_inflight = set()
        self._geometry_waiters = []
        self._prepare_serial = 0
        self._preparations = {}
        self._candidate = None
        self._epoch = 0
        # Font files are resolved off the GUI thread: library entries may sit on an offline network drive.
        self._font_resolver = FontResolver()
        self._font_paths = {}              # family -> (Path | None, resolved at, monotonic)
        self._font_thread = None
        self._preview_families = ()
        self.requested.connect(self._dispatch, Qt.ConnectionType.QueuedConnection)
        self.fontsResolved.connect(self._fonts_resolved, Qt.ConnectionType.QueuedConnection)
        QApplication.instance().aboutToQuit.connect(self.stop)
        self.attach(window.session)

    def attach(self, session):
        project = self.window.project.root if self.window.project else None
        if session is self._session and project == getattr(self, "_font_project", None):
            return
        if self._session is not None:
            self._session.previewReady.disconnect(self._preview_ready)
        self._epoch += 1
        self._prepare_serial += 1
        for job in self._preparations.values():
            job.cancel()
        self._candidate = self._preview = None
        self._preview_families = ()
        self._geometry_cache.clear()
        for job, _preview, _indices in self._jobs.values():
            job.cancel()
        # A cancelled job never reports back; forget the finished ones so their documents can be freed.
        self._jobs = {serial: entry for serial, entry in self._jobs.items() if not entry[0].finished.is_set()}
        self._geometry_inflight.clear()
        for request, _preview, _indices in self._geometry_waiters:
            request.error = ProtocolError("preview_pending", "Preview is being prepared", 409)
            self._complete(request)
        self._geometry_waiters.clear()
        if project != getattr(self, "_font_project", None):
            self._font_paths.clear()
        self._font_project = project
        self._session = session
        with self._revision_changed:
            self._revision += 1
            self._revision_changed.notify_all()
        if session is not None:
            session.previewReady.connect(self._preview_ready)
            session.request_preview()

    @Slot(str, object, object)
    def _preview_ready(self, path, ass, report):
        if self.sender() is not self.window.session:
            return
        self._set_preview(None, ass, report.owners)

    def _set_preview(self, text, ass, owners):
        self._prepare_serial += 1
        self._candidate = None
        for job in self._preparations.values():
            job.cancel()
        serial = self._prepare_serial
        job = _PreviewJob(serial, text, ass, owners, self._preview)
        self._preparations[serial] = job
        job.signals.done.connect(self._preview_prepared)
        pool.start(job)

    @Slot(object, object)
    def _preview_prepared(self, serial, preview):
        self._preparations.pop(serial, None)
        if serial != self._prepare_serial or preview is None:
            return
        preview.epoch = self._epoch
        self._candidate = preview
        self._preview_families = preview.families
        self._refresh_fonts()
        self._publish_ready()

    def _publish_ready(self):
        preview = self._candidate
        if preview is None or any(f not in self._font_paths for f in preview.families):
            return
        self._candidate = None
        with self._revision_changed:
            self._revision += 1
            preview.snapshot = self._snapshot(preview)
            self._preview = preview
            self._revision_changed.notify_all()
        self.changed.emit()

    def _snapshot(self, preview):
        fonts = tuple(FontFile((f,), self._font_paths[f][0]) for f in preview.families
                      if self._font_paths[f][0] is not None)
        missing = tuple(f for f in preview.families if self._font_paths[f][0] is None)
        owners = preview.json_owners
        return SubtitleSnapshot(self._revision, preview.text, preview.ass.playres, owners, fonts, missing)

    def _refresh_fonts(self):
        """Start one background resolution for families never resolved, or missing for a while."""
        if self._font_thread is not None:
            return
        now = time.monotonic()
        wanted = [family for family in self._preview_families if family not in self._font_paths
                  or (self._font_paths[family][0] is None and now - self._font_paths[family][1] >= FONT_RETRY_S)]
        if not wanted:
            return
        library = FontLibrary(self.window._font_library_index().path)
        project = self.window.project
        cache = FontCache(project.cache_dir / "tablet" / "fonts") if project is not None else None
        resolver, signal = self._font_resolver, self.fontsResolved
        epoch = self._epoch

        def run():
            try:
                result = resolver.resolve(wanted, installed_font_files(), library.lookup, cache)
            except Exception:
                result = {family: None for family in wanted}
            try:
                signal.emit((epoch, tuple(wanted)), result)
            except RuntimeError:            # backend already deleted with its window
                pass
        self._font_thread = threading.Thread(target=run, name="DuoSub tablet fonts", daemon=True)
        self._font_thread.start()

    @Slot(object, object)
    def _fonts_resolved(self, token, result):
        self._font_thread = None
        epoch, wanted = token
        if epoch != self._epoch:
            self._refresh_fonts()
            return
        now = time.monotonic()
        found_late = False
        for family in wanted:
            path = result.get(family)
            previous = self._font_paths.get(family)
            if path is not None and previous is not None and previous[0] is None:
                found_late = True
            self._font_paths[family] = (path, now)
        if found_late and self._preview is not None:
            with self._revision_changed:
                self._revision += 1         # clients already showing a fallback reload with the real font
                self._preview.snapshot = self._snapshot(self._preview)
                self._revision_changed.notify_all()
            self._geometry_cache.clear()
        self._publish_ready()
        self._refresh_fonts()
        self.changed.emit()

    def start(self, port=47321, host="0.0.0.0"):
        if self.server is not None:
            return self.server.address
        server = TabletServer(self, self.pairing, port=port, host=host)
        self._enabled = True
        try:
            address = server.start()
        except Exception:
            self._enabled = False
            raise
        self.server = server
        self.pairing = server.pairing
        self.changed.emit()
        return address

    @Slot()
    def stop(self):
        # Wake requests before joining HTTP workers. No socket wait depends on Qt.
        with self._lock:
            self._enabled = False
            self._revision_changed.notify_all()
            for request in self._pending:
                request.error = ProtocolError("disabled", "Tablet connections are disabled", 503)
                request.done.set()
            self._pending.clear()
        for job, _preview, _indices in self._jobs.values():
            job.cancel()
        for job, _preview, _indices in self._jobs.values():
            job.finished.wait(2)
        self._jobs.clear()
        self._geometry_waiters.clear()
        self._geometry_inflight.clear()
        self._prepare_serial += 1
        self._candidate = None
        for job in self._preparations.values():
            job.cancel()
        for job in self._preparations.values():
            job.finished.wait(2)
        self._preparations.clear()
        server, self.server = self.server, None
        if server is not None:
            server.stop()
        self.changed.emit()

    def wait_revision(self, since, timeout):
        """Wait on published state only; HTTP workers never dispatch Qt work here."""
        with self._revision_changed:
            wake_serial = self._revision_wake_serial
            self._revision_changed.wait_for(
                lambda: self._revision != since or not self._enabled
                or self._revision_wake_serial != wake_serial, timeout)
            if not self._enabled:
                raise ProtocolError("disabled", "Tablet connections are disabled", 503)
            return self._revision

    def wake_revision_waiters(self):
        with self._revision_changed:
            self._revision_wake_serial += 1
            self._revision_changed.notify_all()

    def call(self, action, params, *, timeout):
        if QThread.currentThread() is self.thread():
            raise RuntimeError("HTTP Backend.call must run outside the GUI thread")
        if action == "diagnostics":
            # Only validated, detached HTTP strings reach this path. No session attach,
            # GUI dispatch, preview request or copy of shared application objects.
            with self._lock:
                if not self._enabled:
                    raise ProtocolError("disabled", "Tablet connections are disabled", 503)
            return self._diagnostics(params)
        request = _Request(action, deepcopy(params), time.monotonic() + timeout)
        with self._lock:
            if not self._enabled:
                raise ProtocolError("disabled", "Tablet connections are disabled", 503)
            self._pending.add(request)
        self.requested.emit(request)
        if not request.done.wait(max(0, request.deadline - time.monotonic())):
            with self._lock:
                request.error = TimeoutError("GUI dispatch timed out")
                request.done.set()
                self._pending.discard(request)
            raise request.error
        if request.error is not None:
            raise request.error
        return request.result

    @staticmethod
    def _diagnostics(params):
        from .crash_log import log_dir
        folder = log_dir()
        folder.mkdir(parents=True, exist_ok=True)
        stem = "tablet-crash-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        device = params["device_name"].replace("\r", " ").replace("\n", " ")
        for record in params["records"]:
            suffix = 0
            while True:
                path = folder / (stem + (f"-{suffix}" if suffix else "") + ".txt")
                try:
                    stream = path.open("x", encoding="utf-8", newline="\n")
                    break
                except FileExistsError:
                    suffix += 1
            try:
                with stream:
                    stream.write(device + "\n" + record["created"] + "\n" + record["text"])
                    stream.flush()
                    os.fsync(stream.fileno())
            except BaseException:
                path.unlink(missing_ok=True)
                raise
        return {"ok": True}

    @Slot(object)
    def _dispatch(self, request):
        with self._lock:
            if request.done.is_set() or not self._enabled:
                return
            if time.monotonic() >= request.deadline:
                request.error = TimeoutError("GUI dispatch timed out")
                request.done.set()
                self._pending.discard(request)
                return
            request.started = True
        try:
            self.attach(self.window.session)
            if request.action == "geometry":
                self._geometry(request)
                return
            request.result = self._execute(request.action, request.params)
        except ProtocolError as exc:
            request.error = exc
        except (KeyError, ValueError, TypeError):
            request.error = ProtocolError("invalid_operation", "Invalid or unavailable operation", 409)
        except Exception:
            request.error = ProtocolError("internal_error", "Tablet operation failed", 500)
            log = getattr(QApplication.instance(), "_crash_log", None)
            if log is not None:              # the tablet only sees a generic message; details stay on the PC
                log.exception(*sys.exc_info(), where=f"tablet {request.action}")
        self._complete(request)

    def _complete(self, request):
        with self._lock:
            self._pending.discard(request)
            request.done.set()

    def _require_session(self):
        session = self.window.session
        if session is None or session._closed:
            raise ProtocolError("invalid_operation", "Open an episode on the PC first", 409)
        if self.window._episode_job is not None:
            raise ProtocolError("invalid_operation", "An episode job is running", 409)
        return session

    def _execute(self, action, params):
        w = self.window
        if action == "open_episode":
            if w._episode_job is not None:
                raise ProtocolError("invalid_operation", "An episode job is running", 409)
            ep = w._tablet_videos().episode(params["episode_id"])
            if ep.document is None:
                raise ProtocolError("invalid_operation", "Episode has no document", 409)
            self._commit_input()
            if w.session is not None:
                w.session.save()
            w._switch_episode(ep.id)
            if w.session is None or w.session.episode.id != ep.id:
                raise ProtocolError("invalid_operation", "Episode could not be opened", 409)
            self.attach(w.session)
            self.changed.emit()
            return self._result()
        if action == "preview_video":
            w._tablet_videos().start([params["episode_id"]], params["options"])
            return self._result()
        if action == "video":
            return w._tablet_videos().asset(params["episode_id"])
        if action == "state":
            return {"project_name": w.project.data.get("name", "") if w.project else "",
                    "episode_id": w.session.episode.id if w.session else None, "revision": self._revision}
        if action == "episodes":
            return {"episodes": [{"id": e["id"], "title": e.get("title", ""),
                                  "preview_video": self._video_status(e["id"])}
                                 for e in (w.project.data.get("episodes", []) if w.project else [])]}
        s = self._require_session()
        if action == "subtitle":
            if self._preview is None:
                raise ProtocolError("preview_pending", "Preview is being prepared", 409)
            self._refresh_fonts()
            return self._preview.snapshot
        if action == "group":
            g = s.doc.group(params["gid"])
            prev, nxt = s.editor.neighbours(g.id)
            return {"gid": g.id, "texts": {lane: "\n".join(editing_text(m) for m in s.doc.members_of(g, lane=lane)
                                                            if m.role != "comment")
                                           for lane in ("original", "translation")},
                    "members": [{"id": m.id, "lane": m.lane, "text": editing_text(m)} for m in s.doc.members_of(g)],
                    "hidden_fillers": [{"id": cid, "text": "".join(r.text for r in s.doc.comments[cid].runs)}
                                       for cid in g.comments if s.doc.comments[cid].kind in ("hidden_filler", "user_hidden")],
                    "flags": {"marked": "marked" in g.flags, "hidden": "hidden" in g.flags,
                              "confirmed": g.state == "confirmed"},
                    "neighbours": {"previous": prev.id if prev else None, "next": nxt.id if nxt else None},
                    "mark_note": g.extra.get("mark_note", "")}
        if action == "reading_candidates":
            mid, a, b, text = self._range(params)
            candidates = [c for ann in s.doc.annotations_of(mid) for c in ann.candidates
                          if anchor_positions(ann, visible_map(s.doc.members[mid])[1]) == (a, b)]
            candidates += [c for entry in w._engine().analyze(text) if (entry.start, entry.end) == (a, b)
                           for c in entry.alternatives]
            scope = deepcopy(w._reading_scope(mid, a, b))
            neighbours = {}
            for direction, edge, match in (("previous", "a", "b"), ("next", "b", "a")):
                span = next((span for span in scope["spans"] if span[match] == (a if direction == "previous" else b)), None)
                if span is not None:
                    x, y = (span[edge], b) if direction == "previous" else (a, span[edge])
                    neighbours[direction] = {"a": x, "b": y,
                                             "candidates": w._merged_reading_candidates(mid, text, x, y)}
            return {"a": a, "b": b, "candidates": w._reading_candidates(mid, (a, b), candidates),
                    "scope": scope, "ranges": neighbours}
        if action in ("ops", "memos"):
            self._commit_input()
            return self._memos(params) if action == "memos" else self._ops(params)
        raise ProtocolError("not_found", "Unknown backend action", 404)

    def _video_status(self, eid):
        # One unreadable episode folder must not hide the whole list from the tablet.
        try:
            return self.window._tablet_videos().status(eid)
        except (OSError, ValueError, KeyError):
            return {"status": "none"}

    def _commit_input(self):
        w = self.window
        QApplication.inputMethod().commit()
        if w._inline is not None:
            w._inline.close()
        # The same editors commit on focus-out before desktop group navigation.
        from .views.group_editor import LineEdit
        for edit in w.editor.findChildren(LineEdit):
            edit.commit()
        focused = QApplication.focusWidget()
        if focused is not None:
            focused.clearFocus()
        w._flush_group_selection()

    def _range(self, args):
        s = self._require_session()
        mid, a, b = args["member"], args["a"], args["b"]
        text = visible_map(s.doc.members[mid])[0].text
        if type(a) is not int or type(b) is not int or not 0 <= a < b <= len(text):
            raise ValueError("Invalid reading range")
        if s.doc.members[mid].lang.lower().split("-")[0] != "ja":
            raise ValueError("Japanese readings only")
        return mid, a, b, text

    def _ops(self, params):
        w, s = self.window, self._require_session()
        key = params["device_id"] + ":" + params["client_op_id"]
        receipts = s.doc.extra.setdefault("tablet_ops", {})
        if key in receipts:
            return deepcopy(receipts[key])
        op, args = params["op"], params["args"]
        if op in ("undo", "redo"):
            getattr(w, op)()
            result = self._result()
            receipts[key] = result
            s.save()
            return result
        gid = args.get("gid")
        reading_range = self._range(args) if op in ("set_reading", "no_ruby") else None
        if reading_range is not None:
            member_gid = s.doc.members[reading_range[0]].group
            if gid is not None and gid != member_gid:
                raise ValueError("Member is outside group")
            # Reading requests identify a member, not a group. Keep both the desktop selection and
            # the durable reply on that member's group so the tablet can return to its word list.
            gid = member_gid
        if gid is not None:
            s.doc.group(gid)
            w.select_group(gid)

        def apply(tx):
            if op == "edit_text":
                mid = args.get("member")
                if mid is None:
                    members = [m.id for m in s.doc.members_of(s.doc.group(gid), lane=args["lane"]) if m.role != "comment"]
                    if len(members) != 1:
                        raise ValueError("Specify the member for multi-line groups")
                    mid = members[0]
                if gid is not None and s.doc.members[mid].group != gid:
                    raise ValueError("Member is outside group")
                if not isinstance(args["text"], str):
                    raise ValueError("Invalid text")
                w._on_text(mid, args["text"], device="tablet")
            elif op in ("set_reading", "no_ruby"):
                mid, a, b, text = reading_range
                scope = {"only-here": 0, "episode": 1, "project": 2}[args.get("scope", "only-here")]
                if op == "no_ruby":
                    ids = visible_map(s.doc.members[mid])[1]
                    for ann in list(s.doc.annotations_of(mid)):
                        rng = anchor_positions(ann, ids)
                        if rng and a <= rng[0] and rng[1] <= b:
                            s.editor.hide_annotation(ann.id)
                else:
                    reading = args["reading"].strip()
                    if args.get("typed"):
                        from subkit.reading.records import romaji_to_kana
                        if reading.isascii():
                            reading = romaji_to_kana(reading)
                        w._remember_typed_reading(text[a:b], reading)
                    if not reading:
                        raise ValueError("Empty reading")
                    w._apply_reading(mid, (a, b), reading, scope, ask_rule=False)
            elif op == "split":
                for key in ("jp_at", "cn_at"):
                    pos = args.get(key)
                    lane = "original" if key == "jp_at" else "translation"
                    members = s.doc.members_of(s.doc.group(gid), lane=lane)
                    if pos is not None and (type(pos) is not int or not members or not 0 <= pos <= len(visible_map(members[0])[0].text)):
                        raise ValueError("Invalid split cursor")
                cn_at = args.get("cn_at")
                s.editor.split(gid, jp_at=args.get("jp_at"), cn_at=cn_at,
                               translations="copy" if cn_at is None else None)
            elif op in ("merge", "merge_previous"):
                prev, nxt = s.editor.neighbours(gid)
                if (prev if op == "merge_previous" else nxt) is None:
                    raise ValueError("No neighbouring group")
                target = prev.id if op == "merge_previous" else gid
                s.editor.merge_with_next(target)
                w.current_gid = target
            elif op in ("head_to_prev", "tail_to_next", "take_from_prev", "take_from_next"):
                if not s.editor.move_phrase(gid, "original", op):
                    raise ValueError("Boundary cannot move")
            elif op == "hide_group":
                w._review_flag([gid], "hidden", True)
            elif op == "restore_filler":
                cid = args["id"]
                if cid not in s.doc.group(gid).comments or s.doc.comments[cid].kind not in ("hidden_filler", "user_hidden"):
                    raise ValueError("Unknown hidden filler")
                s.editor.restore_comment(cid)
            elif op == "confirm":
                w._confirm(move=False)
            else:
                raise ValueError("Unknown operation")
        self._durable_edit("平板编辑", apply, "tablet_ops", key)
        # The preview follows through the session's own debounce. Starting it from here was tried and crashed
        # the program within a few dozen edits: the preview thread copies the document while the GUI thread is
        # still finishing the edit, and the debounce is what keeps the two apart.
        return deepcopy(s.doc.extra["tablet_ops"][key])

    def _result(self):
        return {"ok": True, "revision": self._revision, "message": "", "select": self.window.current_gid}

    def _durable_edit(self, label, apply, receipt_kind, key, result=None):
        s = self._require_session()
        previous = deepcopy(s.doc.extra)
        dictionary = self.window.project.dict_path("readings")
        previous_dictionary = dictionary.read_bytes() if dictionary.exists() else None

        def commit(tx):
            # The edit, its source stamps and its durable ID share the document's atomic replacement.
            s.doc.extra.setdefault(receipt_kind, {})[key] = result or self._result()
            s.episode.text_history.flush(step_records=[*tx.text_batches.values(), *tx.text_records])
            save_document(s.doc, s.episode.dir / "document.json")

        try:
            with s.lock, s.editor.writing(by="manual", tool="DuoSub", device="tablet"):
                s.editor.history.run(label, apply, before_commit=commit)
        except Exception:
            s.doc.extra = previous
            current_dictionary = dictionary.read_bytes() if dictionary.exists() else None
            if current_dictionary != previous_dictionary:
                from subkit.reading.dictionary import write_dictionary_bytes
                if previous_dictionary is None:
                    dictionary.unlink(missing_ok=True)
                else:
                    write_dictionary_bytes(dictionary, previous_dictionary)
                s.engine = None
            raise

    def _memos(self, params):
        s = self._require_session()
        receipts = dict(s.doc.extra.get("tablet_memos", {}))
        project = self.window.project
        # IDs are project-scoped, including a retry after a desktop episode switch.
        for entry in project.data.get("episodes", []):
            path = project.root / entry["path"] / "document.json"
            if path != s.episode.dir / "document.json" and path.is_file():
                receipts.update(read_json(path).get("tablet_memos", {}))
        accepted, duplicates, edits, seen = [], [], [], set(receipts)
        for memo in params["memos"]:
            ident = memo["client_memo_id"]
            key = params["device_id"] + ":" + ident
            if key in seen:
                duplicates.append(ident)
                continue
            category = memo.get("category") or ""
            if category not in ("", "读音", "拆合", "语气词", "翻译", "时间", "其他"):
                raise ValueError("Invalid memo category")
            if len(memo["text"]) > 10000 or len(memo["shown_text"]) > 10000:
                raise ValueError("Memo too long")
            t = memo["t_ms"]
            groups = s.doc.groups
            group = next((g for g in groups if g.id == memo.get("gid")), None)
            attached = group is not None
            if group is None:
                shown = {o.get("group") for i, o in enumerate(self._preview.owners)
                         if self._preview.ass.events[i].start * 10 <= t < self._preview.ass.events[i].end * 10} if self._preview else set()
                group = next((g for g in groups if g.id in shown and "hidden" not in g.flags), None)
            if group is None and groups:
                group = min(groups, key=lambda g: min(abs(t - x) for x in s.doc.group_time(g)))
            if group is None:
                raise ValueError("No memo target")
            prefix = "" if attached else f"@{t // 60000}:{t // 1000 % 60:02d} "
            text = memo["text"].strip()
            note = prefix + ("[平板 " + category + "]" if category else "[平板]") + (" " + text if text else "")
            edits.append((key, group.id, note, deepcopy(memo)))
            seen.add(key)
            accepted.append(ident)
        if edits:
            def apply(tx):
                tx.keeps_text = True
                for key, gid, note, memo in edits:
                    s.editor.mark_many([gid])
                    old = s.doc.group(gid).extra.get("mark_note", "")
                    s.editor.set_mark_note([gid], old + ("｜" if old else "") + note)
                    s.doc.extra.setdefault("tablet_memos", {})[key] = memo
            self._durable_edit("平板 Memo", apply, "tablet_memos", edits[0][0], edits[0][3])
        return {"ok": True, "revision": self._revision, "accepted": accepted, "duplicates": duplicates}

    def _geometry(self, request):
        preview = self._preview
        if preview is None:
            raise ProtocolError("preview_pending", "Preview is being prepared", 409)
        t, span = request.params["t_ms"], min(request.params["span_ms"], 60000)
        indices = [i for i, event in enumerate(preview.ass.events) if i < len(preview.owners)
                   and event.kind == "Dialogue" and preview.owners[i].get("kind") != "gloss"
                   and event.start * 10 <= t + span and event.end * 10 > t]
        self._geometry_waiters.append((request, preview, indices))
        missing = [i for i in indices if preview.keys[i] not in self._geometry_cache
                   and (preview, i) not in self._geometry_inflight]
        if missing:
            self._geometry_serial = (self._geometry_serial + 1) % (2 ** 31)
            serial = self._geometry_serial
            # LayoutIndex stores its own caches and only reads the detached document.
            job = GeometryJob(serial, preview.ass, preview.owners, missing,
                              self.window.project.cache_dir / "render.sqlite3", video_height=1080)
            self._jobs[serial] = (job, preview, missing)
            self._geometry_inflight.update((preview, i) for i in missing)
            job.signals.done.connect(self._geometry_done)
            pool.start(job)
        self._answer_geometry()

    def _answer_geometry(self):
        waiting, self._geometry_waiters = self._geometry_waiters, []
        for request, preview, indices in waiting:
            if request.done.is_set():
                continue
            if any(preview.keys[i] not in self._geometry_cache for i in indices):
                self._geometry_waiters.append((request, preview, indices))
                continue
            request.result = {"revision": preview.snapshot.revision, "events": [
                dict(event_index=i, **self._geometry_cache[preview.keys[i]]) for i in indices
                if self._geometry_cache[preview.keys[i]] is not None]}
            self._complete(request)

    @Slot(int, object, object)
    def _geometry_done(self, serial, geometry, anchors):
        entry = self._jobs.pop(serial, None)
        if entry is None:
            return
        _job, preview, indices = entry
        if preview.epoch != self._epoch:
            return
        def box(rect):
            return [rect.x0, rect.y0, rect.x1, rect.y1]
        # GeometryJob reports a failed measurement as an empty result. Remembering that as "these lines have
        # no boxes" would leave them untappable for the rest of the session: answer without them, measure again.
        failed = bool(indices) and not geometry
        if failed:
            lost = set(indices)
            self._geometry_waiters = [(r, p, [i for i in wanted if p is not preview or i not in lost])
                                      for r, p, wanted in self._geometry_waiters]
        for i in indices:
            self._geometry_inflight.discard((preview, i))
            if failed:
                continue
            g = geometry.get(i)
            self._geometry_cache[preview.keys[i]] = None if g is None else {
                "member": g.member, "lines": [box(g.rect)],
                "characters": [{"index": k, "box": box(rect)} for k, rect in enumerate(g.chars) if rect is not None]}
        # Populate even after an HTTP timeout, and answer overlapping windows from events.
        self._answer_geometry()
        while len(self._geometry_cache) > self.GEOMETRY_CACHE:
            self._geometry_cache.pop(next(iter(self._geometry_cache)))
