"""Exercise terminology editing and checking through the offscreen main window."""

from __future__ import annotations

from threading import Event, get_ident
import unittest
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QMessageBox

from subkit.core.terms import TERMS_PATH, Term, load_terms, save_terms
from subkit.core.workspace import Project
from subkit.model.document import Document
from subkit_app import help as help_ui
from subkit_app.views import terms_dialog
from tests import test_render_check_ui as fixtures
from tests.test_terms import _group


def _document(eid):
    doc = Document(eid)
    _group(doc, "first", "別の言葉", "第一组")
    _group(doc, "target", "ジャニナ", "約阿尼納" if eid == "S01E01" else "旧地名")
    return doc


class TermsUI(fixtures.ToolchainUI, unittest.TestCase):
    def setUp(self):
        with patch.object(fixtures, "doc_for", _document):
            super().setUp()
        self.terms_path = self.project.root / TERMS_PATH
        self.addCleanup(self._close_terms)

    def _close_terms(self):
        dialog = self.window._terms_dialog
        if dialog is not None:
            with patch.object(QMessageBox, "exec", return_value=QMessageBox.StandardButton.Discard):
                dialog.close()

    def _open(self):
        tools_menu = next(action.menu() for action in self.window.menuBar().actions()
                          if action.text() == "工具(&O)")
        check_menu = next(action.menu() for action in tools_menu.actions()
                          if action.menu() is not None and action.text() == "检查")
        action = check_menu.actions()[-1]
        self.assertIs(action, self.window.action_hub.action("project.terms"))
        self.assertTrue(action.isEnabled())
        self.assertEqual(action.property("help_anchor"), "terms")
        action.trigger()
        dialog = self.window._terms_dialog
        self.app.processEvents()
        self.assertTrue(dialog.isVisible())
        self.assertFalse(dialog.isModal())
        return dialog

    def _edit_cell(self, dialog, row, column, text, *, commit=True):
        item = dialog.table.item(row, column)
        dialog.table.setCurrentItem(item)
        dialog.table.editItem(item)
        editor = QApplication.focusWidget()
        self.assertIsInstance(editor, QLineEdit)
        editor.setText(text)
        if commit:
            QTest.keyClick(editor, Qt.Key.Key_Return)

    def _double_click_result(self, dialog, row):
        view = dialog.results
        index = view.model().index(row, 0)
        # Results arrive from the worker; lay the view out before aiming at a row.
        view.scrollTo(index)
        QApplication.processEvents()
        point = view.visualRect(index).center()
        self.assertTrue(view.viewport().rect().contains(point))
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=point)
        QTest.mouseDClick(view.viewport(), Qt.MouseButton.LeftButton, pos=point)

    def test_menu_add_edit_delete_save_reopen_and_f1(self):
        dialog = self._open()
        self.assertEqual(dialog.table.rowCount(), 0)
        self.assertIsNone(load_terms(self.terms_path))
        dialog.add_button.click()
        self.assertEqual(dialog.table.rowCount(), 1)
        editor = QApplication.focusWidget()
        self.assertIsInstance(editor, QLineEdit)
        with patch.object(help_ui, "open_manual") as opened:
            QTest.keyClick(editor, Qt.Key.Key_F1)
            opened.assert_called_once_with("terms")
        editor.setText("ジャニナ/ヤニナ")
        QTest.keyClick(editor, Qt.Key.Key_Return)
        self.app.processEvents()
        self.assertEqual(dialog.table.item(0, 0).text(), "ジャニナ／ヤニナ")
        self._edit_cell(dialog, 0, 1, "約阿尼納／约阿尼纳")
        dialog.add_button.click()
        QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_Escape)
        dialog.table.selectRow(1)
        dialog.delete_button.click()
        self.assertEqual(dialog.table.rowCount(), 1)
        self._edit_cell(dialog, 0, 2, "地名", commit=False)
        dialog.save_button.click()
        expected = (Term(("ジャニナ", "ヤニナ"), ("約阿尼納", "约阿尼纳"), "地名"),)
        self.assertEqual(load_terms(self.terms_path), expected)
        self.assertEqual(dialog.table.item(0, 0).text(), "ジャニナ／ヤニナ")
        self.assertIs(self._open(), dialog)
        self.assertTrue(dialog.close())
        reopened = self._open()
        self.assertEqual(reopened.table.item(0, 1).text(), "約阿尼納／约阿尼纳")
        self.assertEqual(reopened.table.item(0, 2).text(), "地名")

    def test_invalid_row_cannot_save_or_start_check(self):
        save_terms(self.terms_path, (Term(("ジャニナ",), ("約阿尼納",)),))
        saved = self.terms_path.read_bytes()
        dialog = self._open()
        dialog.add_button.click()
        QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_Escape)
        self._edit_cell(dialog, 1, 0, "ジャ　ニナ")
        self._edit_cell(dialog, 1, 1, "约")
        messages = []

        def close_warning(box):
            self.assertEqual(box.help_anchor, "terms")
            messages.append((box.windowTitle(), box.text()))

        try:
            with (patch.object(QMessageBox, "exec", close_warning),
                  patch.object(terms_dialog.job_pool, "start") as start):
                dialog.save_button.click()
                dialog.check_button.click()
                start.assert_not_called()
        finally:
            dialog.table.selectRow(1)
            dialog.delete_button.click()
        self.assertEqual([title for title, _ in messages], ["无法保存术语表", "无法检查全季"])
        self.assertTrue(all("第 2 行的日文" in message and "第 1 行" in message for _, message in messages))
        self.assertEqual(self.terms_path.read_bytes(), saved)

    def test_worker_checks_edited_terms_and_live_snapshot_then_jumps_by_group(self):
        e1, e2 = self.project.episode_ids()
        save_terms(self.terms_path, (Term(("ジャニナ",), ("旧地名",)), Term(("ヤニーナ",), ("雅尼納",))))
        dialog = self._open()
        self._edit_cell(dialog, 0, 1, "约阿尼纳")
        self.session.editor.replace_editor_text("target-translation-0", "雅尼納")
        gui_thread = get_ident()
        called, release = Event(), Event()
        owner_threads, disk_reads = [], []
        original_check = terms_dialog.check_terms
        original_load = terms_dialog.load_document
        saved_files = {path: path.read_bytes() for path in (
            self.terms_path, *self.project.root.glob("episodes/*/document.json"))}

        def check(*args, **kwargs):
            owner_threads.append(get_ident())
            called.set()
            if not release.wait(5):
                raise RuntimeError("测试未释放后台检查")
            return original_check(*args, **kwargs)

        def load(path):
            disk_reads.append((path.parent.name, get_ident()))
            return original_load(path)

        with patch.object(terms_dialog, "check_terms", check), patch.object(terms_dialog, "load_document", load):
            dialog.check_button.click()
            try:
                self.wait_for(called.is_set)
                self.assertFalse(dialog.check_button.isEnabled())
                self.assertTrue(dialog.cancel_button.isVisible())
                self.session.editor.replace_editor_text("target-translation-0", "約阿尼納")
            finally:
                release.set()
            self.wait_for(lambda: dialog._job is None)

        try:
            self.assertEqual(len(owner_threads), 1)
            self.assertNotEqual(owner_threads[0], gui_thread)
            self.assertEqual(disk_reads, [(e2, owner_threads[0])])
            self.assertEqual({path: path.read_bytes() for path in saved_files}, saved_files)
            model = dialog.results_model
            self.assertEqual([model.headerData(col, Qt.Orientation.Horizontal) for col in range(6)],
                             ["集", "行", "时间", "日文", "应作", "现在"])
            self.assertEqual(model.rowCount(), 2)
            self.assertEqual([model.index(0, col).data() for col in range(6)],
                             [e1, 2, "1:31.82", "ジャニナ", "约阿尼纳", "雅尼納（另一条术语）"])
            self.assertEqual(model.index(1, 5).data(), "没有这个写法")
            self.assertEqual(model.index(1, 5).data(Qt.ItemDataRole.ToolTipRole), "旧地名")
            self.window.select_group("first", seek=False, restore=True)
            self._double_click_result(dialog, 0)
            self.assertEqual(self.window.current_gid, "target")
            self._double_click_result(dialog, 1)
            self.assertEqual(dialog.status.currentMessage(), "换到 E02 后可跳转")
            self.assertEqual(self.window.session.episode.id, e1)

            self.session.dirty = False
            self.window._switch_episode(e2)
            self.window.select_group("first", seek=False, restore=True)
            self._double_click_result(dialog, 1)
            self.assertEqual(self.window.session.episode.id, e2)
            self.assertEqual(self.window.current_gid, "target")
        finally:
            with patch.object(QMessageBox, "exec", return_value=QMessageBox.StandardButton.Discard):
                dialog.close()

    def test_cancel_running_check_restores_controls_and_can_check_again(self):
        save_terms(self.terms_path, (Term(("ジャニナ",), ("約阿尼納",)),))
        dialog = self._open()
        reading, release = Event(), Event()
        original_load = terms_dialog.load_document

        def load(path):
            reading.set()
            if not release.wait(5):
                raise RuntimeError("测试未释放文档读取")
            return original_load(path)

        with patch.object(terms_dialog, "load_document", load):
            dialog.check_button.click()
            try:
                self.wait_for(reading.is_set)
                self.wait_for(lambda: "2/2 · S01E02" in dialog.status.currentMessage())
                dialog.cancel_button.click()
                self.assertFalse(dialog.cancel_button.isEnabled())
                self.assertEqual(dialog.status.currentMessage(), "正在取消术语检查…")
            finally:
                release.set()
            self.wait_for(lambda: dialog._job is None)
        self.assertEqual(dialog.status.currentMessage(), "已取消术语检查")
        self.assertFalse(dialog.cancel_button.isVisible())
        self.assertEqual(dialog.results_model.rowCount(), 0)
        self.assertTrue(dialog.check_button.isEnabled())
        dialog.check_button.click()
        self.wait_for(lambda: dialog._job is None)
        self.assertEqual(dialog.results_model.rowCount(), 1)

    def test_close_while_checking_cancels_worker_and_drops_late_results(self):
        save_terms(self.terms_path, (Term(("ジャニナ",), ("約阿尼納",)),))
        dialog = self._open()
        started, release, stopped = Event(), Event(), Event()

        def check(_terms, _documents, *, check_cancelled):
            started.set()
            try:
                if not release.wait(5):
                    raise RuntimeError("测试未释放后台检查")
                check_cancelled()
                return [], []
            finally:
                stopped.set()

        with patch.object(terms_dialog, "check_terms", check):
            dialog.check_button.click()
            try:
                self.wait_for(started.is_set)
                job = dialog._job
                self.assertTrue(dialog.close())
                self.assertTrue(job.cancelled.is_set())
                self.assertIsNone(self.window._terms_dialog)
                reopened = self._open()
            finally:
                release.set()
            self.wait_for(stopped.is_set)
        self.assertIs(self.window._terms_dialog, reopened)
        self.assertEqual(reopened.results_model.rowCount(), 0)

    def test_close_prompt_preserves_dirty_cell_and_protects_project_switch(self):
        save_terms(self.terms_path, (Term(("A/B",), ("甲／乙",)),))
        dialog = self._open()
        self._edit_cell(dialog, 0, 2, "备注", commit=False)
        other = Project.create(self.path / "other", "另一工程")
        try:
            with patch.object(QMessageBox, "exec", return_value=QMessageBox.StandardButton.Cancel) as prompt:
                self.window.open_project(other.root)
                prompt.assert_called_once()
            self.assertIs(self.window._terms_dialog, dialog)
            self.assertEqual(self.window.project.root, self.terms_path.parent.parent)
            self.assertEqual(load_terms(self.terms_path), (Term(("A/B",), ("甲／乙",)),))
            with patch.object(QMessageBox, "exec", return_value=QMessageBox.StandardButton.Save) as prompt:
                self.window.open_project(other.root)
                prompt.assert_called_once()
            self.assertIsNone(self.window._terms_dialog)
            self.assertEqual(self.window.project.root, other.root)
            self.assertEqual(load_terms(self.terms_path), (Term(("A/B",), ("甲／乙",), "备注"),))
        finally:
            if self.window._terms_dialog is not None:
                with patch.object(QMessageBox, "exec", return_value=QMessageBox.StandardButton.Discard):
                    dialog.close()


if __name__ == "__main__":
    unittest.main()
