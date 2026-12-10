"""Offscreen coverage for subtitle text origins in the list and editor panels."""

from __future__ import annotations

from pathlib import Path
import unittest
from unittest.mock import patch

from tests import test_help as ui
from tests import test_stage0 as stage0
from PySide6.QtCore import QRect, QSettings, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QTextDocument
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox, QStyleOptionViewItem

from subkit.core.editor_text import editing_text
from subkit.core.export import ExportOptions, build_ass
from subkit.core.merge import MergeSettings, merge_episode
from subkit.core.text_origin import CHANGED, NEW, SAME, TextOrigin
from subkit.core.workspace import Project
from subkit.model.document import Member, Run
from subkit_app.help import HELP_ANCHORS
from subkit_app.session import EpisodeSession
from subkit_app.views.group_editor import _OriginLine
from subkit_app.views.group_table import C_CN, C_JP, C_NUM, C_TAGS, ORIGIN_ROLE, GroupFilter, GroupTableModel
from subkit_app.views.source_panel import SourcePanel


class TextOriginUI(unittest.TestCase):
    setUpClass = ui.HelpTests.__dict__["setUpClass"]
    # These are the phase-one checks: no history recorder, so no writer colours or version counts.  Tests in other
    # modules borrow setUp below and keep their recorder.
    without_history = True

    def setUp(self):
        ui.HelpTests.setUp(self)
        self.enterContext(patch.object(EpisodeSession, "request_preview"))
        self.path = Path(self.tmp.name)
        self.project = Project.create(self.path / "project", "Text changes", translation="zh-Hans")
        self.episode = self.project.add_episode("E1")
        cn = self.episode.add_source(stage0._write(self.path, "ep.zh.ass", stage0.CN_ASS),
                                     lang="zh-Hans", lane="translation", cn_cfg={"dialogue": ["Default"]})
        ja = self.episode.add_source(stage0._write(self.path, "ep.ja.srt", stage0.JP_SRT),
                                     lang="ja", lane="original")
        self.episode.document = merge_episode(self.episode.id, cn, ja, MergeSettings(filler_mode="keep")).document
        self.episode.save()
        self.saved_document = (self.episode.dir / "document.json").read_bytes()
        self.window.open_project(self.project.root)
        self.assertIsNotNone(self.window.session)
        if getattr(self, "without_history", False):
            self.session.episode.text_history.detach()

    def dispose(self):
        with patch.object(self.window, "_ask_save", return_value=QMessageBox.StandardButton.Discard):
            self.window.close_session()
        ui.HelpTests.dispose(self)

    @property
    def session(self):
        return self.window.session

    def member(self, text):
        return next(m for m in self.session.doc.members.values() if editing_text(m) == text)

    def index(self, gid, column):
        return self.window.model.index(self.window.model.row_of(gid), column)

    def mark(self, gid, column):
        mark = self.index(gid, column).data(ORIGIN_ROLE)
        return mark[0] if mark is not None else None

    def filtered_groups(self):
        proxy = self.window.proxy
        return [proxy.index(r, C_NUM).data(Qt.ItemDataRole.UserRole) for r in range(proxy.rowCount())]

    def original_only_group(self):
        doc = self.session.doc
        return next(g for g in doc.groups if g.kind == "dialogue" and not doc.members_of(g, lane="translation"))

    def list_menu(self, window):
        view = next(a.menu() for a in window.menuBar().actions() if a.text() == "视图(&W)")
        names = [a.text() for a in view.actions()]
        self.assertLess(names.index("改动记号"), names.index("观剧模式选项"))
        marks = next(a for a in view.actions() if a.text() == "改动记号")
        listing, baseline = marks.menu().actions()
        self.assertEqual(baseline.text(), "对比基准")
        all_marks, manual_marks, no_marks = listing.menu().actions()
        for action in (marks, listing, all_marks, manual_marks, no_marks):
            self.assertEqual(action.property("help_anchor"), "text-changes")
        self.assertIn("text-changes", HELP_ANCHORS)
        self.assertEqual((listing.text(), all_marks.text(), manual_marks.text(), no_marks.text()),
                         ("列表", "全部改过的行", "只标手改", "不显示"))
        return all_marks, no_marks

    def test_fresh_merge_has_no_marks_and_viewing_preserves_files(self):
        def export_bytes(episode, filename):
            ass, _ = build_ass(episode.document, episode.sources, self.project.template(), episode.dir,
                               ExportOptions(ruby=False))
            path = self.path / filename
            ass.save(path)
            return path.read_bytes()

        before = export_bytes(self.episode, "before.ass")
        self.assertIs(self.window.model.origins, self.session.origins)
        for g in self.session.doc.groups:
            for column in (C_CN, C_JP):
                self.assertIsNone(self.mark(g.id, column))
        self.window.filter_box.setCurrentText("只看改过的行")
        self.assertEqual(self.window.filter_box.currentText(), "只看改过的行")
        self.assertEqual(self.filtered_groups(), [])
        self.assertEqual(export_bytes(self.session.episode, "after.ass"), before)
        self.assertTrue(self.window.close_session())
        self.assertEqual((self.episode.dir / "document.json").read_bytes(), self.saved_document)

    def test_edit_undo_redo_updates_the_cache_signal_lanes_filter_and_tooltip(self):
        m = self.member("你好啊")
        w = self.window
        gid = m.group
        history = self.session.editor.history
        observed = []
        self.session.changed.connect(lambda touched: observed.append((touched, self.session.origins.get(m.id).status)))
        tooltip_role = Qt.ItemDataRole.ToolTipRole
        before = "翻译（简中）：你好啊\n原声（日语）：こんにちは\n"
        self.assertEqual(self.index(gid, C_CN).data(tooltip_role), before)
        w.filter_box.setCurrentText("只看改过的行")
        w._on_text(m.id, "你好")
        self.assertEqual(self.filtered_groups(), [gid])
        self.assertEqual((self.mark(gid, C_CN), self.mark(gid, C_JP), self.mark(gid, C_TAGS)), (CHANGED, None, None))
        for column in (C_CN, C_JP, C_TAGS):
            self.assertEqual(self.index(gid, column).data(tooltip_role),
                             "翻译（简中）：你好\n原声（日语）：こんにちは\n原字幕的翻译（简中）：你好啊")
        history.undo()
        self.assertEqual(self.filtered_groups(), [])
        self.assertIsNone(self.mark(gid, C_CN))
        self.assertEqual(self.index(gid, C_CN).data(tooltip_role), before)
        history.redo()
        self.assertEqual(self.filtered_groups(), [gid])
        self.assertEqual(self.mark(gid, C_CN), CHANGED)
        self.assertEqual(observed, [({gid}, CHANGED), ({gid}, SAME), ({gid}, CHANGED)])

    def test_filter_includes_added_lines_and_works_without_an_origin_cache(self):
        edited = self.member("你好啊")
        added_group = self.original_only_group()
        w = self.window
        w.filter_box.setCurrentText("只看改过的行")
        self.session.editor.add_missing_language({added_group.id: "你在听吗"}, "translation",
                                                 languages=self.project.languages)
        self.assertEqual(self.filtered_groups(), [added_group.id])
        self.assertEqual((self.mark(added_group.id, C_CN), self.mark(added_group.id, C_JP)), (NEW, None))
        self.assertEqual(self.index(added_group.id, C_JP).data(Qt.ItemDataRole.ToolTipRole).splitlines()[-1],
                         "翻译（简中）：新增的行（原字幕里没有）")
        self.session.editor.replace_text(edited.id, "你好")
        self.assertCountEqual(self.filtered_groups(), [edited.group, added_group.id])
        model = GroupTableModel(self.session.doc)
        proxy = GroupFilter()
        proxy.setSourceModel(model)
        proxy.set_mode("只看改过的行")
        self.assertEqual(proxy.rowCount(), 0)
        self.assertIsNone(model.index(model.row_of(edited.group), C_CN).data(ORIGIN_ROLE))

        self.session.editor.history.undo()
        self.assertEqual(self.filtered_groups(), [added_group.id])
        self.session.editor.history.undo()
        self.assertEqual(self.filtered_groups(), [])

    def test_tooltip_preserves_member_order_and_changed_wins_over_new_in_the_same_lane(self):
        cn = self.member("你好啊")
        jp = self.member("こんにちは")
        self.session.editor.replace_text(cn.id, "你好")
        self.session.editor.replace_text(jp.id, "こんばんは")

        def append_translation(tx):
            group = tx.group(cn.group)
            tx.add_member(Member("added", group.id, cn.lang, cn.lane, cn.role, cn.start, cn.end,
                                 runs=[Run("新行", ins="added")]))
            group.members.insert(group.members.index(cn.id), "added")

        self.session.editor.history.run("添加译文", append_translation)
        self.assertEqual((self.mark(cn.group, C_CN), self.mark(jp.group, C_JP)), (CHANGED, CHANGED))
        self.assertEqual(self.index(cn.group, C_TAGS).data(Qt.ItemDataRole.ToolTipRole).splitlines()[-3:],
                         ["翻译（简中）：新增的行（原字幕里没有）", "原字幕的翻译（简中）：你好啊",
                          "原字幕的原声（日语）：こんにちは"])

    def test_origin_changes_extend_nonempty_touched_sets_and_preserve_empty_sets(self):
        edited = self.member("你好啊")
        other = self.original_only_group()
        editor = self.session.editor
        editor.replace_text(edited.id, "你好")
        emitted = []
        self.session.changed.connect(emitted.append)

        def remove_original(tx):
            stones = tx.tombstones()
            stones[:] = [stone for stone in stones if stone.member != edited.id]

        editor.history.run("更新来源", remove_original)
        self.assertEqual(emitted[-1], set())
        self.assertIsNone(self.mark(edited.group, C_CN))
        editor.history.undo()

        def update_two_groups(tx):
            remove_original(tx)
            editor.mark_many([other.id])

        editor.history.run("更新来源和标记", update_two_groups)
        self.assertEqual(emitted[-1], {edited.group, other.id})
        self.assertIsNone(self.mark(edited.group, C_CN))
        editor.history.undo()
        self.assertEqual(emitted[-1], {edited.group, other.id})
        self.assertEqual(self.mark(edited.group, C_CN), CHANGED)

    def test_list_menu_persists_and_only_hides_the_bars(self):
        w = self.window
        m = self.member("你好啊")
        self.session.editor.replace_text(m.id, "你好")
        w.filter_box.setCurrentText("只看改过的行")
        all_marks, no_marks = self.list_menu(w)
        self.assertEqual((all_marks.isChecked(), no_marks.isChecked()), (True, False))
        tooltip = self.index(m.group, C_CN).data(Qt.ItemDataRole.ToolTipRole)
        no_marks.trigger()
        self.assertEqual((all_marks.isChecked(), no_marks.isChecked()), (False, True))
        self.assertEqual(self.settings.value("marks/list"), "off")
        self.assertIsNone(self.mark(m.group, C_CN))
        self.assertEqual(self.filtered_groups(), [m.group])
        self.assertEqual(self.index(m.group, C_CN).data(Qt.ItemDataRole.ToolTipRole), tooltip)

        self.settings.sync()
        restored = QSettings(self.settings.fileName(), QSettings.Format.IniFormat)
        with patch("subkit_app.mainwindow.QSettings", return_value=restored):
            other_window = ui.mw.MainWindow()
        self.addCleanup(other_window.deleteLater)
        self.addCleanup(other_window.close)
        all_restored, off_restored = self.list_menu(other_window)
        self.assertEqual((all_restored.isChecked(), off_restored.isChecked()), (False, True))
        with patch.object(w, "_ask_save", return_value=QMessageBox.StandardButton.Discard):
            w.close_project()
        other_window.open_project(self.project.root)
        self.assertEqual(other_window.model.list_marks_mode, "off")
        all_restored.trigger()
        self.assertEqual((all_restored.isChecked(), off_restored.isChecked()), (True, False))
        self.assertEqual(restored.value("marks/list"), "all")
        self.assertEqual(other_window.model.list_marks_mode, "all")

    def test_delegate_paints_only_the_expected_solid_or_dashed_pixels(self):
        cn = self.member("你好啊")
        self.session.editor.replace_text(cn.id, "你好")
        added = self.original_only_group()
        self.session.editor.add_missing_language({added.id: "新增"}, "translation",
                                                 languages=self.project.languages)
        table = self.window.table
        model = self.window.model
        option = QStyleOptionViewItem()
        option.rect = QRect(2, 3, 60, 23)  # 19 px inside the insets, including a final 1 px dash
        option.widget = table

        def render(gid, column, marks):
            model.list_marks_mode = "all" if marks else "off"
            image = QImage(64, 28, QImage.Format.Format_RGB32)
            image.fill(QColor("white"))
            painter = QPainter(image)
            try:
                delegate = table.itemDelegateForColumn(column)
                delegate.paint(painter, option, self.index(gid, column))
            finally:
                painter.end()
            return image

        self.assertIs(table.itemDelegateForColumn(C_CN), table.itemDelegateForColumn(C_JP))
        mark_color = QColor("#7A9CC6")
        for gid, column, rows in ((cn.group, C_CN, range(5, 24)),
                                  (added.id, C_CN, (5, 6, 7, 11, 12, 13, 17, 18, 19, 23)),
                                  (cn.group, C_JP, ())):
            with self.subTest(gid=gid, column=column):
                marked, plain = render(gid, column, True), render(gid, column, False)
                expected = {(x, y) for x in range(2, 5) for y in rows}
                observed = {(x, y) for x in range(64) for y in range(28)
                            if marked.pixel(x, y) != plain.pixel(x, y)}
                self.assertEqual(observed, expected)
                self.assertTrue(all(marked.pixelColor(x, y) == mark_color for x, y in expected))

    def test_editor_origin_opens_source_without_taking_focus_and_tracks_undo(self):
        w = self.window
        cn = self.member("你好啊")
        w.select_group(cn.group, seek=False)
        jp_label = w.editor.jp_origin
        edit = dict(w.editor.cn_edits)[cn.id]
        label = edit.parentWidget().findChild(_OriginLine)
        self.assertTrue(label.isHidden())
        self.assertTrue(jp_label.isHidden())

        w.dock_source.hide()
        edit.setFocus()
        edit.selectAll()
        edit.insertPlainText("你好")
        QTest.keyClick(edit, Qt.Key.Key_Return)
        self.app.processEvents()
        self.assertIs(dict(w.editor.cn_edits)[cn.id], edit)
        self.assertTrue(edit.hasFocus())
        self.assertFalse(label.isHidden())
        self.assertEqual(label.text(), "原字幕：你好啊")
        self.assertEqual(label.toolTip(), "原字幕：你好啊")
        self.assertEqual(label.focusPolicy(), Qt.FocusPolicy.NoFocus)
        self.assertTrue(jp_label.isHidden())

        revision = self.session.doc.revision
        QTest.mouseClick(label, Qt.MouseButton.LeftButton)
        self.app.processEvents()
        self.assertTrue(w.dock_source.isVisible())
        self.assertTrue(w.dock_source.toggleViewAction().isChecked())
        self.assertEqual(self.session.doc.revision, revision)
        self.assertEqual((self.episode.dir / "document.json").read_bytes(), self.saved_document)
        self.assertTrue(edit.hasFocus())
        self.assertEqual(w.current_gid, cn.group)
        self.assertEqual(w.source.toPlainText().splitlines()[:3],
                         ["翻译（简中） · 改过", "现在：你好", "原字幕：你好啊"])

        self.session.editor.history.undo()
        self.assertTrue(label.isHidden())
        self.assertTrue(edit.hasFocus())
        self.assertNotIn("现在：", w.source.toPlainText())
        self.session.editor.history.redo()
        self.assertFalse(label.isHidden())
        self.assertEqual(label.text(), "原字幕：你好啊")

    def test_editor_origin_labels_stay_with_each_input_and_skip_songs(self):
        w = self.window
        cn = self.member("你好啊")
        jp = self.member("こんにちは")
        editor = self.session.editor
        w.select_group(cn.group, seek=False)

        def add_translation(tx):
            group = tx.group(cn.group)
            tx.add_member(Member("s2-added", group.id, cn.lang, cn.lane, cn.role, cn.start, cn.end,
                                 runs=[Run("第二条译文", ins="s2-added")]))
            group.members.append("s2-added")

        editor.history.run("添加译文", add_translation)
        editor.replace_text(jp.id, "こんばんは")
        self.app.processEvents()
        labels = {mid: edit.parentWidget().findChild(_OriginLine) for mid, edit in w.editor.cn_edits}
        self.assertTrue(labels[cn.id].isHidden())
        self.assertEqual(labels["s2-added"].text(), "新增的行（原字幕里没有）")
        self.assertFalse(labels["s2-added"].isHidden())
        self.assertEqual(w.editor.jp_origin.text(), "原字幕：こんにちは")
        self.assertFalse(w.editor.jp_origin.isHidden())

        editor.convert_to_song([cn.group], "IN")
        self.app.processEvents()
        self.assertEqual(self.session.doc.group(cn.group).kind, "song")
        self.assertTrue(w.editor.jp_origin.isHidden())
        self.assertTrue(all(edit.parentWidget().findChild(_OriginLine).isHidden()
                            for _mid, edit in w.editor.cn_edits))

    def test_editor_origin_elides_to_real_width_and_recovers_full_text(self):
        widget = _OriginLine()
        self.addCleanup(widget.deleteLater)
        self.addCleanup(widget.close)
        widget.resize(95, 30)
        original = "あいうえおかきくけこさしすせそ"
        widget.set_origin(TextOrigin(CHANGED, original, "source"))
        self.app.processEvents()
        full = "原字幕：" + original
        self.assertEqual(widget.toolTip(), full)
        expected = widget.fontMetrics().elidedText(full, Qt.TextElideMode.ElideRight,
                                                  widget.contentsRect().width())
        self.assertEqual(widget.text(), expected)
        self.assertTrue(widget.text().endswith("…"))
        widget.resize(500, 30)
        self.app.processEvents()
        self.assertEqual(widget.text(), full)
        self.assertEqual(widget.toolTip(), full)
        widget.set_origin(TextOrigin(CHANGED, "<b>引用</b> & 原文", "source"))
        tooltip = QTextDocument()
        tooltip.setHtml(widget.toolTip())
        self.assertEqual(tooltip.toPlainText(), "原字幕：<b>引用</b> & 原文")
        self.assertEqual(widget.text(), tooltip.toPlainText())

    def test_source_comparison_comes_first_with_styled_and_escaped_pieces(self):
        w = self.window
        cn = self.member("你好啊")
        editor = self.session.editor

        def add_translation(tx):
            group = tx.group(cn.group)
            tx.add_member(Member("s3-added", group.id, cn.lang, cn.lane, cn.role, cn.start, cn.end,
                                 runs=[Run("新增<&>", ins="s3-added")]))
            group.members.insert(group.members.index(cn.id), "s3-added")

        w.select_group(cn.group, seek=False)
        self.assertIsNotNone(editor.hide_range(cn.id, 0, 1))
        editor.replace_text(cn.id, "好<&>")
        editor.history.run("添加译文", add_translation)
        panel = w.source
        self.assertEqual(panel.toPlainText().splitlines()[:5],
                         ["翻译（简中） · 新增", "现在：新增<&>",
                          "翻译（简中） · 改过", "现在：好<&>", "原字幕：你好啊"])
        self.assertTrue(panel.toPlainText().endswith("绿色下划线：打进去的字。"))
        for text, colour, underline, strike in (("新增<&>", "#1a7f37", True, False),
                                               ("你", "#b35900", True, False),
                                               ("啊", "#cf222e", False, True)):
            with self.subTest(text=text):
                fmt = panel.document().find(text).charFormat()
                self.assertEqual(fmt.foreground().color().name(), colour)
                self.assertEqual(fmt.fontUnderline(), underline)
                self.assertEqual(fmt.fontStrikeOut(), strike)
        with patch.object(panel, "setHtml", wraps=panel.setHtml) as set_html:
            panel.show_group(self.session.doc.group(cn.group))
        raw = set_html.call_args.args[0]
        index = raw.index("【原声原文 ")
        comparison = raw[:index]
        self.assertIn(
            "<strong>翻译（简中） · 新增</strong><br>现在："
            "<span style='color:#1a7f37;text-decoration:underline'>新增&lt;&amp;&gt;</span></p>", comparison)
        self.assertIn(
            "<strong>翻译（简中） · 改过</strong><br>现在："
            "好<span style='color:#1a7f37;text-decoration:underline'>&lt;&amp;&gt;</span><br>"
            "原字幕：<span style='color:#b35900;text-decoration:underline'>你</span>"
            "好<span style='color:#cf222e;text-decoration:line-through'>啊</span></p>", comparison)
        self.assertIn("<a href='g:", raw[index:])

    def test_source_comparison_for_copy_has_plain_original(self):
        member = self.member("你好啊")
        editor = self.session.editor
        copied_gid, = editor.duplicate_groups([member.group])
        copied_group = self.session.doc.group(copied_gid)
        copied = self.session.doc.members_of(copied_group, lane="translation")[0]
        editor.replace_text(copied.id, "你好")
        self.window.select_group(copied_gid, seek=False)
        self.assertEqual(self.session.origins.get(copied.id).basis, "copy")
        panel = self.window.source
        with patch.object(panel, "setHtml", wraps=panel.setHtml) as set_html:
            panel.show_group(copied_group)
        self.assertIn("<br>原字幕：你好啊</p>", set_html.call_args.args[0])

    def test_source_html_for_unchanged_group_matches_listing_without_origins(self):
        member = self.member("你好啊")
        group = self.session.doc.group(member.group)
        panel = self.window.source
        self.assertIs(panel.origins, self.session.origins)
        without_origins = SourcePanel()
        self.addCleanup(without_origins.deleteLater)
        without_origins.set_data(self.session.doc, self.episode.sources)
        with patch.object(panel, "setHtml") as actual, patch.object(without_origins, "setHtml") as baseline:
            panel.show_group(group)
            without_origins.show_group(group)
        self.assertEqual(actual.call_args.args, baseline.call_args.args)
        self.assertIn("【翻译原文 ", actual.call_args.args[0])
        self.assertIn("红色删除线：已删除。点时间跳到那一组。</p></div>", actual.call_args.args[0])
