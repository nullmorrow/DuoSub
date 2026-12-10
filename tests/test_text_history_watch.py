"""Offscreen coverage for writer-specific marks in the F10 and F11 overlays."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from PySide6.QtCore import QPointF, Qt, QUrl
from PySide6.QtGui import QColor

from subkit.core.layout_index import LineGeom, Rect
from tests import test_text_origin_ui as fixtures
from tests import test_text_origin_watch as watch_fixtures


GREEN = "&H4EA42D&"
AMBER = "&H2B82D9&"
GREY = "&HA6A09A&"


class TextHistoryWatch(unittest.TestCase):
    setUpClass = fixtures.TextOriginUI.__dict__["setUpClass"]
    dispose = fixtures.TextOriginUI.dispose
    session = fixtures.TextOriginUI.session
    member = fixtures.TextOriginUI.member
    original_only_group = fixtures.TextOriginUI.original_only_group
    prepare_video = watch_fixtures.TextOriginWatch.prepare_video
    add_line = watch_fixtures.TextOriginWatch.add_line
    mark_calls = watch_fixtures.TextOriginWatch.mark_calls
    cleared = watch_fixtures.TextOriginWatch.cleared

    def setUp(self):
        fixtures.TextOriginUI.setUp(self)
        self.prepare_video(edit=False)
        self.history = self.session.episode.text_history
        self.assertIs(self.history, self.session.editor.history.recorder)

    def write(self, text, *, by, **writer):
        editor = self.session.editor
        with editor.writing(by=by, **writer):
            editor.replace_text(self.cn.id, text)

    def payload(self, style):
        self.watch.change_marks = style
        self.watch.redraw()
        return self.mark_calls()[-1]

    def hover(self, expected):
        (badge,) = self.watch._change_badges
        point = QPointF(badge.rect.cx, badge.rect.cy)
        with patch("subkit_app.watch.QToolTip") as tooltip:
            self.player.mouseMoved.emit(point, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
            tooltip.showText.assert_called_once_with(self.watch._global(point), expected, self.player)
        self.player.mouseLeft.emit()

    def test_changed_frames_match_writer_width_color_and_sheared_dash_path(self):
        self.write("你好", by="tool")
        self.window.act_watch2.trigger()
        quad = ((100, 100), (140, 110), (142, 128), (102, 118))
        self.watch.geo[0] = LineGeom(0, self.cn.id, self.cn.group, "base", 0, Rect(100, 100, 142, 128),
                                     quads=(quad,))
        solid = "m 100.0 100.0 l 140.0 110.0 l 142.0 128.0 l 102.0 118.0"
        dashed = ("m 103.3 100.8 l 116.7 104.2 m 123.3 105.8 l 136.7 109.2 "
                  "m 140.3 113.0 l 141.7 125.0 m 138.7 127.2 l 125.3 123.8 "
                  "m 118.7 122.2 l 105.3 118.8 m 101.7 115.0 l 100.3 103.0")
        for state, color, border, path in (
            (None, GREEN, 2, solid),
            ("tool", GREEN, 2, solid),
            ("restore", GREEN, 2, solid),
            ("manual", GREEN, 4, solid),
            ("unknown", GREY, 2, solid),
            ("before_history", GREY, 2, solid),
            ("manual_overwritten", AMBER, 1.5, dashed),
        ):
            with self.subTest(state=state), patch.object(self.history, "mark_state", return_value=state):
                expected = (rf"{{\an7\pos(0,0)\bord{border}\shad0\1c{color}\1a&HFF&\3c{color}\p1}}"
                            + path + r"{\p0}")
                self.assertEqual(self.payload("frame"), expected)

        self.watch.change_mark_color = "&H396C19&"
        with patch.object(self.history, "mark_state", return_value="manual"):
            self.assertIn(r"\bord4\shad0\1c&H396C19&\1a&HFF&\3c&H396C19&", self.payload("frame"))

    def test_badge_and_dot_match_writer_label_color_size_and_ring(self):
        self.write("你好", by="tool")
        self.window.act_watch.trigger()  # F11
        self.watch.set_selected(self.cn.group)
        for state, color, label, width, text_x, top_right in (
            (None, GREEN, "改", 34, 1019, 1029.2),
            ("tool", GREEN, "改", 34, 1019, 1029.2),
            ("restore", GREEN, "改", 34, 1019, 1029.2),
            ("manual", AMBER, "手改", 58, 1031, 1053.2),
            ("unknown", GREY, "改", 34, 1019, 1029.2),
            ("before_history", GREY, "改", 34, 1019, 1029.2),
            ("manual_overwritten", AMBER, "被覆盖", 82, 1043, 1077.2),
        ):
            with self.subTest(state=state), patch.object(self.history, "mark_state", return_value=state):
                bg, text = self.payload("badge").splitlines()
                (badge,) = self.watch._change_badges
                self.assertEqual(badge.rect, Rect(1002, 900, 1002 + width, 934))
                self.assertTrue(bg.startswith(
                    rf"{{\an7\pos(0,0)\bord0\shad0\1c{color}\1a&H00&\p1}}"
                    f"m 1008.8 900.0 l {top_right:.1f} 900.0 b "))
                self.assertEqual(text, rf"{{\an5\pos({text_x}.0,917.0)\fnMicrosoft YaHei"
                                       rf"\fs24\bord0\shad0\1c&HFFFFFF&\1a&H00&}}{label}")

                if state == "manual_overwritten":
                    start = (r"{\an7\pos(0,0)\bord1.5\shad0\1c&H2B82D9&\1a&HFF&\3c&H2B82D9&\3a&H00&\p1}"
                             "m 794.5 900.0 b 794.5 898.1 792.9 896.5 791.0 896.5 ")
                else:
                    start = (rf"{{\an7\pos(0,0)\bord0\shad0\1c{color}\1a&H00&\p1}}"
                             "m 796.0 900.0 b 796.0 897.2 793.8 895.0 791.0 895.0 ")
                self.assertTrue(self.payload("dot").startswith(start))

    def test_wide_badge_flips_only_when_its_actual_width_would_leave_frame(self):
        self.write("你好", by="manual")
        self.write("您好", by="tool")
        self.window.act_watch2.trigger()
        self.watch.geo[0] = LineGeom(0, self.cn.id, self.cn.group, "base", 0, Rect(1700, 900, 1850, 934))
        self.watch.set_selected(self.cn.group)
        (badge,) = self.watch._change_badges
        self.assertEqual(badge.rect, Rect(1614, 900, 1696, 934))
        self.assertTrue(self.mark_calls()[-1].endswith(r"\1a&H00&}被覆盖"))

    def test_new_line_keeps_writer_color_with_dashed_frame_and_one_character_badge(self):
        editor = self.session.editor
        with editor.writing(by="manual"):
            editor.add_missing_language({self.other.id: "新增"}, "translation", languages=self.project.languages)
        added = self.session.doc.members_of(self.other, lane="translation")[0]
        self.assertEqual(self.history.mark_state(added), "manual")
        self.add_line(3, added, Rect(300, 150, 336, 162), end=800)
        self.window.act_watch2.trigger()
        self.watch.set_selected(self.other.id)
        for state, frame, color in (
            ("manual", r"\bord2\shad0\1c&H4EA42D&\1a&HFF&\3c&H4EA42D&", AMBER),
            ("unknown", r"\bord1\shad0\1c&HA6A09A&\1a&HFF&\3c&HA6A09A&", GREY),
            ("tool", r"\bord1\shad0\1c&H4EA42D&\1a&HFF&\3c&H4EA42D&", GREEN),
        ):
            with self.subTest(state=state), patch.object(self.history, "mark_state", return_value=state):
                self.assertIn(frame, self.payload("frame"))
                self.assertTrue(self.mark_calls()[-1].endswith(r"m 300.0 160.0 l 300.0 152.0{\p0}"))
                self.assertEqual(self.mark_calls()[-1].count("m "), 4 if state == "manual" else 8)
                bg, text = self.payload("badge").splitlines()
                self.assertIn(rf"\1c{color}\1a&H00&\p1}}m 346.8 150.0 l 367.2 150.0 ", bg)
                self.assertEqual(text, r"{\an5\pos(357.0,167.0)\fnMicrosoft YaHei\fs24\bord0\shad0"
                                       r"\1c&HFFFFFF&\1a&H00&}新")
        self.watch.redraw()
        self.hover("新增的行（原字幕里没有）\n手改 · 共 2 版")

    def test_hover_uses_list_wording_and_counts_versions_only_on_hover(self):
        self.window.act_watch2.trigger()
        self.watch.set_selected(self.cn.group)
        for text, writer, tip in (
            ("你好", {"by": "tool", "tool": "批量修字"}, "工具：批量修字 · 共 2 版"),
            ("好啊", {"by": "tool", "author": "编辑组"}, "编辑组 · 共 3 版"),
            ("你好呀", {"by": "manual", "device": "tablet"}, "手改 · 共 4 版"),
            ("您好", {"by": "tool"}, "手改被覆盖 · 共 5 版"),
            ("你好呀", {"by": "restore"}, "还原 · 共 6 版"),
            ("您好呀", {"by": "unknown"}, "来源不详 · 共 7 版"),
        ):
            with self.subTest(writer=writer), patch.object(self.history, "version_list",
                                                            wraps=self.history.version_list) as versions:
                self.write(text, **writer)
                self.watch.redraw()
                versions.assert_not_called()
                self.hover(f"原字幕：你好啊\n{tip}")
                versions.assert_called_once()

    def test_before_history_hover_has_no_record_count(self):
        self.history.detach()
        self.write("你好", by="manual")
        episode = self.session.episode
        episode.reset_text_history()
        episode.text_history.attach(self.session.editor)
        other = self.member("再见")
        self.session.editor.replace_text(other.id, "明天见")
        self.session.save()
        self.assertEqual(episode.text_history.mark_state(self.session.doc.members[self.cn.id]), "before_history")

        self.window.act_watch2.trigger()
        self.watch.set_selected(self.cn.group)
        self.hover("原字幕：你好啊\n来源不详（开始留痕之前）")

    def test_ack_updates_overlay_immediately_and_undo_redo_refresh_writer(self):
        self.write("你好", by="manual")
        self.write("您好", by="tool", tool="批量修字")
        self.window.act_watch2.trigger()
        self.window.select_group(self.cn.group, seek=False)
        before = self.mark_calls()
        self.assertTrue(before[-1].endswith("}被覆盖"))
        record = self.history.explaining_record(self.session.doc.members[self.cn.id])

        self.window.source.anchorClicked.emit(QUrl(f"keep:{self.cn.id}:{record['id']}"))
        self.assertEqual(len(self.mark_calls()), len(before) + 1)
        self.assertTrue(self.mark_calls()[-1].endswith("}改"))
        self.assertEqual(self.cleared(), 0)
        self.hover("原字幕：你好啊\n工具：批量修字 · 共 3 版")

        after_ack = self.mark_calls()
        self.watch.on_time(self.player.time)
        self.watch.redraw()
        self.assertEqual(self.mark_calls(), after_ack)
        self.session.editor.history.undo()
        self.assertEqual(len(self.mark_calls()), len(after_ack) + 1)
        self.assertTrue(self.mark_calls()[-1].endswith("}手改"))
        after_undo = self.mark_calls()
        self.session.editor.history.redo()
        self.assertEqual(self.mark_calls(), [*after_undo, after_ack[-1]])
        self.assertEqual(self.cleared(), 0)

    def test_writer_state_key_republishes_even_when_overlay_bytes_match(self):
        self.write("你好", by="tool")
        self.window.act_watch2.trigger()
        first = self.payload("frame")
        count = len(self.mark_calls())
        # A different writer with the same frame styling and origin.
        with patch.object(self.history, "mark_state", return_value="restore"):
            self.watch.redraw()
            self.watch.redraw()
            self.watch.on_time(self.player.time)
        self.assertEqual(self.mark_calls()[count:], [first])
        self.assertEqual(self.cleared(), 0)

    def test_color_dialog_rejects_reserved_writer_colors(self):
        self.window.act_watch2.trigger()
        color = self.window.action_hub.action("watch.change_mark_color")
        for hex_rgb in ("#d9822b", "#9aa0a6"):
            with self.subTest(color=hex_rgb), patch("PySide6.QtWidgets.QColorDialog.getColor",
                                                    return_value=QColor(hex_rgb)):
                self.player.message.reset_mock()
                color.trigger()
                self.player.message.assert_called_once_with(
                    "这个颜色和字幕外框、拖动预览、画面边框或手改／来源不详记号的颜色相同，请换一个。")
                self.assertIsNone(self.settings.value("watch/change_mark_color"))
                self.assertEqual(self.watch.change_mark_color, GREEN)

    def test_no_history_matches_phase_one_payloads_byte_for_byte(self):
        self.history.detach()
        self.write("你好", by="tool")
        self.window.act_watch2.trigger()
        self.watch.set_selected(self.cn.group)

        frame = (r"{\an7\pos(0,0)\bord2\shad0\1c&H4EA42D&\1a&HFF&\3c&H4EA42D&\p1}"
                 r"m 800.0 900.0 l 998.0 918.0 l 997.0 940.0 l 800.0 922.0{\p0}" "\n"
                 r"{\an7\pos(0,0)\bord2\shad0\1c&H4EA42D&\1a&HFF&\3c&H4EA42D&\p1}"
                 r"m 809.0 925.0 l 942.0 936.0 l 941.0 954.0 l 808.0 943.0{\p0}")
        self.assertEqual(self.payload("frame").encode("utf-8"), frame.encode("utf-8"))
        dot = (r"{\an7\pos(0,0)\bord0\shad0\1c&H4EA42D&\1a&H00&\p1}"
               r"m 796.0 900.0 b 796.0 897.2 793.8 895.0 791.0 895.0 "
               r"b 788.2 895.0 786.0 897.2 786.0 900.0 b 786.0 902.8 788.2 905.0 791.0 905.0 "
               r"b 793.8 905.0 796.0 902.8 796.0 900.0{\p0}")
        self.assertEqual(self.payload("dot").encode("utf-8"), dot.encode("utf-8"))
        badge = (r"{\an7\pos(0,0)\bord0\shad0\1c&H4EA42D&\1a&H00&\p1}"
                 r"m 1008.8 900.0 l 1029.2 900.0 b 1033.0 900.0 1036.0 903.0 1036.0 906.8 "
                 r"l 1036.0 927.2 b 1036.0 931.0 1033.0 934.0 1029.2 934.0 l 1008.8 934.0 "
                 r"b 1005.0 934.0 1002.0 931.0 1002.0 927.2 l 1002.0 906.8 "
                 r"b 1002.0 903.0 1005.0 900.0 1008.8 900.0{\p0}" "\n"
                 r"{\an5\pos(1019.0,917.0)\fnMicrosoft YaHei\fs24\bord0\shad0\1c&HFFFFFF&\1a&H00&}改")
        self.assertEqual(self.payload("badge").encode("utf-8"), badge.encode("utf-8"))
        self.hover("原字幕：你好啊")
