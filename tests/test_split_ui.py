"""Cursor split through Qt shortcuts and the tablet adapter."""

import unittest
from unittest.mock import Mock, patch

from tests import test_convert_ui as fixtures

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QInputMethodEvent, QKeySequence
from PySide6.QtTest import QTest

from subkit.ass.text import tokenize
from subkit.core.editor_text import editor_position, ordinary_offset
from subkit.core.ops import natural_split_point
from subkit.core.readings import annotate_member, visible_map
from subkit.model.document import Member, Run
from subkit_app.tablet import TabletBackend

JP = "えっ？　自分は　今夜の自分を　抑えられそうにありません。"
CN = "今晚无法控制自己"
COPIED = "已拆成两组，两组都带原来的译文，删掉各自不要的部分（Ctrl+Z 撤销）"


def original(text, gid="g"):
    mid = "jp"
    runs = [Run(t.raw, "tag" if t.kind in ("tags", "comment") else "text", ins=mid, a=t.start, b=t.end)
            for t in tokenize(text)]
    return Member(mid, gid, "ja", "original", "dialogue", 1000, 3000, style="JP", runs=runs)


class SplitUI(unittest.TestCase):
    setUpClass = fixtures.ConversionUI.__dict__["setUpClass"]
    _dispose = fixtures.ConversionUI._dispose
    group = fixtures.ConversionUI.group
    snapshot = fixtures.ConversionUI.snapshot

    def setUp(self):
        fixtures.ConversionUI.setUp(self)
        self.project.settings = lambda: {}
        self.cn = self.group("g", text=CN)
        self.jp = original(JP)
        self.doc.members[self.jp.id] = self.jp
        self.doc.groups[0].members.append(self.jp.id)
        self.doc.structure_changed()
        self.history = self.session.editor.history
        self.window.player.pause = Mock()
        annotate_member(self.doc, self.jp, self.window._engine())
        for annotation in self.doc.annotations_of(self.jp.id):
            annotation.status = "confirmed"

    def show(self, *, watch=False):
        w = self.window
        w.show()
        w.select_group("g")
        if watch:
            w.watch_mode = w.watch.watch_mode = True
            self.addCleanup(setattr, w, "watch_mode", False)
            self.addCleanup(setattr, w.watch, "watch_mode", False)
            w.action_hub.set_scene("watch")
            w.right_host.hide()
            w.menuBar().hide()
            w.watch.selected = "g"
        w.activateWindow()
        w.player.setFocus()
        self.app.processEvents()

    def open_inline(self, mid):
        self.window._inline_edit(mid, QRect(100, 100, 400, 40), 24)
        self.app.processEvents()
        return self.window._inline

    def key(self, widget, key="Ctrl+K"):
        stroke = QKeySequence(key)[0]
        QTest.keyClick(widget, Qt.Key(stroke.key()), stroke.keyboardModifiers())
        self.app.processEvents()

    def content(self, lane):
        return [[visible_map(member)[0].text for member in self.doc.members_of(group, lane=lane)]
                for group in self.doc.groups]

    def assert_copied(self, head="えっ？", tail=JP[4:]):
        self.assertEqual(self.content("original"), [[head], [tail]])
        self.assertEqual(self.content("translation"), [[CN], [CN]])
        self.assertEqual(self.window.current_gid, "g")
        if self.window.watch_mode:
            self.assertEqual(self.window.watch.selected, "g")
            self.assertIsNone(self.window._inline)
            self.window.player.message.assert_called_with(COPIED)
            self.assertTrue(self.window.player.paused)
        self.assertEqual(self.window.statusBar().currentMessage(), COPIED)

    def test_watch_inline_split_uses_local_cursor_and_one_undo(self):
        self.show(watch=True)
        before = self.snapshot()
        inline = self.open_inline(self.jp.id)
        inline.place_cursor(4)
        with patch.object(self.window.player, "play") as play:
            self.key(inline.edit)
            play.assert_not_called()
        self.assert_copied()
        self.assertEqual([tx.label for tx in self.history.done], ["拆分"])
        self.assertTrue(self.window.watch_mode)
        self.window.undo()
        self.assertEqual(self.snapshot(), before)

    def test_watch_pending_text_is_applied_before_split(self):
        self.show(watch=True)
        before = self.snapshot()
        inline = self.open_inline(self.jp.id)
        inline.place_cursor(0)
        inline.edit.insertPlainText("あ")
        inline.place_cursor(5)
        self.key(inline.edit)
        self.assert_copied(head="あえっ？")
        self.assertEqual(len(self.history.done), 2)
        self.assertEqual(self.history.done[-1].label, "拆分")
        self.window.undo()
        self.assertEqual(self.content("original"), [["あ" + JP]])
        self.window.undo()
        self.assertEqual(self.snapshot(), before)

    def test_watch_translation_refuses_without_applying(self):
        self.show(watch=True)
        before = self.snapshot()
        inline = self.open_inline(self.cn.id)
        inline.edit.insertPlainText("！")
        self.key(inline.edit)
        message = "按原文的光标拆分：按 Tab 切到原文，把光标放到要拆开的地方"
        self.window.player.message.assert_called_with(message)
        self.assertEqual(self.window.statusBar().currentMessage(), message)
        self.assertIs(self.window._inline, inline)
        self.assertEqual(self.history.done, [])
        self.assertEqual(self.snapshot(), before)

    def test_watch_preedit_blocks_split_until_composition_ends(self):
        self.show(watch=True)
        before = self.snapshot()
        inline = self.open_inline(self.jp.id)
        inline.place_cursor(4)
        self.window.player.message.reset_mock()
        self.app.sendEvent(inline.edit, QInputMethodEvent("あ", []))
        self.assertTrue(inline.composing())
        self.key(inline.edit)
        self.assertIs(self.window._inline, inline)
        self.assertEqual(self.history.done, [])
        self.assertEqual(self.snapshot(), before)
        self.window.player.message.assert_not_called()
        self.assertEqual(self.window.statusBar().currentMessage(), "")
        self.app.sendEvent(inline.edit, QInputMethodEvent())
        self.assertFalse(inline.composing())
        self.key(inline.edit)
        self.assert_copied()

    def test_watch_prompt_and_hint_use_rebound_key(self):
        self.show(watch=True)
        w = self.window
        w.action_hub.registry.set_keys("group.split", "watch", "Ctrl+Alt+F8")
        w._refresh_shortcuts()
        with patch.object(w.watch, "edit_member", side_effect=self.open_inline) as edit_member:
            self.key(w.player, "Ctrl+Alt+F8")
            edit_member.assert_called_once_with(self.jp.id)
        message = "把光标放到要拆开的地方，再按 Ctrl+Alt+F8（Esc 取消）"
        self.assertEqual(w.statusBar().currentMessage(), message)
        w.player.message.assert_called_with(message)
        self.assertEqual(self.history.done, [])
        inline = w._inline
        self.assertEqual(inline.split_cursor(), (self.jp.id, 4))
        self.assertEqual(inline.edit.textCursor().position(), 4)
        self.assertFalse(inline.edit.textCursor().hasSelection())
        self.assertTrue(inline.edit.hasFocus())
        self.assertTrue(inline.hint.text().endswith(" · Ctrl+Alt+F8 在光标处拆分"))
        self.key(inline.edit, "Tab")
        self.assertEqual(inline.mid, self.cn.id)
        self.assertTrue(inline.hint.text().endswith(" · Ctrl+Alt+F8 在光标处拆分"))
        self.key(inline.edit, "Tab")
        inline.place_cursor(4)
        self.key(inline.edit, "Ctrl+Alt+F8")
        self.assert_copied()

    def test_watch_prompt_second_default_shortcut_splits_at_natural_break(self):
        self.show(watch=True)
        w = self.window
        with patch.object(w.watch, "edit_member", side_effect=self.open_inline):
            self.key(w.player)
        w.player.message.assert_called_with("把光标放到要拆开的地方，再按 Ctrl+K（Esc 取消）")
        self.assertEqual(w._inline.split_cursor(), (self.jp.id, 4))
        self.key(w._inline.edit)
        self.assert_copied()

    def test_watch_unbound_menu_prompt_uses_end_and_escape_cancels(self):
        self.jp.runs = original("読めます").runs
        self.show(watch=True)
        w = self.window
        w.action_hub.registry.set_keys("group.split", "watch", ())
        w._refresh_shortcuts()
        before = self.snapshot()
        with patch.object(w.watch, "edit_member", side_effect=self.open_inline):
            w.action_hub.action("group.split").trigger()
        inline = w._inline
        self.assertEqual(inline.split_cursor(), (self.jp.id, 4))
        self.assertNotIn("在光标处拆分", inline.hint.text())
        w.player.message.assert_called_with("把光标放到要拆开的地方，再用「在光标处拆分」（Esc 取消）")
        self.key(inline.edit, "Esc")
        self.assertIsNone(w._inline)
        self.assertEqual(self.history.done, [])
        self.assertEqual(self.snapshot(), before)

    def test_inline_cursor_round_trips_gloss_and_utf16(self):
        self.jp.runs = original("𠮷{@注:よし}だ。 次へ").runs
        self.show(watch=True)
        inline = self.open_inline(self.jp.id)
        inline.place_cursor(4)
        self.assertEqual(inline.split_cursor(), (self.jp.id, 4))
        self.key(inline.edit)
        self.assert_copied(head="𠮷だ。", tail="次へ")

    def test_desktop_split_uses_original_cursor_and_copies_translation(self):
        self.show()
        edit = self.window.editor.jp_edit
        edit.setFocus()
        cursor = edit.textCursor()
        cursor.setPosition(4)
        edit.setTextCursor(cursor)
        self.key(edit)
        self.assert_copied()

    def test_desktop_start_refuses_with_exact_message_and_no_history(self):
        self.show()
        before = self.snapshot()
        edit = self.window.editor.jp_edit
        edit.setFocus()
        cursor = edit.textCursor()
        cursor.setPosition(0)
        edit.setTextCursor(cursor)
        with patch("subkit_app.mainwindow.traceback.print_exc") as trace:
            self.key(edit)
        trace.assert_not_called()
        self.assertEqual(self.window.statusBar().currentMessage(), "光标在句首或句尾，没有可拆的地方")
        self.assertEqual(self.history.done, [])
        self.assertEqual(self.snapshot(), before)

    def tablet_split(self, **cursor):
        self.project.root = self.path
        self.project.dict_path = lambda name: self.path / (name + ".json")
        backend = TabletBackend(self.window)
        self.addCleanup(backend.stop)
        return backend._execute("ops", {"op": "split", "args": {"gid": "g", **cursor},
                                        "device_id": "test-device", "client_op_id": "test-split"})

    def test_tablet_split_without_translation_cursor_copies(self):
        self.assertTrue(self.tablet_split(jp_at=4)["ok"])
        self.assertEqual(self.content("original"), [["えっ？"], [JP[4:]]])
        self.assertEqual(self.content("translation"), [[CN], [CN]])
        self.assertEqual(len(self.history.done), 1)

    def test_tablet_split_with_translation_cursor_keeps_explicit_cut(self):
        self.assertTrue(self.tablet_split(jp_at=4, cn_at=2)["ok"])
        self.assertEqual(self.content("original"), [["えっ？"], [JP[4:]]])
        self.assertEqual(self.content("translation"), [[CN[:2]], [CN[2:]]])
        self.assertEqual(len(self.history.done), 1)


class SplitCursorHelpers(unittest.TestCase):
    def test_natural_split_prefers_sentence_break_then_phrase(self):
        for line, expected in ((JP, 4), ("うん？　父さんから頼んでもらえれば　ヴィルフォールさんも…。", 4),
                               ("ええ そうです。　次へ", 9), ("ええ そうです", 3), ("読めます。", None)):
            with self.subTest(line=line):
                self.assertEqual(natural_split_point(original(line)), expected)

    def test_editor_position_uses_earliest_position_and_clamps(self):
        text = "あ{@注:かな}いう{@g:x}"
        for ordinary, expected in ((-1, 0), (0, 0), (1, 1), (2, 9), (3, 10), (4, len(text))):
            with self.subTest(ordinary=ordinary):
                position = editor_position(text, ordinary)
                self.assertEqual(position, expected)
                self.assertEqual(ordinary_offset(text, position), min(3, max(0, ordinary)))
