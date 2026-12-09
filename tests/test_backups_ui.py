"""Backup previews and whole-document undo in an offscreen MainWindow."""

from __future__ import annotations

import copy
from dataclasses import replace
import unittest
from unittest.mock import patch

from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest

from subkit.core.backups import list_backups
from subkit.model.document import Document, Group
from subkit.model.serialize import load_document, save_document
from subkit_app import help as help_ui
from subkit_app.views.backups_dialog import BackupsDialog
from tests.test_render_check_ui import ToolchainUI


class BackupsUI(ToolchainUI, unittest.TestCase):
    def open_dialog(self, operation):
        result = []

        def inspect_and_close():
            dialog = self.window.findChild(BackupsDialog)
            try:
                operation(dialog)
            except BaseException as exc:
                result.append(exc)
            finally:
                if dialog.isVisible():
                    dialog.reject()

        action = self.window.action_hub.action("file.restore_backup")
        self.assertTrue(action.isEnabled())
        self.assertEqual(action.property("help_anchor"), "backups")
        QTimer.singleShot(0, inspect_and_close)
        action.trigger()
        if result:
            raise result[0]

    def test_restore_backs_up_live_document_and_is_one_undo_step(self):
        target = Document(self.episode.id)
        self.episode.backup_document(target, "工作起点")
        saved = self.episode.dir / "document.json"
        saved_bytes = saved.read_bytes()
        history = self.session.editor.history
        self.session.editor.replace_editor_text("m_target", "手改后还没有保存")
        self.window.select_group("target")
        before = copy.deepcopy(self.doc)
        self.assertNotEqual(load_document(saved), before)

        def restore(dialog):
            self.assertEqual(dialog.help_anchor, "backups")
            self.assertEqual(dialog.backup_list.item(0, 1).text(), "工作起点")
            self.assertIn("当前新增 2 组", dialog.summary.text())
            self.assertEqual(dialog.details.item(1, 3).text(), "手改后还没有保存 → —")
            dialog.restore_button.click()

        self.open_dialog(restore)
        self.assertTrue(self.session.dirty)
        self.assertEqual(self.window.model.rowCount(), 0)
        self.assertIsNone(self.window.editor.group)
        self.assertEqual(self.doc.groups, [])
        self.assertEqual(saved.read_bytes(), saved_bytes)
        self.assertEqual(self.window.statusBar().currentMessage(), "已从备份还原：工作起点（Ctrl+Z 撤销）")
        snapshot, = [item for item in list_backups(self.episode.dir) if item.label == "还原前"]
        self.assertEqual(load_document(snapshot.path), before)
        self.assertEqual(history.undo().label, "从备份还原")
        self.assertEqual(replace(self.doc, revision=before.revision), before)
        self.assertEqual(self.window.model.rowCount(), 2)
        self.assertNotEqual(history.undo().label, "从备份还原")
        self.assertIsNone(history.undo())

    def test_empty_and_invalid_backup_never_change_document(self):
        def empty(dialog):
            with patch.object(help_ui, "open_manual") as opener:
                QTest.keyClick(dialog, Qt.Key.Key_F1)
                opener.assert_called_once_with("backups")
            self.assertEqual(dialog.summary.text(), "这一集还没有备份")
            self.assertFalse(dialog.restore_button.isEnabled())

        self.open_dialog(empty)
        bad = self.episode.dir / "journal" / "backups" / "document-20200102-030405-损坏.json"
        bad.parent.mkdir(parents=True)
        bad.write_text('{"format":', encoding="utf-8")
        before = self.doc.revision

        def invalid(dialog):
            self.assertIn("无法读取备份", dialog.summary.text())
            self.assertEqual(dialog.details.rowCount(), 0)
            self.assertFalse(dialog.restore_button.isEnabled())

        with patch.object(self.episode, "backup_document", wraps=self.episode.backup_document) as backup:
            self.open_dialog(invalid)
            backup.assert_not_called()
        self.assertFalse(self.session.dirty)
        self.assertEqual(self.doc.revision, before)
        self.assertIsNone(self.session.editor.history.undo())

    def test_discarded_autosave_and_detail_limit(self):
        saved = self.episode.dir / "journal" / "autosave-discarded-20200102-030405.json"
        target = Document(self.episode.id, groups=[Group(f"g{n}") for n in range(201)])
        save_document(target, saved)

        def inspect(dialog):
            self.assertEqual(dialog.backup_list.item(0, 1).text(), "放弃的自动保存")
            self.assertIn("删除 201 组", dialog.summary.text())
            self.assertIn("显示前 200 组明细", dialog.summary.text())
            self.assertEqual(dialog.details.rowCount(), 200)
            self.assertTrue(dialog.restore_button.isEnabled())

        self.open_dialog(inspect)
        self.assertFalse(self.session.dirty)
        self.open_dialog(lambda dialog: dialog.restore_button.click())
        self.assertTrue(self.session.dirty)
        self.assertEqual(len(self.doc.groups), 201)
