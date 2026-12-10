"""Offscreen persistence and lifecycle for per-episode text history."""

import json
import os
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QMessageBox

from subkit.core.text_history import TextHistory, text_hash
from subkit.core.text_origin import current_text
from subkit.core.workspace import Episode, Project
from subkit.model.document import Run
from subkit.model.serialize import load_document, save_document
from subkit_app.episode_job import EpisodeJob
from subkit_app.session import EpisodeSession
from subkit_app.tablet import TabletBackend
from subkit_app.views.group_editor import LineEdit
from tests import test_help as ui
from tests import test_stage0 as stage0


class TextHistoryApp(unittest.TestCase):
    setUpClass = ui.HelpTests.__dict__["setUpClass"]

    def setUp(self):
        ui.HelpTests.setUp(self)
        self.enterContext(patch.object(EpisodeSession, "request_preview"))
        root = Path(self.tmp.name)
        self.project = Project.create(root / "project", "Text history", translation="zh-Hans")
        episode = self.project.add_episode("E01")
        episode.add_source(stage0._write(root, "ep.zh.ass", stage0.CN_ASS),
                           lang="zh-Hans", lane="translation", cn_cfg={"dialogue": ["Default"]})
        episode.add_source(stage0._write(root, "ep.ja.srt", stage0.JP_SRT),
                           lang="ja", lane="original")
        episode.merge(settings={"filler_mode": "keep"})
        self.saved = episode.dir / "document.json"
        self.history_file = episode.dir / "history.jsonl"
        self.journal = episode.dir / "journal"
        self.auto = self.journal / "autosave.json"
        self.history_auto = self.journal / "history-autosave.jsonl"
        self.before = self.saved.read_bytes()
        self.assertFalse(self.history_file.exists())
        self.window.open_project(self.project.root)
        self.mid = next(m.id for m in self.session.doc.members.values() if m.text == "你好啊")

    def dispose(self):
        with patch.object(self.window, "_ask_save", return_value=QMessageBox.StandardButton.Discard):
            self.window.close_session()
        ui.HelpTests.dispose(self)

    @property
    def session(self):
        return self.window.session

    def edit(self, text):
        self.window.select_group(self.session.doc.members[self.mid].group)
        editor = next(e for e in self.window.editor.findChildren(LineEdit)
                      if e.property("member_id") == self.mid)
        editor.setPlainText(text)
        editor.commit()

    def entries(self):
        data = self.history_file.read_bytes()
        self.assertNotIn(b"\r", data)
        self.assertTrue(data.endswith(b"\n"))
        return [json.loads(line) for line in data.decode("utf-8").splitlines()]

    def assert_record(self, record, new, *, old="你好啊", device=None):
        self.assertEqual(
            {key: record[key] for key in ("type", "episode", "member", "by", "tool", "device", "before", "after")},
            {"type": "text", "episode": "E01", "member": self.mid, "by": "manual", "tool": "DuoSub",
             "device": device, "before": old, "after": new},
        )

    def autosave(self, text):
        self.edit(text)
        self.session.autosave()
        stamp = self.saved.stat().st_mtime + 5
        os.utime(self.auto, (stamp, stamp))
        return stamp

    def abrupt_close(self):
        # Simulate a restart without a normal save prompt or journal removal.
        self.session.close()
        self.session.dirty = False
        self.assertTrue(self.window.close_session())

    def recover(self, episode, button):
        def choose():
            dialog = self.app.activeModalWidget()
            next(b for b in dialog.buttons() if b.text() == button).click()

        QTimer.singleShot(0, choose)
        self.window._offer_autosave_recovery(episode)

    def test_view_and_close_preserve_document_and_never_create_history(self):
        session = self.session
        history = session.episode.text_history
        self.assertIs(session.editor.history.recorder, history)
        self.window.select_group(session.doc.members[self.mid].group)
        self.window.source.show_group(session.doc.group(session.doc.members[self.mid].group))
        self.assertTrue(self.window.close_session())
        self.assertIsNone(session.editor.history.recorder)
        self.assertIsNot(session.episode.text_history, history)
        self.assertEqual(self.saved.read_bytes(), self.before)
        self.assertFalse(self.history_file.exists())

    def test_group_editor_record_and_history_written_before_document(self):
        self.edit("手改文字")

        def write(doc, path):
            self.assertEqual(path, self.saved)
            header, baseline, record = self.entries()
            self.assertEqual(header, {"format": "duosub-history", "format_version": 1, "episode": "E01"})
            self.assertEqual(baseline["members"][self.mid], text_hash("你好啊"))
            self.assert_record(record, "手改文字")
            self.assertEqual(doc.members[self.mid].extra["text_src"], {"by": "manual", "v": record["id"]})
            self.assertEqual(self.saved.read_bytes(), self.before)
            save_document(doc, path)

        with patch("subkit.core.workspace.save_document", side_effect=write) as save:
            self.session.save()
        save.assert_called_once()
        self.assertEqual(load_document(self.saved).members[self.mid].text, "手改文字")
        self.assertEqual(self.session.episode.text_history.pending, [])

    def test_failed_history_flush_leaves_document_untouched_and_can_retry(self):
        self.edit("保存重试")
        history = self.session.episode.text_history
        with patch.object(history, "flush", side_effect=OSError("flush failed")), \
                patch("subkit.core.workspace.save_document") as save:
            with self.assertRaisesRegex(OSError, "flush failed"):
                self.session.save()
        save.assert_not_called()
        self.assertTrue(self.session.dirty)
        self.assertEqual(self.saved.read_bytes(), self.before)
        self.assertFalse(self.history_file.exists())
        self.assert_record(history.pending[0], "保存重试")
        self.session.save()
        self.assert_record(self.entries()[-1], "保存重试")

    def test_tablet_commit_stamps_document_and_durably_records_device(self):
        backend = TabletBackend(self.window)
        self.addCleanup(backend.stop)
        params = {"op": "edit_text", "device_id": "test", "client_op_id": "1",
                  "args": {"member": self.mid, "gid": self.session.doc.members[self.mid].group, "text": "平板改字"}}
        history = self.session.episode.text_history
        with patch.object(history, "_append", side_effect=OSError("flush failed")):
            with self.assertRaisesRegex(OSError, "flush failed"):
                backend._ops(params)
        self.assertEqual(self.saved.read_bytes(), self.before)
        self.assertEqual(self.session.doc.members[self.mid].text, "你好啊")
        self.assertEqual(history.pending, [])
        self.assertEqual(self.session.editor.history.done, [])
        reply = backend._ops(params)
        self.assertEqual(reply["ok"], True)
        _, _, record = self.entries()
        self.assert_record(record, "平板改字", device="tablet")
        saved = load_document(self.saved)
        self.assertEqual(saved.members[self.mid].extra["text_src"], {"by": "manual", "v": record["id"]})
        self.assertEqual(saved.extra["tablet_ops"]["test:1"], reply)
        self.assertEqual(backend._ops(params), reply)
        self.assertEqual(len(self.entries()), 3)
        self.assertEqual(history.pending, [])

    def test_autosave_and_accept_recovery_reconciles_stamp_then_saves(self):
        self.edit("已保存")
        self.session.save()
        before = self.saved.read_bytes()
        self.autosave("待恢复")
        record, = TextHistory.load_autosave(self.journal)
        self.assert_record(record, "待恢复", old="已保存")
        recovered_stamp = load_document(self.auto).members[self.mid].extra["text_src"]
        self.assertEqual(recovered_stamp, {"by": "manual", "v": record["id"]})
        self.assertEqual(self.saved.read_bytes(), before)
        self.abrupt_close()
        episode = self.project.episode("E01")
        old_history = episode.text_history
        self.recover(episode, "恢复")
        self.assertTrue(episode.recovered)
        self.assertIsNot(episode.text_history, old_history)
        self.assertEqual(episode.text_history.pending, [record])
        self.assertEqual(episode.text_history.state(episode.document.members[self.mid]), "manual")
        self.window._start_session(episode)
        self.assertTrue(self.session.dirty)
        self.session.save()
        self.assertEqual(self.entries()[-1], record)
        reopened = self.project.episode("E01")
        self.assertEqual(reopened.text_history.state(reopened.document.members[self.mid]), "manual")
        self.assertEqual(reopened.document.members[self.mid].extra["text_src"], recovered_stamp)

    def test_recover_first_edit_preserves_saved_text_as_baseline(self):
        self.autosave("首次恢复")
        self.abrupt_close()
        episode = self.project.episode("E01")
        self.recover(episode, "恢复")
        episode.save()
        _, baseline, record = self.entries()
        self.assertEqual(baseline["members"][self.mid], text_hash("你好啊"))
        self.assert_record(record, "首次恢复")
        self.assertEqual(load_document(self.saved).members[self.mid].text, "首次恢复")

    def test_decline_recovery_archives_both_files_with_same_collision_suffix(self):
        stamp = self.autosave("放弃恢复")
        when = time.strftime("%Y%m%d-%H%M%S", time.localtime(stamp))
        occupied = self.journal / f"history-autosave-discarded-{when}.jsonl"
        occupied.write_bytes(b"older archive")
        auto_bytes, history_bytes = self.auto.read_bytes(), self.history_auto.read_bytes()
        self.abrupt_close()
        episode = self.project.episode("E01")
        self.recover(episode, "丢弃")
        self.assertFalse(episode.recovered)
        self.assertFalse(self.auto.exists())
        self.assertFalse(self.history_auto.exists())
        self.assertEqual(occupied.read_bytes(), b"older archive")
        self.assertEqual((self.journal / f"autosave-discarded-{when}-1.json").read_bytes(), auto_bytes)
        self.assertEqual((self.journal / f"history-autosave-discarded-{when}-1.jsonl").read_bytes(), history_bytes)
        self.assertEqual(self.saved.read_bytes(), self.before)
        self.assertFalse(self.history_file.exists())

    def test_older_autosave_leaves_history_journal_alone(self):
        self.autosave("旧恢复副本")
        before = self.history_auto.read_bytes()
        stamp = self.saved.stat().st_mtime - 5
        os.utime(self.auto, (stamp, stamp))
        self.abrupt_close()
        episode = self.project.episode("E01")
        with patch("subkit_app.mainwindow.QMessageBox") as prompt:
            self.window._offer_autosave_recovery(episode)
        prompt.assert_not_called()
        self.assertEqual(self.history_auto.read_bytes(), before)
        self.assertTrue(self.auto.exists())

    def test_autosave_with_no_pending_text_removes_history_journal(self):
        self.autosave("已留痕")
        self.session.save()
        self.session.editor.set_mark_note([self.session.doc.members[self.mid].group], "仅标记")
        self.session.autosave()
        self.assertFalse(self.history_auto.exists())
        self.assertTrue(self.auto.exists())

    def test_switch_after_discard_reopens_saved_document_with_no_stale_records(self):
        other = self.window.project.add_episode("E02")
        self.window.ep_box.addItem(other.id)
        self.autosave("关闭时丢弃")
        session = self.session
        old_history = session.episode.text_history
        with patch.object(self.window, "_ask_save", return_value=QMessageBox.StandardButton.Discard):
            self.window._switch_episode("E02")
        self.assertIsNone(session.editor.history.recorder)
        self.assertIsNot(session.episode.text_history, old_history)
        self.assertEqual(session.episode.text_history.pending, [])
        self.assertFalse(self.auto.exists())
        self.assertFalse(self.history_auto.exists())
        self.window._switch_episode("E01")
        self.session.save()
        self.assertFalse(self.history_file.exists())
        self.assertEqual(self.saved.read_bytes(), self.before)

    def test_save_records_reconciled_unknown_and_backups_do_not_flush(self):
        self.edit("已知文字")
        self.session.save()
        self.assertTrue(self.window.close_session())
        doc = load_document(self.saved)
        doc.members[self.mid].runs = [Run("外部改字", ins="external", a=0, b=4)]
        save_document(doc, self.saved)
        episode = self.project.episode("E01")
        history = episode.text_history
        self.assertEqual(history.state(episode.document.members[self.mid]), "unknown")
        self.assertEqual(history.pending, [])
        before = self.history_file.read_bytes()
        episode.backup("saved")
        episode.backup_document(episode.document, "live")
        self.assertEqual(self.history_file.read_bytes(), before)
        episode.save()
        record = self.entries()[-1]
        self.assertEqual((record["by"], record["op"], record["after"]), ("unknown", "来源不详", "外部改字"))

    def test_remerge_loads_old_baseline_and_defers_record_to_save(self):
        self.edit("合并前改字")
        self.session.save()
        self.history_file.unlink()
        episode = Episode.open(self.project, self.saved.parent)
        old_mid, old_text = self.mid, episode.document.members[self.mid].text
        merged = episode.merge(settings={"filler_mode": "keep"}, persist=False)
        self.assertFalse(self.history_file.exists())
        pending, = episode.text_history.pending
        self.assertEqual(pending["type"], "remerge")
        self.assertEqual(pending["members"], {m.id: text_hash(current_text(m)) for m in merged.members.values()})
        episode.save()
        _, baseline, record = self.entries()
        self.assertEqual(baseline["members"][old_mid], text_hash(old_text))
        self.assertEqual(record, pending)

    def test_background_remerge_with_confirmed_pair_uses_detached_old_baseline(self):
        episode = self.session.episode
        group = self.session.doc.group(self.session.doc.members[self.mid].group)
        group.state = "confirmed"
        self.session.save()
        live_history = episode.text_history
        job = EpisodeJob(episode, "merge", settings={"filler_mode": "keep"})
        results = []
        job.signals.failed.connect(self.fail)
        job.signals.done.connect(lambda merged, _report: results.append(merged))
        job.run()
        merged, = results
        _, baseline, remerge = self.entries()
        self.assertEqual(baseline["members"][self.mid], text_hash("你好啊"))
        self.assertEqual(remerge["type"], "remerge")
        self.assertEqual(remerge["members"], {m.id: text_hash(current_text(m)) for m in merged.document.members.values()})
        self.assertIs(episode.text_history, live_history)
        self.assertIs(self.session.editor.history.recorder, live_history)
        self.assertEqual(group.state, "confirmed")
