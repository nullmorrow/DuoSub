"""Watch-mode text changes through the Qt menus, geometry and playback keys."""

from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

from tests import test_text_origin_ui as fixtures
from PySide6.QtCore import QPointF, QSettings, Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtTest import QTest

from subkit.ass import AssDocument
from subkit.core.layout_index import LineGeom, Rect
from subkit_app.watch import OV_CHANGE_MARKS, OV_PAUSE_BORDER, OV_SELECT, ass_rgb, quad_event


class TextOriginWatch(unittest.TestCase):
    setUpClass = fixtures.TextOriginUI.__dict__["setUpClass"]
    dispose = fixtures.TextOriginUI.dispose
    session = fixtures.TextOriginUI.session
    member = fixtures.TextOriginUI.member
    original_only_group = fixtures.TextOriginUI.original_only_group

    def setUp(self):
        fixtures.TextOriginUI.setUp(self)
        self.session.episode.text_history.detach()  # Exercise the phase-one overlay without a recorder.

    def prepare_video(self, *, edit=True):
        w = self.window
        self.watch, self.player = w.watch, w.player
        self.player.osd = {"w": 1920, "h": 1080}
        self.player.duration = 20.0
        self.player._autohide = False
        self.player._hide_timer = QTimer(self.player)
        self.player.pause = Mock()
        self.player.play = Mock()
        self.watch.ass = AssDocument()
        self.cn = self.member("你好啊")
        self.jp = self.member("こんにちは")
        self.other = self.original_only_group()
        if edit:
            self.session.editor.replace_text(self.cn.id, "你好")
            self.session.editor.add_missing_language({self.other.id: "新增"}, "translation",
                                                     languages=self.project.languages)
            added = self.session.doc.members_of(self.other, lane="translation")[0]
            self.add_line(3, added, Rect(300, 150, 658, 178), end=800)
        self.quads = (((800, 900), (998, 918), (997, 940), (800, 922)),
                      ((809, 925), (942, 936), (941, 954), (808, 943)))
        self.add_line(0, self.cn, Rect(800, 900, 998, 954), quads=self.quads)
        self.add_line(1, self.jp, Rect(500, 980, 690, 1008))
        self.add_line(2, self.cn, Rect(810, 876, 910, 894), kind="ruby")
        self.player.time = 1.0

    def add_line(self, index, member, box, *, end=600, kind="base", quads=()):
        self.watch.geo[index] = LineGeom(index, member.id, member.group, kind, 0, box, quads=quads)
        self.watch._starts = sorted([*self.watch._starts, (100, end, index)])
        self.watch._max_dur = max(self.watch._max_dur, end - 100)

    def menu(self, window):
        view = next(a.menu() for a in window.menuBar().actions() if a.text() == "视图(&W)")
        options = next(a.menu() for a in view.actions() if a.text() == "观剧模式选项")
        marks, color, step = options.actions()[-3:]
        self.assertEqual((marks.text(), color.text(), step.text()), ("改动记号", "改动框颜色…", "←／→ 只走改过的行"))
        styles = marks.menu().actions()
        self.assertEqual([a.text() for a in styles], ["不显示", "小标", "角上小圆点", "绿色方框"])
        for a in (marks, color, step, *styles):
            self.assertEqual(a.property("help_anchor"), "text-changes")
        return styles, color

    def mark_calls(self):
        return [call.args[1] for call in self.player.overlay.call_args_list if call.args[0] == OV_CHANGE_MARKS]

    def cleared(self):
        return [call.args[0] for call in self.player.clear_overlay.call_args_list].count(OV_CHANGE_MARKS)

    def test_fresh_merge_renders_no_marks_in_any_style(self):
        self.prepare_video(edit=False)
        self.window.act_watch2.trigger()
        self.watch.set_selected(self.cn.group)
        styles, _ = self.menu(self.window)
        for action in styles:
            action.trigger()
            self.assertEqual(self.mark_calls(), [])
            self.assertEqual(self.watch._change_badges, [])

    def test_badges_mark_every_changed_line_on_screen_playing_or_paused(self):
        self.prepare_video()
        w = self.window
        w.act_watch2.trigger()                 # F10, paused, nothing selected
        self.watch.set_selected(None)
        background, text, new_background, new_text = self.mark_calls()[-1].splitlines()
        for bg in (background, new_background):
            self.assertIn(r"\1c&H4EA42D&", bg)
            self.assertIn(" b ", bg)
        self.assertIn(r"\fs24", text)
        self.assertIn(r"\1c&HFFFFFF&", text)
        self.assertTrue(text.endswith("}改"))
        self.assertTrue(new_text.endswith("}新"))
        new_id = self.session.doc.members_of(self.other, lane="translation")[0].id
        changed, added = self.watch._change_badges
        self.assertEqual((changed.member_id, added.member_id), (self.cn.id, new_id))
        self.assertGreater(changed.rect.x0, 998)
        self.assertEqual([changed.tip, added.tip], ["原字幕：你好啊", "新增的行（原字幕里没有）"])
        payload, published = self.mark_calls()[-1], len(self.mark_calls())

        # Selecting a group, switching to F11 and playing change nothing: the badges follow the lines on screen.
        self.watch.set_selected(self.cn.group)
        w.act_watch.trigger()
        self.player.paused = False
        self.player.pauseChanged.emit(False)
        self.watch.on_time(self.player.time)
        self.assertEqual(len(self.mark_calls()), published)
        self.assertEqual([b.member_id for b in self.watch._change_badges], [self.cn.id, new_id])
        self.player.time = 6.0                 # the changed line ends here; the new line stays
        self.watch.on_time(self.player.time)
        self.assertEqual([b.member_id for b in self.watch._change_badges], [new_id])
        self.assertEqual(self.mark_calls()[-1].splitlines(), payload.splitlines()[2:])
        cleared = self.cleared()
        self.player.time = 8.0                 # no changed line on screen
        self.watch.on_time(self.player.time)
        self.assertEqual(self.watch._change_badges, [])
        self.assertEqual(self.cleared(), cleared + 1)

    def test_badge_flips_hovers_and_consumes_mouse_clicks(self):
        self.prepare_video()
        self.window.act_watch2.trigger()
        self.watch.geo[0] = LineGeom(0, self.cn.id, self.cn.group, "base", 0, Rect(1740, 904, 1910, 945))
        self.watch.set_selected(self.cn.group)
        mark = next(b for b in self.watch._change_badges if b.member_id == self.cn.id)
        badge, tip = mark.rect, mark.tip
        self.assertLess(badge.x1, 1740)
        p = QPointF(badge.cx, badge.cy)
        left = Qt.MouseButton.LeftButton
        mods = Qt.KeyboardModifier.NoModifier
        with patch("subkit_app.watch.QToolTip") as tooltip, patch.object(self.watch, "_geometry_now") as measure:
            tooltip.text.return_value = tip
            self.player.mouseMoved.emit(p, Qt.MouseButton.NoButton, mods)
            tooltip.showText.assert_called_once_with(self.watch._global(p), "原字幕：你好啊", self.player)
            for button in (left, Qt.MouseButton.RightButton):
                self.player.mousePressed.emit(p, button, mods)
                self.player.mouseReleased.emit(p, button, mods)
                self.assertEqual(self.watch.selected, self.cn.group)
                self.assertFalse(self.watch._single.isActive())
                self.assertIsNone(self.watch.drag)
            self.player.mouseDoubleClicked.emit(p, left, mods)
            self.assertTrue(self.window.watch_mode)
            self.player.mouseLeft.emit()
            tooltip.hideText.assert_called_once()
            measure.assert_not_called()
        self.player.play.assert_not_called()

        # A second subtitle may overlap this badge. Its actual outline still wins the click.
        original_box = Rect(badge.x0, badge.y0, badge.x1, badge.y1)
        self.watch.geo[1] = LineGeom(1, self.jp.id, self.jp.group, "base", 0, original_box)
        self.player.mousePressed.emit(p, left, mods)
        self.assertEqual(self.watch.drag["member"], self.jp.id)
        self.player.mouseReleased.emit(p, left, mods)

    def test_dot_and_frame_playback_use_base_geometry_and_skip_duplicate_updates(self):
        self.prepare_video()
        w = self.window
        self.watch.set_selected(None)
        self.player.paused = False
        w.act_watch.trigger()
        styles, _ = self.menu(w)
        with patch.object(self.watch, "request_geometry") as request:
            before = len(self.mark_calls())       # the default badges already draw while playing
            styles[2].trigger()
            first = self.mark_calls()[-1].splitlines()
            self.assertEqual(len(first), 2)         # changed translation and new translation
            self.assertTrue(first[0].endswith(r"{\p0}"))
            self.assertIn("m 796.0 900.0 b ", first[0])    # 10 px diameter, right edge 4 px outside
            self.assertIn("m 296.0 150.0 b ", first[1])
            self.watch.on_time(self.player.time)
            self.watch.redraw()
            self.assertEqual(len(self.mark_calls()), before + 1)
            styles[3].trigger()
            mapper = self.watch._mapper()
            expected = [quad_event([mapper.to_osd(*p) for p in q], color=ass_rgb("#2DA44E"))
                        for q in (*self.quads, self.watch.geo[3].quad)]
            self.assertEqual(self.mark_calls()[-1].splitlines(), expected)
            self.assertEqual(len(self.mark_calls()), before + 2)
            self.player.time = 6.0                # the old line ends at this exact position
            self.watch.on_time(self.player.time)
            self.assertEqual(self.mark_calls()[-1].splitlines(), expected[-1:])
            self.player.time = 8.0
            self.watch.on_time(self.player.time)
            self.watch.on_time(self.player.time)
            self.assertEqual(self.cleared(), 1)
            request.assert_not_called()

    def test_frame_draw_order_and_no_marks_in_transform_or_edit_mode(self):
        self.prepare_video()
        w = self.window
        self.menu(w)[0][3].trigger()
        self.watch.set_selected(self.cn.group)
        self.assertEqual(self.mark_calls(), [])
        w.act_watch2.trigger()
        ids = [call.args[0] for call in self.player.overlay.call_args_list]
        self.assertLess(OV_PAUSE_BORDER, OV_CHANGE_MARKS)
        self.assertLess(OV_CHANGE_MARKS, OV_SELECT)
        self.assertLess(ids.index(OV_CHANGE_MARKS), ids.index(OV_SELECT, ids.index(OV_CHANGE_MARKS)))
        with patch.object(self.watch, "_draw_transform"):
            self.watch.transform = Mock()
            self.watch.redraw()
            self.assertEqual(self.cleared(), 1)
            self.watch.finish_transform()
        self.assertEqual(len(self.mark_calls()), 2)
        w.act_watch2.trigger()
        self.assertFalse(w.watch_mode)
        self.assertEqual(self.cleared(), 2)
        self.assertEqual(len(self.mark_calls()), 2)

    def test_edit_undo_redo_refresh_the_overlay_before_a_new_preview(self):
        self.prepare_video(edit=False)
        self.window.act_watch2.trigger()
        self.window.select_group(self.cn.group, seek=False)
        self.assertEqual(self.mark_calls(), [])
        self.session.editor.replace_text(self.cn.id, "你好")
        self.assertEqual(len(self.mark_calls()), 1)
        self.session.editor.history.undo()
        self.assertEqual(self.cleared(), 1)
        self.session.editor.history.redo()
        self.assertEqual(len(self.mark_calls()), 2)
        self.assertEqual(self.mark_calls()[0], self.mark_calls()[1])

    def test_colors_apply_immediately_reject_conflicts_and_persist_with_style(self):
        self.prepare_video()
        w = self.window
        styles, color = self.menu(w)
        self.assertEqual([a.isChecked() for a in styles], [False, True, False, False])
        rejection = "这个颜色和字幕外框、拖动预览、画面边框或手改／来源不详记号的颜色相同，请换一个。"
        with patch("PySide6.QtWidgets.QColorDialog.getColor", return_value=QColor("#ffd700")):
            color.trigger()
        self.assertEqual(w.statusBar().currentMessage(), rejection)
        w.act_watch.trigger()
        styles[3].trigger()
        w._apply_frame_color("#a12b34")
        w._apply_pause_border_color("#ab12c4")
        before = self.mark_calls()
        for hex_rgb in ("#A12B34", "#ffd700", "#AB12c4"):
            with self.subTest(hex_rgb=hex_rgb), patch("PySide6.QtWidgets.QColorDialog.getColor",
                                                    return_value=QColor(hex_rgb)) as chooser:
                self.player.message.reset_mock()
                color.trigger()
                chooser.assert_called_once_with(QColor("#2DA44E"), w, "改动框颜色")
                self.player.message.assert_called_once_with(rejection)
                self.assertIsNone(self.settings.value("watch/change_mark_color"))
                self.assertEqual(self.mark_calls(), before)
        with patch("PySide6.QtWidgets.QColorDialog.getColor", return_value=QColor("#196c39")):
            color.trigger()
        self.assertEqual(self.settings.value("watch/change_mark_color"), "#196C39")
        self.assertEqual(self.settings.value("watch/change_marks"), "frame")
        self.assertIn(r"\3c&H396C19&", self.mark_calls()[-1])
        with patch("PySide6.QtWidgets.QColorDialog.getColor", return_value=QColor()):
            color.trigger()
        self.assertEqual(w.watch.change_mark_color, ass_rgb("#196C39"))
        styles[0].trigger()
        self.assertEqual(self.cleared(), 1)
        styles[3].trigger()

        self.settings.sync()
        restored = QSettings(self.settings.fileName(), QSettings.Format.IniFormat)
        with patch("subkit_app.mainwindow.QSettings", return_value=restored):
            other = fixtures.ui.mw.MainWindow()
        self.addCleanup(other.deleteLater)
        self.addCleanup(other.close)
        self.assertEqual([a.isChecked() for a in self.menu(other)[0]], [False, False, False, True])
        self.assertEqual(other.watch.change_mark_color, ass_rgb("#196C39"))

        restored.setValue("watch/change_marks", "selected")      # what 0.34.7 stored for the badge style
        restored.sync()
        with patch("subkit_app.mainwindow.QSettings", return_value=restored):
            old = fixtures.ui.mw.MainWindow()
        self.addCleanup(old.deleteLater)
        self.addCleanup(old.close)
        self.assertEqual(old.watch.change_marks, "badge")
        self.assertEqual([a.isChecked() for a in self.menu(old)[0]], [False, True, False, False])


    def step_action(self):
        return self.window.action_hub.action("watch.step_changed")

    def test_step_changed_defaults_off_and_persists(self):
        action = self.step_action()
        self.assertTrue(action.isCheckable())
        self.assertFalse(action.isChecked())
        action.trigger()
        self.assertTrue(self.settings.value("watch/step_changed", type=bool))
        self.settings.sync()
        restored = QSettings(self.settings.fileName(), QSettings.Format.IniFormat)
        with patch("subkit_app.mainwindow.QSettings", return_value=restored):
            other = fixtures.ui.mw.MainWindow()
        self.addCleanup(other.deleteLater)
        self.addCleanup(other.close)
        self.assertTrue(other.action_hub.action("watch.step_changed").isChecked())
        action.trigger()
        self.assertFalse(self.settings.value("watch/step_changed", type=bool))

    def test_watch_arrows_play_changed_dialogue_new_dialogue_and_changed_sign(self):
        self.prepare_video()
        w, doc = self.window, self.session.doc
        editor = self.session.editor
        unchanged = next(g for g in doc.groups if doc.group_time(g)[0] == 3100)
        song = next(g for g in doc.groups if doc.group_time(g)[0] == 6600)
        hidden = self.member("再见")
        sign = next(g for g in doc.groups if g.kind == "sign")
        editor.convert_to_song([song.id], "IN")
        editor.replace_text(song.members[0], "歌詞")
        editor.replace_text(hidden.id, "明天见")
        editor.hide_many([hidden.group])
        editor.replace_text(sign.members[0], "店铺招牌")
        self.step_action().trigger()

        for mode in (w.act_watch2, w.act_watch):
            with self.subTest(mode=mode.text()):
                mode.trigger()
                w.activateWindow()
                self.player.setFocus()
                self.app.processEvents()
                w.select_group(unchanged.id)
                self.player.time = 19.0  # the next stop comes from document order
                for key, gid in ((Qt.Key.Key_Right, self.other.id), (Qt.Key.Key_Right, sign.id)):
                    self.player.seek.reset_mock()
                    self.player.play.reset_mock()
                    QTest.keyClick(self.player, key)
                    self.assertEqual(w.current_gid, gid)
                    self.player.seek.assert_called_once_with(doc.group_time(doc.group(gid))[0] / 1000 - 0.5)
                    self.player.play.assert_called_once_with()
                self.player.message.reset_mock()
                self.player.seek.reset_mock()
                self.player.play.reset_mock()
                QTest.keyClick(self.player, Qt.Key.Key_Right)
                self.player.message.assert_called_once_with("后面没有改过的行")
                self.assertEqual(w.current_gid, sign.id)
                self.player.seek.assert_not_called()
                self.player.play.assert_not_called()
                w.select_group(unchanged.id)
                self.player.time = 0.0  # the previous stop also comes from document order
                QTest.keyClick(self.player, Qt.Key.Key_Left)
                self.assertEqual(w.current_gid, self.cn.group)
                self.player.message.reset_mock()
                self.player.seek.reset_mock()
                self.player.play.reset_mock()
                QTest.keyClick(self.player, Qt.Key.Key_Left)
                self.player.message.assert_called_once_with("前面没有改过的行")
                self.assertEqual(w.current_gid, self.cn.group)
                self.player.seek.assert_not_called()
                self.player.play.assert_not_called()

    def test_no_selection_uses_playhead_and_empty_stops_show_both_messages(self):
        self.prepare_video(edit=False)
        w = self.window
        self.step_action().trigger()
        w.act_watch2.trigger()
        w.current_gid = None
        for direction, message in ((1, "后面没有改过的行"), (-1, "前面没有改过的行")):
            self.player.message.reset_mock()
            w._play_neighbour(direction)
            self.player.message.assert_called_once_with(message)
            self.assertIsNone(w.current_gid)
        self.player.seek.assert_not_called()
        self.player.play.assert_not_called()

        self.session.editor.replace_text(self.cn.id, "你好")
        sign = next(g for g in self.session.doc.groups if g.kind == "sign")
        self.session.editor.replace_text(sign.members[0], "店铺招牌")
        for direction, expected in ((-1, self.cn.group), (1, sign.id)):
            w.current_gid = None
            self.player.time = 1.0  # a start at exactly the playhead is on the ← side
            w._play_neighbour(direction)
            self.assertEqual(w.current_gid, expected)

    def test_option_off_edit_arrows_page_keys_space_and_replay_keep_existing_routes(self):
        self.prepare_video()
        w, doc = self.window, self.session.doc
        unchanged = next(g for g in doc.groups if doc.group_time(g)[0] == 3100)
        w.act_watch2.trigger()
        w.select_group(self.cn.group)
        w.action_hub.action("play.next_group").trigger()
        self.assertEqual(w.current_gid, unchanged.id)

        self.step_action().trigger()
        w.action_hub.action("nav.prev").trigger()
        self.assertEqual(w.current_gid, self.cn.group)
        w.action_hub.action("nav.next").trigger()
        self.assertEqual(w.current_gid, unchanged.id)

        self.watch.ass = None
        w.act_step_playback.setChecked(True)
        w.select_group(self.cn.group)
        self.player.paused, self.player.time = True, 2.96
        w.activateWindow()
        self.player.setFocus()
        self.app.processEvents()
        QTest.keyClick(self.player, Qt.Key.Key_Space)
        self.assertEqual(w._step_select_gid, unchanged.id)

        w.select_group(unchanged.id)
        self.player.time = doc.group_time(unchanged)[1] / 1000 + 0.1
        self.player.seek.reset_mock()
        w.action_hub.action("play.prev_group").trigger()
        self.player.seek.assert_called_once_with(3.1)
        self.assertEqual(w.current_gid, unchanged.id)

        w.act_watch2.trigger()
        w.select_group(self.cn.group)
        w.activateWindow()
        self.player.setFocus()
        self.app.processEvents()
        QTest.keyClick(self.player, Qt.Key.Key_Right, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(w.current_gid, unchanged.id)
