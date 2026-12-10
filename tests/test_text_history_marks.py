"""Offscreen list marks and writer filters with a temporary episode."""

import json
import unittest
from unittest.mock import patch

from tests import test_help as ui
from tests import test_text_origin_ui as origin_ui
from subkit.model.document import Member, Run
from PySide6.QtCore import QSettings, QTimer, Qt, QUrl
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QListWidget, QMessageBox

from subkit_app.views.group_table import C_CN, C_JP, C_TAGS, ORIGIN_ROLE, GroupFilter, GroupTableModel


class TextHistoryMarks(unittest.TestCase):
    setUpClass = origin_ui.TextOriginUI.__dict__["setUpClass"]
    setUp = origin_ui.TextOriginUI.setUp
    dispose = origin_ui.TextOriginUI.dispose
    session = origin_ui.TextOriginUI.session
    member = origin_ui.TextOriginUI.member
    index = origin_ui.TextOriginUI.index
    filtered_groups = origin_ui.TextOriginUI.filtered_groups
    original_only_group = origin_ui.TextOriginUI.original_only_group

    @property
    def history(self):
        return self.session.episode.text_history

    def write(self, member, text, **declaration):
        editor = self.session.editor
        with editor.writing(**declaration):
            editor.replace_text(member.id, text)

    def style(self, gid, column=C_CN):
        delegate = self.window.table.itemDelegateForColumn(column)
        return delegate.mark_style(self.index(gid, column))

    def test_exact_colours_for_changed_and_new_lines(self):
        editor = self.session.editor
        first, last = self.member("你好啊"), self.member("再见")
        other_lane = self.member("こんにちは")
        restored = self.member("あっ 今日は いい天気だね")
        added = self.original_only_group().id

        self.history.detach()
        editor.replace_text(last.id, "下次见")
        self.history.load(self.session.doc)
        self.history.attach(editor)
        self.assertEqual(self.index(last.group, C_CN).data(ORIGIN_ROLE), ("changed", None))
        self.assertEqual(self.style(last.group), ("#7A9CC6", "solid"))
        self.assertIsNone(self.style(first.group))
        self.assertIsNone(self.index(first.group, C_TAGS).data(ORIGIN_ROLE))

        self.window._on_text(first.id, "你好呀")
        self.write(other_lane, "こんばんは", by="unknown")
        self.write(restored, "いい天気ね", by="restore")
        self.session.save()
        cases = [
            (first.group, C_CN, ("changed", "manual"), ("#D9822B", "solid")),
            (first.group, C_JP, ("changed", "unknown"), ("#9AA0A6", "hollow")),
            (restored.group, C_JP, ("changed", "restore"), ("#7A9CC6", "solid")),
            (last.group, C_CN, ("changed", "before_history"), ("#9AA0A6", "hollow")),
        ]
        for gid, column, role, style in cases:
            with self.subTest(role=role):
                self.assertEqual(self.index(gid, column).data(ORIGIN_ROLE), role)
                self.assertEqual(self.style(gid, column), style)

        self.write(first, "您好", by="tool")
        self.assertEqual(self.index(first.group, C_CN).data(ORIGIN_ROLE), ("changed", "manual_overwritten"))
        self.assertEqual(self.style(first.group), ("#D9822B", "dashed"))
        self.write(first, "您好呀", by="tool")
        self.assertEqual(self.style(first.group), ("#7A9CC6", "solid"))

        for writer, style in (("tool", ("#7A9CC6", "dashed")), ("manual", ("#D9822B", "dashed")),
                              ("unknown", ("#9AA0A6", "hollow"))):
            with self.subTest(new_writer=writer):
                with editor.writing(by=writer):
                    editor.add_missing_language({added: "补上译文"}, "translation", languages=self.project.languages)
                self.assertEqual(self.index(added, C_CN).data(ORIGIN_ROLE), ("new", writer))
                self.assertEqual(self.style(added), style)
                editor.history.undo()
                self.assertIsNone(self.style(added))

    def test_same_cell_keeps_the_manual_and_overwrite_marks_visible(self):
        first = self.member("你好啊")
        self.write(first, "您好", by="tool")
        editor = self.session.editor

        def add_line(tx):
            group = tx.group(first.group)
            added = Member("added", group.id, first.lang, first.lane, first.role, first.start, first.end,
                           runs=[Run("手加一行", ins="added")])
            tx.add_member(added)
            group.members.append(added.id)

        with editor.writing(by="manual"):
            editor.history.run("添加译文", add_line)
        self.assertEqual(self.index(first.group, C_CN).data(ORIGIN_ROLE), ("new", "manual"))
        self.assertEqual(self.style(first.group), ("#D9822B", "dashed"))
        self.window._on_text(first.id, "你好呀")
        self.assertEqual(self.index(first.group, C_CN).data(ORIGIN_ROLE), ("changed", "manual"))
        self.assertEqual(self.style(first.group), ("#D9822B", "solid"))
        self.write(first, "您好呀", by="tool")
        self.assertEqual(self.index(first.group, C_CN).data(ORIGIN_ROLE), ("changed", "manual_overwritten"))
        self.assertEqual(self.style(first.group), ("#D9822B", "dashed"))

    def test_manual_list_mode_persists_and_hides_tool_marks(self):
        w = self.window
        first, last, other_lane = self.member("你好啊"), self.member("再见"), self.member("こんにちは")
        w._on_text(first.id, "你好呀")
        w._on_text(last.id, "下次见")
        self.write(last, "明天见", by="tool")
        self.write(other_lane, "こんばんは", by="tool")
        self.session.save()
        actions = [w.action_hub.action("view.list_marks_" + mode) for mode in ("all", "manual", "off")]
        self.assertEqual([a.isChecked() for a in actions], [True, False, False])
        actions[1].trigger()
        self.assertEqual([a.isChecked() for a in actions], [False, True, False])
        self.assertEqual(self.style(first.group), ("#D9822B", "solid"))
        self.assertEqual(self.style(last.group), ("#D9822B", "dashed"))
        self.assertIsNone(self.style(first.group, C_JP))

        self.settings.sync()
        restored = QSettings(self.settings.fileName(), QSettings.Format.IniFormat)
        self.assertEqual(restored.value("marks/list"), "manual")
        w.close_project()
        self.assertIsNone(w.session)
        with patch("subkit_app.mainwindow.QSettings", return_value=restored):
            reopened = ui.mw.MainWindow()
        self.addCleanup(reopened.deleteLater)
        self.addCleanup(reopened.close)
        reopened.open_project(self.project.root)
        self.assertEqual(reopened.model.list_marks_mode, "manual")
        self.assertTrue(reopened.action_hub.action("view.list_marks_manual").isChecked())
        index = reopened.model.index(reopened.model.row_of(other_lane.group), C_JP)
        self.assertIsNone(index.data(ORIGIN_ROLE))

    def test_manual_and_overwritten_filters_follow_edits_undo_redo_and_ack(self):
        w = self.window
        first, last = self.member("你好啊"), self.member("再见")
        other_lane = self.member("あっ 今日は いい天気だね")
        added = self.original_only_group().id
        w._on_text(first.id, "你好呀")
        w._on_text(last.id, "下次见")
        with self.session.editor.writing(by="manual"):
            self.session.editor.add_missing_language({added: "手加译文"}, "translation",
                                                     languages=self.project.languages)
        self.write(last, "明天见", by="tool")
        self.write(other_lane, "こんばんは", by="tool")
        self.session.save()

        w.filter_box.setCurrentText("只看手改的行")
        self.assertEqual(self.filtered_groups(), [first.group, added])
        w.filter_box.setCurrentText("只看手改被覆盖的行")
        self.assertEqual(self.filtered_groups(), [last.group])
        self.write(first, "您好", by="tool")
        self.assertEqual(self.filtered_groups(), [first.group, last.group])
        self.session.editor.history.undo()
        self.assertEqual(self.filtered_groups(), [last.group])
        self.session.editor.history.redo()
        self.assertEqual(self.filtered_groups(), [first.group, last.group])

        w.select_group(first.group)
        doc_path = self.session.episode.dir / "document.json"
        before = doc_path.read_bytes()
        record_id = self.history.explaining_record(self.session.doc.members[first.id])["id"]
        w.source.anchorClicked.emit(QUrl(f"keep:{first.id}:{record_id}"))
        self.assertEqual(self.filtered_groups(), [last.group])
        self.assertEqual(self.style(first.group), ("#7A9CC6", "solid"))
        self.assertEqual(doc_path.read_bytes(), before)
        ack = json.loads(self.history.path.read_bytes().splitlines()[-1])
        self.assertEqual((ack["type"], ack["member"], ack["of"]), ("ack", first.id, record_id))
        self.assertEqual(self.index(first.group, C_CN).data(Qt.ItemDataRole.ToolTipRole).splitlines()[-1],
                         "原字幕的翻译（简中）：你好啊（工具：未声明 · 共 5 版）")

    def test_batch_chooser_accept_cancel_and_current_version_membership(self):
        w = self.window
        first, last = self.member("你好啊"), self.member("再见")
        with patch("subkit.core.text_history._now", return_value="2026-12-10T18:01:02+11:00"):
            with self.session.editor.writing(by="tool", author="Claude", batch_label="初修"):
                self.session.editor.replace_text(first.id, "你好呀")
                self.session.editor.replace_text(last.id, "下次见")
        with patch("subkit.core.text_history._now", return_value="2026-12-10T18:02:03+11:00"):
            self.write(first, "您好呀", by="tool", batch_label="复修")
        self.session.save()
        choices_seen = []
        original_exec = QDialog.exec

        def exec_with_selection(row=None):
            def run(dialog):
                choices = dialog.findChild(QListWidget)
                buttons = dialog.findChild(QDialogButtonBox)
                choices_seen.append((dialog.help_anchor, choices.currentRow(),
                                     [choices.item(i).text() for i in range(choices.count())]))

                def select():
                    try:
                        if row is not None:
                            choices.setCurrentRow(row)
                            help_button = next(b for b in buttons.buttons() if b.text() == "帮助")
                            help_button.click()
                            QTest.keyClick(choices, Qt.Key.Key_F1)
                            buttons.button(QDialogButtonBox.StandardButton.Ok).click()
                        else:
                            QTest.keyClick(choices, Qt.Key.Key_Escape)
                    finally:
                        if dialog.isVisible():
                            dialog.reject()

                QTimer.singleShot(0, select)
                return original_exec(dialog)
            return run

        w.filter_box.setCurrentText("只看对白")
        before = self.filtered_groups()
        with patch.object(QDialog, "exec", exec_with_selection()):
            w.filter_box.setCurrentText("只看某一批改的…")
        self.assertEqual(w.filter_box.currentText(), "只看对白")
        self.assertEqual(self.filtered_groups(), before)
        with (patch.object(QDialog, "exec", exec_with_selection(row=1)),
              patch.object(ui.mw.app_help, "open_manual") as opened):
            w.filter_box.setCurrentText("只看某一批改的…")
        self.assertEqual([entry.args for entry in opened.call_args_list], [("text-changes",), ("text-changes",)])
        expected = ("text-changes", 0, ["复修 · tool · 12-10 18:02", "初修 · Claude · 12-10 18:01"])
        self.assertEqual(choices_seen, [expected, expected])
        self.assertEqual(w.filter_box.currentText(), "只看「初修」改的行")
        self.assertEqual(self.filtered_groups(), [last.group])

        self.session.editor.history.undo()
        self.assertEqual(self.filtered_groups(), [first.group, last.group])
        self.session.editor.history.redo()
        self.assertEqual(self.filtered_groups(), [last.group])
        w.filter_box.setCurrentText("全部")
        self.assertIsNone(w.proxy.batch_id)
        self.assertEqual(w.filter_box.itemText(w.filter_box.count() - 1), "只看某一批改的…")

    def test_no_history_file_and_no_batches_restore_the_filter(self):
        w = self.window
        self.assertEqual(GroupFilter.MODES[-5:], ("只看改过的行", "只看手改的行", "只看手改被覆盖的行",
                                                  "只看有未采纳建议的行", "只看某一批改的…"))
        first = self.member("你好啊")
        w._on_text(first.id, "你好呀")
        self.assertFalse(self.history.path.exists())

        for model in (w.model, GroupTableModel(self.session.doc, origins=self.session.origins)):
            proxy = GroupFilter()
            proxy.setSourceModel(model)
            for mode in GroupFilter.MODES[-3:]:
                proxy.set_mode(mode, batch_id="unused")
                self.assertEqual(proxy.rowCount(), 0)
        w.filter_box.setCurrentText("只看手改的行")
        self.assertEqual(self.filtered_groups(), [])

        for save in (False, True):
            if save:
                self.session.save()
                self.assertEqual(self.filtered_groups(), [first.group])
            with (patch.object(QMessageBox, "information") as info,
                  patch.object(QDialog, "exec", side_effect=AssertionError("意外打开批次窗口"))):
                w.filter_box.setCurrentText("只看某一批改的…")
            info.assert_called_once_with(w, "双语字幕工坊", "这一集还没有按批写入的修改")
            self.assertEqual(w.filter_box.currentText(), "只看手改的行")
            self.assertIsNone(w.proxy.batch_id)
