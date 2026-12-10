"""Offscreen comparison baselines with two changesets and an episode switch."""

from __future__ import annotations

import json
import time
import unittest
from unittest.mock import patch

from PySide6.QtCore import QTimer, Qt, QUrl
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QListWidget, QMessageBox

from subkit.core.changeset import apply_changes, parse_changeset
from subkit.core.layout_index import Rect
from subkit.core.text_origin import CHANGED, NEW, SAME, current_text
from subkit.model.document import Document, Group, Member, Run
from subkit_app.views.group_table import C_CN, ORIGIN_ROLE
from tests import test_text_origin_ui as fixtures
from tests import test_text_origin_watch as watch_fixtures


class TextHistoryBaseline(unittest.TestCase):
    setUpClass = fixtures.TextOriginUI.__dict__["setUpClass"]
    setUp = fixtures.TextOriginUI.setUp
    dispose = fixtures.TextOriginUI.dispose
    session = fixtures.TextOriginUI.session
    member = fixtures.TextOriginUI.member
    index = fixtures.TextOriginUI.index
    filtered_groups = fixtures.TextOriginUI.filtered_groups
    original_only_group = fixtures.TextOriginUI.original_only_group
    prepare_video = watch_fixtures.TextOriginWatch.prepare_video
    add_line = watch_fixtures.TextOriginWatch.add_line
    mark_calls = watch_fixtures.TextOriginWatch.mark_calls

    @property
    def history(self):
        return self.session.episode.text_history

    def apply_batch(self, label, edits):
        doc = self.session.doc
        changeset = parse_changeset(json.dumps({
            "format": "duosub-changeset", "format_version": 1, "label": label,
            "changes": [{"episode": doc.episode, "group": member.group, "member": member.id,
                         "expect": {"text": current_text(doc.members[member.id])}, "set": {"text": text}}
                        for member, text in edits],
        }, ensure_ascii=False))
        apply_changes(self.session.editor, changeset.changes, label=changeset.label, changeset=changeset)

    def make_batches(self, *, save=True):
        w, doc = self.window, self.session.doc
        self.first = self.member("你好啊")
        middle_group = next(g for g in doc.groups if doc.group_time(g)[0] == 3100)
        self.middle, = doc.members_of(middle_group, lane="translation")
        middle_original = current_text(self.middle)
        self.last = self.member("再见")
        self.sign = doc.members[next(g.members[0] for g in doc.groups if g.kind == "sign")]
        new_group = self.original_only_group()
        for member, text in ((self.first, "你好呀"), (self.middle, "外面天晴"), (self.last, "明天见")):
            w._on_text(member.id, text)
        self.apply_batch("初修", [(self.middle, "今天晴朗"), (self.last, "下次见")])
        with self.session.editor.writing(by="manual"):
            self.session.editor.add_missing_language({new_group.id: "你在听吗"}, "translation",
                                                     languages=self.project.languages)
        self.added, = doc.members_of(new_group, lane="translation")
        self.apply_batch("复修", [(self.sign, "店铺招牌")])
        w._on_text(self.middle.id, middle_original)
        if save:
            self.session.save()
        self.b2, self.b1 = [batch["id"] for batch in self.history.batches()]

    def choose_batch(self, row=None):
        seen = []
        exec_dialog = QDialog.exec

        def run(dialog):
            choices = dialog.findChild(QListWidget)
            seen.append((dialog.windowTitle(), dialog.help_anchor, choices.currentRow(),
                         [choices.item(i).text().split(" · ")[0] for i in range(choices.count())]))

            def finish():
                if row is None:
                    QTest.keyClick(choices, Qt.Key.Key_Escape)
                else:
                    choices.setCurrentRow(row)
                    buttons = dialog.findChild(QDialogButtonBox)
                    buttons.button(QDialogButtonBox.StandardButton.Ok).click()

            QTimer.singleShot(0, finish)
            return exec_dialog(dialog)

        with patch.object(QDialog, "exec", run):
            self.window.act_marks_batch.trigger()
        self.assertEqual(seen, [("对比基准", "text-changes", 0, ["复修", "初修"])])

    def test_default_matches_source_and_batch_marks_changed_new_and_same(self):
        self.make_batches()
        session, w = self.session, self.window
        self.assertIs(w.model.marks, session.marks)
        self.assertEqual({mid: session.marks.status(mid) for mid in session.doc.members},
                         {mid: session.origins.status(mid) or SAME for mid in session.doc.members})
        self.assertEqual([session.marks.group_status(g.id) for g in session.doc.groups],
                         [session.origins.group_status(g.id) for g in session.doc.groups])
        self.assertEqual(self.index(self.first.group, C_CN).data(ORIGIN_ROLE), (CHANGED, "manual"))
        self.assertIsNone(self.index(self.middle.group, C_CN).data(ORIGIN_ROLE))
        w.filter_box.setCurrentText("只看改过的行")
        self.assertEqual(self.filtered_groups(), [m.group for m in (self.first, self.added, self.last, self.sign)])
        self.choose_batch(row=1)
        expected = {mid: SAME for mid in session.doc.members}
        expected.update({self.middle.id: CHANGED, self.added.id: NEW, self.last.id: CHANGED, self.sign.id: CHANGED})
        self.assertEqual({mid: session.marks.status(mid) for mid in session.doc.members}, expected)
        self.assertEqual(self.filtered_groups(), [m.group for m in (self.middle, self.added, self.last, self.sign)])
        self.assertIsNone(self.index(self.first.group, C_CN).data(ORIGIN_ROLE))
        self.assertEqual(self.index(self.middle.group, C_CN).data(ORIGIN_ROLE), (CHANGED, "manual"))
        self.assertEqual(self.index(self.added.group, C_CN).data(ORIGIN_ROLE), (NEW, "manual"))
        self.assertEqual(self.index(self.last.group, C_CN).data(ORIGIN_ROLE), (CHANGED, "manual_overwritten"))

        tooltip = self.index(self.first.group, C_CN).data(Qt.ItemDataRole.ToolTipRole)
        self.assertIn("原字幕的翻译（简中）：你好啊", tooltip)
        self.assertNotIn("原字幕的翻译", self.index(self.middle.group, C_CN).data(Qt.ItemDataRole.ToolTipRole))

    def test_writer_filters_intersect_baseline_and_batch_filter_is_independent(self):
        self.make_batches()
        w = self.window
        w.filter_box.setCurrentText("只看手改的行")
        self.assertEqual(self.filtered_groups(), [self.first.group, self.added.group])
        self.choose_batch(row=1)
        self.assertEqual(self.filtered_groups(), [self.middle.group, self.added.group])
        w.filter_box.setCurrentText("只看手改被覆盖的行")
        self.assertEqual(self.filtered_groups(), [self.last.group])
        def pick_first_batch(dialog):
            dialog.findChild(QListWidget).setCurrentRow(1)
            return QDialog.DialogCode.Accepted

        with patch.object(QDialog, "exec", pick_first_batch):
            w.filter_box.setCurrentText("只看某一批改的…")
        self.assertEqual(w.proxy.batch_id, self.b1)
        self.assertEqual(self.filtered_groups(), [self.last.group])
        self.assertEqual(self.session.marks.batch_id, self.b1)

        self.choose_batch(row=0)
        self.assertEqual(w.proxy.batch_id, self.b1)
        self.assertEqual(self.filtered_groups(), [])
        w.filter_box.setCurrentText("只看改过的行")
        self.assertEqual(self.filtered_groups(), [self.middle.group, self.sign.group])
        w.filter_box.setCurrentText("只看手改被覆盖的行")
        self.assertEqual(self.filtered_groups(), [])

    def test_batch_marks_exclude_untracked_members(self):
        self.make_batches()
        self.choose_batch(row=1)
        member = self.session.doc.members[self.middle.id]
        self.assertEqual(self.history.changed_since(member, self.b1), CHANGED)
        self.session.editor.convert_to_song([member.group], "IN")
        self.assertEqual(self.session.marks.status(member.id), SAME)
        self.assertIsNone(self.session.marks.group_status(member.group))

    def test_chooser_cancel_without_batches_and_both_menu_items_restore_checks(self):
        w = self.window
        self.assertTrue(w.act_marks_source.isChecked())
        self.assertFalse(w.act_marks_batch.isChecked())
        self.assertTrue(w.lbl_marks_baseline.isHidden())
        with (patch.object(QMessageBox, "information") as info,
              patch.object(QDialog, "exec", side_effect=AssertionError("意外打开批次窗口"))):
            w.act_marks_batch.trigger()
        info.assert_called_once_with(w, "双语字幕工坊", "这一集还没有按批写入的修改")
        self.assertTrue(w.act_marks_source.isChecked())
        self.assertFalse(w.act_marks_batch.isChecked())
        self.make_batches(save=False)
        self.assertFalse(self.history.path.exists())
        self.choose_batch()
        self.assertTrue(w.act_marks_source.isChecked())
        self.assertTrue(w.lbl_marks_baseline.isHidden())
        self.choose_batch(row=1)
        self.assertFalse(w.act_marks_source.isChecked())
        self.assertTrue(w.act_marks_batch.isChecked())
        self.assertEqual(w.act_marks_batch.text(), "「初修」之前…")
        self.assertEqual(w.lbl_marks_baseline.text(), "对比基准：「初修」之前")
        self.assertTrue(w.lbl_marks_baseline.isVisible())
        self.assertFalse(self.history.path.exists())
        self.choose_batch()
        self.assertTrue(w.act_marks_batch.isChecked())
        self.assertEqual(self.session.marks.batch_id, self.b1)
        self.assertEqual(w.lbl_marks_baseline.text(), "对比基准：「初修」之前")
        w.act_marks_source.trigger()
        self.assertTrue(w.act_marks_source.isChecked())
        self.assertFalse(w.act_marks_batch.isChecked())
        self.assertEqual(w.act_marks_batch.text(), "某一批之前…")
        self.assertIsNone(self.session.marks.batch_id)
        self.assertTrue(w.lbl_marks_baseline.isHidden())

    def test_switch_and_close_reset_baseline_without_changing_episode_files(self):
        self.make_batches()
        self.choose_batch(row=1)
        w, old = self.window, self.session
        paths = (old.episode.dir / "document.json", self.history.path)
        original = [p.read_bytes() for p in paths]
        episode = w.project.add_episode("E2", number=2)
        episode.document = Document("E2")
        episode.save()
        w.ep_box.addItem("E2")
        w.ep_box.setCurrentText("E2")
        self.assertEqual(self.session.episode.id, "E2")
        self.assertIsNone(old.marks.batch_id)
        self.assertIsNone(self.session.marks.batch_id)
        self.assertTrue(w.lbl_marks_baseline.isHidden())
        self.assertTrue(w.act_marks_source.isChecked())
        w.ep_box.setCurrentText("E1")
        self.assertEqual(self.session.episode.id, "E1")
        self.assertIsNone(self.session.marks.batch_id)
        self.choose_batch(row=0)
        self.assertTrue(w.close_session())
        self.assertTrue(w.lbl_marks_baseline.isHidden())
        self.assertTrue(w.act_marks_source.isChecked())
        self.assertEqual([p.read_bytes() for p in paths], original)

    def test_cache_refreshes_on_edit_undo_redo_and_ack(self):
        self.make_batches()
        self.choose_batch(row=1)
        w, session = self.window, self.session
        marks, mid = session.marks, self.last.id
        calls = []

        def observe(member, batch_id):
            if member.id == mid:
                calls.append((current_text(member), batch_id))
            return changed_since(member, batch_id)

        changed_since = self.history.changed_since
        marks.invalidate()
        with patch.object(self.history, "changed_since", side_effect=observe):
            self.assertEqual([marks.status(mid), marks.status(mid)], [CHANGED, CHANGED])
            w._on_text(mid, "明天见")
            self.assertEqual(marks.status(mid), SAME)
            session.editor.history.undo()
            self.assertEqual(marks.status(mid), CHANGED)
            session.editor.history.redo()
            self.assertEqual(marks.status(mid), SAME)
            session.editor.history.undo()
            self.assertEqual(marks.status(mid), CHANGED)
            record = self.history.explaining_record(session.doc.members[mid])
            w.source.anchorClicked.emit(QUrl(f"keep:{mid}:{record['id']}"))
            self.assertEqual(marks.status(mid), CHANGED)
            self.assertEqual(self.index(self.last.group, C_CN).data(ORIGIN_ROLE), (CHANGED, "tool"))
        self.assertEqual(calls, [(text, self.b1) for text in
                                 ("下次见", "明天见", "下次见", "明天见", "下次见", "下次见")])

    def test_watch_marks_in_all_styles_and_both_modes(self):
        self.prepare_video(edit=False)
        self.make_batches()
        w = self.window
        for idx, member, x in ((3, self.middle, 100), (4, self.added, 300)):
            rect = Rect(x, 100, x + 40, 116)
            self.add_line(idx, member, rect, quads=(rect.corners,))
        self.choose_batch(row=1)
        for mode in (w.act_watch2, w.act_watch):
            mode.trigger()
            for style in ("frame", "dot"):
                self.watch.change_marks = style
                with patch.object(self.watch, "_publish_change_marks",
                                  wraps=self.watch._publish_change_marks) as publish:
                    self.watch.redraw()
                self.assertEqual(publish.call_args.kwargs["writers"],
                                 ((self.middle.id, "manual"), (self.added.id, "manual")))
            # Badges mark every line on screen that differs from the baseline, whatever is selected.
            self.watch.change_marks = "badge"
            for gid in (self.first.group, self.middle.group, self.added.group, None):
                self.watch.set_selected(gid)
                self.assertEqual([b.member_id for b in self.watch._change_badges], [self.middle.id, self.added.id])
            middle, _added = self.watch._change_badges
            self.assertTrue(middle.tip.startswith("原字幕："))
            texts = self.mark_calls()[-1].splitlines()[1::2]
            self.assertEqual([text.rsplit("}", 1)[1] for text in texts], ["手改", "新"])

    def test_watch_arrows_follow_baseline_and_manual_only_stops(self):
        self.prepare_video(edit=False)
        self.make_batches()
        self.choose_batch(row=1)
        w, doc = self.window, self.session.doc
        w.act_watch2.trigger()
        w.act_watch_step_changed.trigger()
        w.activateWindow()
        self.player.setFocus()
        self.app.processEvents()
        w.select_group(self.first.group, seek=False)
        for key, member in ((Qt.Key.Key_Right, self.middle), (Qt.Key.Key_Right, self.added),
                            (Qt.Key.Key_Right, self.last), (Qt.Key.Key_Right, self.sign),
                            (Qt.Key.Key_Left, self.last)):
            self.player.seek.reset_mock()
            QTest.keyClick(self.player, key)
            self.assertEqual(w.current_gid, member.group)
            start, _ = doc.group_time(doc.group(member.group))
            self.player.seek.assert_called_once_with(max(0.0, start / 1000 - 0.5))
        w.action_hub.action("view.list_marks_manual").trigger()
        for member in (self.added, self.middle):
            QTest.keyClick(self.player, Qt.Key.Key_Left)
            self.assertEqual(w.current_gid, member.group)
        self.player.seek.reset_mock()
        self.player.message.reset_mock()
        QTest.keyClick(self.player, Qt.Key.Key_Left)
        self.assertEqual(w.current_gid, self.middle.group)
        self.player.message.assert_called_once_with("前面没有改过的行")
        self.player.seek.assert_not_called()
        # 只标手改 marks overwritten hand edits too, so ←／→ stops there as well; the tool-only sign does not count.
        self.assertEqual(self.history.mark_state(self.last), "manual_overwritten")
        for member in (self.added, self.last):
            QTest.keyClick(self.player, Qt.Key.Key_Right)
            self.assertEqual(w.current_gid, member.group)
        self.player.message.reset_mock()
        QTest.keyClick(self.player, Qt.Key.Key_Right)
        self.assertEqual(w.current_gid, self.last.group)
        self.player.message.assert_called_once_with("后面没有改过的行")

    def test_switch_filter_and_paint_4000_members_under_100_ms(self):
        w = self.window
        ep = w.project.add_episode("E2", number=2)
        size = 4000
        groups = [Group(f"g{i}", members=[f"m{i}"]) for i in range(size)]
        members = {g.members[0]: Member(g.members[0], g.id, "zh-Hans", "translation", "dialogue",
                                       i * 1000, i * 1000 + 600, runs=[Run("今天天气不错", ins=f"i{i}", b=6)])
                   for i, g in enumerate(groups)}
        ep.document = Document("E2", groups=groups, members=members)
        ep.text_history.add_pending([
            {"type": "batch", "id": "b_perf", "label": "性能样本", "by": "tool"},
            *({"type": "text", "id": f"h{i}", "member": f"m{i}", "by": "tool", "batch": "b_perf",
               "before": "今天天气很好", "after": "今天天气不错"} for i in range(0, size, 2)),
        ])
        ep.save()
        w.ep_box.addItem("E2")
        w.ep_box.setCurrentText("E2")
        w.filter_box.setCurrentText("只看改过的行")
        self.assertEqual(w.proxy.rowCount(), size)
        self.app.processEvents()
        viewport = w.table.viewport()
        image = QImage(viewport.size(), QImage.Format.Format_ARGB32_Premultiplied)
        start = time.perf_counter()
        w._set_marks_baseline("b_perf")
        filtered = w.proxy.rowCount()
        viewport.render(image)
        elapsed_ms = (time.perf_counter() - start) * 1000
        print(f"\n4000成员：冷缓存切换基准＋筛选全表＋离屏绘制可见行 {elapsed_ms:.2f} ms", flush=True)
        self.assertEqual(filtered, 2000)
        self.assertEqual(w.proxy.index(1999, C_CN).data(Qt.ItemDataRole.UserRole), "g3998")
        self.assertLess(elapsed_ms, 100)
