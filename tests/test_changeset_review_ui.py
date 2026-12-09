"""Offscreen file-menu approval against a real temporary project."""

from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import json
import unittest
from unittest.mock import patch

from PySide6.QtCore import QItemSelectionModel, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog, QLabel

from subkit.core.backups import list_backups
from subkit.core.editor_text import editing_text
from subkit.model.serialize import load_document, read_json
from subkit_app import help as help_ui
from tests.test_render_check_ui import ToolchainUI


class ChangesetReviewUI(ToolchainUI, unittest.TestCase):
    label = "定时/复核：一"

    def change(self, name, expect, values, *, group="target", episode="E01", **extra):
        return dict(id=name, episode=episode, group=group, expect=expect, set=values, **extra)

    def open_review(self, *changes, label=None):
        path = self.path / "导入.json"
        path.write_text(json.dumps(dict(format="duosub-changeset", format_version=1, label=label or self.label,
                                        changes=changes), ensure_ascii=False), encoding="utf-8")
        action = self.window.action_hub.action("file.import_changeset")
        self.assertTrue(action.isEnabled())
        self.assertEqual(action.property("help_anchor"), "changeset")
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(path), "")):
            action.trigger()
        self.app.processEvents()
        return self.window._changeset_review

    @staticmethod
    def select(dialog, *rows):
        selection = dialog.table.selectionModel()
        selection.clearSelection()
        for row in rows:
            selection.select(dialog.model.index(row, 0), QItemSelectionModel.SelectionFlag.Select
                             | QItemSelectionModel.SelectionFlag.Rows)

    @staticmethod
    def cell(dialog, row, column):
        index = dialog.model.index(row, column)
        return dialog.model.data(index)

    def test_single_approval_live_backup_undo_and_recheck(self):
        self.session.editor.replace_editor_text("m_target", "未保存的编辑")
        before = deepcopy(self.doc)
        saved_path = self.episode.dir / "document.json"
        saved_bytes = saved_path.read_bytes()
        first = self.change("甲", {"start": 4000, "end": 6000}, {"start": 4010}, row=2,
                            reason="贴近人声", confidence="high")
        later = self.change("乙", {"start": 4000}, {"start": 4100}, episode=1)
        other = self.change("丙", {"hidden": False}, {"hidden": True}, episode="S01E02")
        dialog = self.open_review(first, later, other)
        self.assertEqual(dialog.model.rowCount(), 3)
        self.assertIn("另有 1 条属于其他集，换到那一集后再导入", [w.text() for w in dialog.findChildren(QLabel)])
        self.assertEqual(self.cell(dialog, 0, 6), "贴近人声（把握：高）")
        self.assertEqual(dialog.model.headerData(0, Qt.Orientation.Vertical), "甲")
        self.assertEqual(dialog.model.headerData(1, Qt.Orientation.Vertical), "")

        self.select(dialog, 0, 2)
        self.assertFalse(dialog.approve_button.isEnabled())
        dialog.approve_button.click()
        self.assertEqual(self.doc, before)
        self.select(dialog, 0, 1)
        self.assertTrue(dialog.approve_button.isEnabled())
        history = self.session.editor.history
        dialog.approve_button.click()
        self.assertEqual(self.doc.members["m_target"].start, 4010)
        self.assertEqual(self.doc.members["m_target"].extra["time_src"]["start"], "tool")
        self.assertEqual([self.cell(dialog, r, 7) for r in range(3)], ["已批准", "已批准", "已过时"])
        self.assertIsNotNone(dialog.model.data(dialog.model.index(2, 1), Qt.ItemDataRole.ForegroundRole))
        self.select(dialog, 2)
        self.assertFalse(dialog.approve_button.isEnabled())
        self.assertTrue(dialog.reject_button.isEnabled())
        dialog.reject_button.click()
        backup, = list_backups(self.episode.dir)
        self.assertEqual(backup.label, "变更单前-定时复核：一")
        self.assertEqual(load_document(backup.path), before)
        self.assertEqual(saved_path.read_bytes(), saved_bytes)
        self.assertEqual(history.undo().label, self.label)
        self.assertEqual(self.doc.members["m_target"].start, 4000)
        self.assertEqual(editing_text(self.doc.members["m_target"]), "未保存的编辑")
        self.assertNotIn("time_src", self.doc.members["m_target"].extra)
        self.assertEqual(len(history.done), 1)

        raw = read_json(dialog.path)
        self.assertEqual((raw["format"], raw["format_version"]), ("duosub-changeset-decisions", 1))
        approved, rejected = raw["decisions"]
        canonical = {"group": "target", "row": 2, "member": None, "expect": first["expect"], "set": first["set"]}
        encoded = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(approved["fingerprint"], sha256(encoded).hexdigest())
        self.assertEqual((approved["changeset_label"], approved["change_id"], approved["decision"]),
                         (self.label, "甲", "approved"))
        self.assertEqual(rejected["decision"], "rejected")
        self.assertTrue(approved["at"])
        reordered = dict(first, id="重新编号", episode="S01E01", expect={"end": 6000, "start": 4000})
        reopened = self.open_review(reordered, later)
        self.assertEqual([self.cell(reopened, r, 7) for r in range(3)], ["已批准", "已批准", "已驳回"])
        renamed = self.open_review(reordered, later, label="另一个变更单")
        self.assertEqual(self.cell(renamed, 0, 7), "待确认")

    def test_approving_position_or_overrides_does_not_mark_them_as_manual(self):
        position = self.change("顶部", {"position": "bottom"}, {"position": "top"})
        overrides = self.change("坐标", {"overrides": {}}, {"overrides": {"an": 8, "pos": [960, 100]}},
                                member="m_target")
        dialog = self.open_review(position, overrides)
        member = self.doc.members["m_target"]
        for row in (0, 1):
            self.select(dialog, row)
            self.assertTrue(dialog.approve_button.isEnabled())
            dialog.approve_button.click()
            self.assertEqual(self.cell(dialog, row, 7), "已批准")
            self.assertNotIn("pos_src", member.extra)
        self.assertEqual((member.role, member.overrides), ("top", {"an": 8, "pos": [960, 100]}))

    def test_import_rejects_cross_episode_requires_and_accepts_aliases(self):
        first = self.change("甲", {"start": 4000}, {"start": 4100})
        second = self.change("乙", {"hidden": False}, {"hidden": True}, episode="S01E02", requires=["甲"])
        with patch.object(self.window, "_help_message") as message:
            self.assertIsNone(self.open_review(first, second))
        self.assertIn("变更 乙 的 requires", message.call_args.args[-1])
        self.assertIn("同一集", message.call_args.args[-1])

        dialog = self.open_review(first, dict(second, episode=1))
        self.assertEqual([change.id for change in dialog.changes], ["甲", "乙"])
        first_fp, dependent_fp = dialog.fingerprints
        reopened = self.open_review(first, dict(second, episode=1, requires=[]))
        self.assertEqual(reopened.fingerprints[0], first_fp)
        self.assertNotEqual(reopened.fingerprints[1], dependent_fp)

    def test_requirements_wait_for_all_approvals_then_recheck_live_values(self):
        first = self.change("甲", {"start": 4000}, {"start": 4100})
        second = self.change(2, {"end": 6000}, {"end": 6100})
        child = self.change("丙", {"start": 4100, "end": 6100}, {"start": 4200}, requires=["甲", 2])
        stale_child = self.change("丁", {"end": 6200}, {"end": 6300}, requires=["甲"])
        dialog = self.open_review(child, first, second, stale_child)

        self.select(dialog, 0)
        self.assertEqual(self.cell(dialog, 0, 7), "先批准 甲、2")
        self.assertIsNone(dialog.model.data(dialog.model.index(0, 7), Qt.ItemDataRole.ForegroundRole))
        self.assertFalse(dialog.approve_button.isEnabled())
        self.assertTrue(dialog.reject_button.isEnabled())
        self.select(dialog, 2)
        dialog.approve_button.click()
        self.assertEqual(self.cell(dialog, 0, 7), "先批准 2")
        self.assertEqual(self.cell(dialog, 4, 7), "已过时")
        self.assertIsNotNone(dialog.model.data(dialog.model.index(4, 7), Qt.ItemDataRole.ForegroundRole))
        self.select(dialog, 3)
        dialog.approve_button.click()
        self.assertEqual(self.cell(dialog, 0, 7), "待确认")

        reopened = self.open_review(child, first, second, stale_child)
        self.select(reopened, 1)
        self.assertTrue(reopened.approve_button.isEnabled())
        reopened.approve_button.click()
        self.assertEqual(self.cell(reopened, 0, 7), "已批准")
        self.assertEqual(self.doc.group_time(self.doc.group("target")), (4200, 6100))
        self.session.editor.history.undo()
        self.assertEqual(self.doc.group_time(self.doc.group("target")), (4100, 6100))

    def test_rejected_requirement_blocks_approval_only_under_its_own_label(self):
        first = self.change("甲", {"start": 4000}, {"start": 4100})
        child = self.change("乙", {"start": 4100}, {"start": 4200}, requires=["甲"])
        dialog = self.open_review(first, child)
        self.select(dialog, 0)
        dialog.reject_button.click()
        self.assertEqual(self.cell(dialog, 1, 7), "已驳回 甲，无法批准")
        self.assertIsNone(dialog.model.data(dialog.model.index(1, 7), Qt.ItemDataRole.ForegroundRole))
        self.select(dialog, 1)
        self.assertFalse(dialog.approve_button.isEnabled())
        self.assertTrue(dialog.reject_button.isEnabled())
        other = self.open_review(first, child, label="另一个标签")
        self.assertEqual(self.cell(other, 1, 7), "先批准 甲")
        self.assertEqual(self.cell(self.open_review(first, child), 1, 7), "已驳回 甲，无法批准")

    def test_validation_error_jumps_and_switch_closes_review(self):
        good = self.change("甲", {"text": "旧文字"}, {"text": "新文字"}, member="m_target")
        invalid = self.change("乙", {"style": "CN", "text": "旧文字"}, {"style": "不存在"}, member="m_target")
        dialog = self.open_review(good, invalid)
        self.assertEqual(self.cell(dialog, 1, 7), "已过时")
        self.assertEqual(self.cell(dialog, 2, 7), "已过时")
        self.window.select_group("first")
        target = dialog.table.visualRect(dialog.model.index(0, 2)).center()
        QTest.mouseClick(dialog.table.viewport(), Qt.MouseButton.LeftButton, pos=target)
        QTest.mouseDClick(dialog.table.viewport(), Qt.MouseButton.LeftButton, pos=target)
        self.assertEqual(self.window.current_gid, "target")
        with patch.object(help_ui, "open_manual") as manual:
            QTest.keyClick(dialog, Qt.Key.Key_F1)
            manual.assert_called_once_with("changeset")
        self.session.editor.replace_editor_text("m_target", "人工已改")
        self.assertEqual(self.cell(dialog, 0, 7), "已过时")
        self.session.dirty = False
        self.window._switch_episode("S01E02")
        self.assertIsNone(self.window._changeset_review)
        self.assertEqual(self.window.session.episode.id, "S01E02")

    def test_decision_write_failure_rolls_back_and_can_retry(self):
        dialog = self.open_review(self.change("甲", {"start": 4000}, {"start": 4500}))
        self.select(dialog, 0)
        self.session.editor.replace_editor_text("m_target", "可重做的文字")
        self.session.editor.history.undo()
        self.session.dirty = False
        before = deepcopy(self.doc)
        with patch("subkit_app.views.changeset_review.write_json_atomic", side_effect=OSError("写入失败")):
            dialog.approve_button.click()
        self.assertIn("写入失败", dialog.message.text())
        self.assertFalse(dialog.path.exists())
        self.assertFalse(self.session.editor.history.done)
        self.assertEqual(len(self.session.editor.history.undone), 1)
        self.assertEqual(replace(self.doc, revision=before.revision), before)
        self.assertFalse(self.session.dirty)
        self.assertEqual(self.cell(dialog, 0, 7), "待确认")
        dialog.approve_button.click()
        self.assertEqual(self.doc.members["m_target"].start, 4500)
        self.assertEqual(self.cell(dialog, 0, 7), "已批准")

    def test_one_backup_per_open_review(self):
        first = self.change("甲", {"start": 4000}, {"start": 4100})
        second = self.change("乙", {"text": "旧文字"}, {"text": "新文字"}, member="m_target")
        dialog = self.open_review(first, second)
        for row in (0, 1):
            self.select(dialog, row)
            dialog.approve_button.click()
        self.assertEqual([self.cell(dialog, r, 7) for r in range(2)], ["已批准", "已批准"])
        self.assertEqual(len(list_backups(self.episode.dir)), 1)
        self.assertEqual(len(self.session.editor.history.done), 2)
