"""Offscreen overwrite warnings and attribution through the file and tools menus."""

from hashlib import sha256
import json
import unittest
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFileDialog

from subkit.core.editor_text import editing_text
from subkit.core.review_import import Answer, read_answers
from subkit_app.views.review_answers import ImportAnswersDialog
from tests import test_changeset_review_ui as changeset_ui
from tests import test_render_check_ui as fixtures

AT = "2026-12-08T09:07:59+11:00"
WARNING = "这一行现在是你手改的文字（12-08 09:07），写入会覆盖它"
OVERWRITTEN = "1 行覆盖了你的手改（筛选：手改被覆盖）"


class ChangesetHistoryUI(fixtures.ToolchainUI, unittest.TestCase):
    def edit(self, mid="m_target", text="手改稿", *, by="manual"):
        with patch("subkit.core.text_history._now", return_value=AT):
            if by == "manual":
                self.window._on_text(mid, text)
            else:
                with self.session.editor.writing(by=by, tool="其他工具"):
                    self.session.editor.replace_editor_text(mid, text)
        return self.doc.members[mid].extra["text_src"]["v"]

    def open_changeset(self, *changes, **metadata):
        path = self.path / "变更单.json"
        payload = dict(format="duosub-changeset", format_version=1, label="校对稿", changes=changes) | metadata
        raw = (json.dumps(payload, ensure_ascii=False, indent=2).replace("\n", "\r\n") + "\r\n").encode("utf-8")
        path.write_bytes(raw)
        action = self.window.action_hub.action("file.import_changeset")
        self.assertTrue(action.isEnabled())
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(path), "")):
            action.trigger()
        return self.window._changeset_review, path, raw

    def open_answers(self, *items):
        def paste(chooser):
            chooser.paste.setPlainText("\n".join(json.dumps(vars(item), ensure_ascii=False) for item in items))
            chooser.accept()
            return chooser.result()

        action = self.window.action_hub.action("tools.import_review")
        self.assertTrue(action.isEnabled())
        with patch.object(ImportAnswersDialog, "exec", new=paste):
            action.trigger()
        return self.window._review_answers_dialog

    @staticmethod
    def change(change_id, old, new, *, gid="target", **expect):
        return dict(id=change_id, episode="E01", group=gid, member="m_" + gid,
                    expect={"text": old, **expect}, set={"text": new})

    @staticmethod
    def answer(new, *, target="手改稿", old=None):
        return Answer("target", "zh", "text", target, target if old is None else old, new, "复核")

    def current_record(self, mid="m_target"):
        member = self.doc.members[mid]
        stamp = member.extra["text_src"]
        self.assertEqual(stamp["by"], "tool")
        return self.episode.text_history.record(stamp["v"])

    def test_changeset_warning_approves_with_metadata_from_loaded_bytes(self):
        manual_id = self.edit()
        dialog, path, raw = self.open_changeset(self.change("甲", "手改稿", "定稿"), author="校对员", batch="第二轮")
        # The digest and attribution belong to the bytes seen on opening the dialog.
        path.write_bytes(b"{}")
        status = dialog.model.index(0, 7)
        self.assertEqual(status.data(), "待确认 · 手改")
        self.assertEqual(status.data(Qt.ItemDataRole.ToolTipRole), f"<qt>{WARNING}</qt>")
        self.assertIsNone(status.data(Qt.ItemDataRole.ForegroundRole))
        self.assertFalse(dialog.approve_button.isEnabled())
        changeset_ui.ChangesetReviewUI.select(dialog, 0)
        self.assertTrue(dialog.approve_button.isEnabled())
        dialog.approve_button.click()
        self.assertEqual(status.data(), "已批准")
        self.assertEqual(editing_text(self.doc.members["m_target"]), "定稿")
        record = self.current_record()
        self.assertEqual({k: record[k] for k in ("by", "tool", "approved_by", "author", "overwrote_manual",
                                                 "before", "after")},
                         dict(by="tool", tool="改动集", approved_by="manual", author="校对员",
                              overwrote_manual=manual_id, before="手改稿", after="定稿"))
        batch = self.episode.text_history.record(record["batch"])
        self.assertEqual((batch["label"], batch["author"], batch["changeset_sha"]),
                         ("第二轮", "校对员", sha256(raw).hexdigest()))
        self.assertEqual(self.session.editor.manual_overwrites, ["m_target"])
        self.assertEqual(self.window.statusBar().currentMessage(), OVERWRITTEN)

    def test_changeset_uses_label_as_batch_and_keeps_stronger_mismatch_blocking(self):
        self.edit()
        dialog, _, raw = self.open_changeset(
            self.change("过时", "手改稿", "不应写入", text_src="tool"),
            self.change("当前", "手改稿", "定稿"),
        )
        self.assertEqual(dialog.model.index(0, 7).data(), "已过时")
        changeset_ui.ChangesetReviewUI.select(dialog, 0)
        self.assertFalse(dialog.approve_button.isEnabled())
        changeset_ui.ChangesetReviewUI.select(dialog, 2)
        self.assertTrue(dialog.approve_button.isEnabled())
        dialog.approve_button.click()
        batch = self.episode.text_history.record(self.current_record()["batch"])
        self.assertEqual((batch["label"], batch["author"], batch["changeset_sha"]),
                         ("校对稿", None, sha256(raw).hexdigest()))

    def test_changeset_no_warning_for_tool_stamp_or_unchanged_text(self):
        self.edit()
        self.edit("m_first", "工具稿", by="tool")
        dialog, _, _ = self.open_changeset(self.change("一样", "手改稿", "手改稿"),
                                          self.change("工具", "工具稿", "定稿", gid="first"))
        self.window.statusBar().clearMessage()
        for row in range(2):
            with self.subTest(row=row):
                index = dialog.model.index(row, 7)
                self.assertEqual(index.data(), "待确认")
                self.assertEqual(index.data(Qt.ItemDataRole.ToolTipRole), "<qt>待确认</qt>")
                changeset_ui.ChangesetReviewUI.select(dialog, row)
                self.assertTrue(dialog.approve_button.isEnabled())
                dialog.approve_button.click()
                self.assertEqual(index.data(), "已批准")
                self.assertEqual(self.session.editor.manual_overwrites, [])
                self.assertEqual(self.window.statusBar().currentMessage(), "")

    def test_review_answer_warns_and_adopts(self):
        manual_id = self.edit()
        accept = self.answer("定稿")
        mismatch = self.answer("旧建议", old="不同的现状")
        dialog = self.open_answers(accept, mismatch)
        row, stale = dialog.rows
        self.assertEqual(row.status.text(), WARNING)
        self.assertEqual(stale.status.text(), f"现在的写法和意见里的“原来”不一样：手改稿　{WARNING}")
        self.assertFalse(stale.buttons["采用"].isEnabled())
        self.assertTrue(row.buttons["采用"].isEnabled())
        row.buttons["采用"].click()
        self.assertEqual(editing_text(self.doc.members["m_target"]), "定稿")
        self.assertEqual(read_answers(self.episode.dir)[accept.fingerprint]["decision"], "accepted")
        record = self.current_record()
        self.assertEqual({k: record[k] for k in ("by", "tool", "approved_by", "overwrote_manual", "before", "after")},
                         dict(by="tool", tool="审议包导入", approved_by="manual", overwrote_manual=manual_id,
                              before="手改稿", after="定稿"))
        self.assertEqual(self.session.editor.manual_overwrites, ["m_target"])
        self.assertEqual(self.window.statusBar().currentMessage(), OVERWRITTEN)

    def test_review_answer_no_warning_for_tool_stamp_or_unchanged_text(self):
        self.edit()
        dialog = self.open_answers(self.answer("手改稿"))
        dialog.pending.setChecked(False)
        self.assertEqual(dialog.rows[0].status.text(), "已经改过了")
        self.assertFalse(dialog.rows[0].buttons["采用"].isEnabled())

        self.edit(text="工具稿", by="tool")
        dialog = self.open_answers(self.answer("定稿", target="工具稿"))
        row, = dialog.rows
        self.assertEqual(row.status.text(), "")
        self.window.statusBar().clearMessage()
        row.buttons["采用"].click()
        self.assertEqual(editing_text(self.doc.members["m_target"]), "定稿")
        self.assertEqual(self.window.statusBar().currentMessage(), "")

    def test_review_answer_no_warning_when_replacement_converts_back_to_same_stored_text(self):
        self.edit(text="龙")
        with patch.object(self.project, "settings", return_value={"display": {"zh_script": "traditional"}}):
            dialog = self.open_answers(self.answer("龙", target="龍"))
            row, = dialog.rows
            self.assertEqual(row.status.text(), "")
            self.assertTrue(row.buttons["采用"].isEnabled())
            row.buttons["采用"].click()
            self.assertEqual(editing_text(self.doc.members["m_target"]), "龙")
            self.assertEqual(self.window.statusBar().currentMessage(), "")
