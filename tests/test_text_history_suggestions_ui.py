"""Offscreen checks for suggestions through the source panel and changeset review."""

import json
import unittest
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog

from subkit.core.suggestions import suggestion_record
from subkit.core.text_history import TextHistory
from subkit.core.text_origin import current_text
from subkit.model.serialize import read_json
from subkit_app import help as help_ui
from subkit_app.views.group_table import OVERWRITTEN_ONLY, SUGGESTIONS_ONLY
from tests import test_changeset_review_ui as review_ui
from tests import test_text_history_panel as panel_ui
from tests import test_text_origin_ui as origin_ui


AT = "2026-12-11T00:00:00+11:00"
QUEUED = "已驳回。未采纳的建议随下次保存写入修改历史。"


class SuggestionsUI(unittest.TestCase):
    setUpClass = panel_ui.TextHistoryPanel.__dict__["setUpClass"]
    dispose = panel_ui.TextHistoryPanel.dispose
    session = panel_ui.TextHistoryPanel.session
    member = panel_ui.TextHistoryPanel.member
    edit = panel_ui.TextHistoryPanel.edit
    click_link = panel_ui.TextHistoryPanel.click_link
    filtered_groups = origin_ui.TextOriginUI.filtered_groups

    def setUp(self):
        panel_ui.TextHistoryPanel.setUp(self)

    def history_anchors(self):
        anchors = []
        block = self.panel.document().begin()
        while block.isValid():
            for fragment in block:
                href = fragment.fragment().charFormat().anchorHref()
                if href.startswith("adopt:"):
                    anchors.append(href)
            block = block.next()
        return anchors

    def change(self, expected="你好啊", proposed="你好呀", **overrides):
        return dict(id="B-017", episode=self.episode.id, group=self.gid, member=self.mid,
                    expect={"text": expected}, set={"text": proposed}, reason="复核理由") | overrides

    def open_review(self, *changes, **metadata):
        path = self.path / "建议.json"
        payload = dict(format="duosub-changeset", format_version=1, label="审议稿", changes=changes) | metadata
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(path), "")):
            self.window.action_hub.action("file.import_changeset").trigger()
        return self.window._changeset_review

    def reject(self, dialog, row=0, *, status="已驳回"):
        review_ui.ChangesetReviewUI.select(dialog, row)
        self.assertTrue(dialog.reject_button.isEnabled())
        dialog.reject_button.click()
        self.assertEqual(dialog.model.index(row, 7).data(), status)

    def filter_suggestions(self):
        combo = self.window.filter_box
        i = combo.findData(SUGGESTIONS_ONLY)
        self.assertEqual(combo.itemText(i - 1), OVERWRITTEN_ONLY)
        self.assertEqual(combo.itemText(i), "只看有未采纳建议的行")
        combo.setCurrentIndex(i)

    def test_immediate_rejection_displays_original_diff_and_refreshes_filter(self):
        self.filter_suggestions()
        self.assertEqual(self.filtered_groups(), [])
        dialog = self.open_review(self.change(), author="校对员<甲>", batch="第二轮")
        saved = self.session.episode.dir / "document.json"
        original_bytes = saved.read_bytes()
        self.reject(dialog)
        self.assertTrue(dialog.message.isHidden())
        self.assertFalse(self.session.dirty)
        self.assertEqual(saved.read_bytes(), original_bytes)
        self.assertEqual(self.history.pending, [])
        record, = self.history.records
        self.assertEqual({k: record[k] for k in ("type", "target", "author", "batch", "reason", "verdict",
                                                 "decided_by", "item", "source", "import")},
                         {"type": "suggestion", "target": "original", "author": "校对员<甲>", "batch": "第二轮",
                          "reason": "复核理由", "verdict": "rejected", "decided_by": "你", "item": "B-017",
                          "source": "changeset_review", "import": None})
        self.assertEqual(self.filtered_groups(), [self.gid])
        self.assertEqual(self.panel.toPlainText().splitlines()[:4], [
            "翻译（简中） · 现在与原字幕相同", "版本（共 1 版 · 另有 1 条未采纳的建议）", "第 0 版 · 原字幕 · 你好啊",
            "未采纳的建议 · 校对员<甲> · 第二轮 · 复核理由 · 裁定：未采纳 · 你 · 你好啊呀   改用这一版",
        ])
        paragraph = self.panel.document().find("未采纳的建议 ·").block()
        cursor = self.panel.document().find("复核理由")
        self.assertGreater(paragraph.blockFormat().leftMargin(), 0)
        self.assertEqual(cursor.charFormat().foreground().color().name(), "#8c959f")
        self.assertTrue(self.panel.document().find("呀", cursor).charFormat().fontUnderline())

    def test_click_adopt_undo_redo_restores_filter_and_adoption_state_on_reload(self):
        dialog = self.open_review(self.change(), batch="审议第二轮")
        self.reject(dialog)
        dialog.close()
        record, = self.history.records
        href = f"adopt:{self.mid}:{record['id']}"
        self.filter_suggestions()
        self.click_link("改用这一版", href)
        history = self.session.editor.history
        self.assertEqual(len(history.done), 1)
        self.assertEqual(current_text(self.session.doc.members[self.mid]), "你好呀")
        self.assertEqual(self.window.statusBar().currentMessage(), "已改用建议（可撤销）")
        adoption, = history.done[-1].text_records
        self.assertEqual((adoption["by"], adoption["tool"], adoption["op"], adoption["reason"],
                          adoption["adopted_suggestion"]),
                         ("manual", "DuoSub", "改用建议", "改用建议：审议第二轮", record["id"]))
        self.assertIn("已改用（第 1 版）", self.panel.toPlainText())
        self.assertEqual(self.history_anchors(), [])
        self.assertEqual(self.filtered_groups(), [])

        history.undo()
        self.assertEqual(current_text(self.session.doc.members[self.mid]), "你好啊")
        self.assertEqual(self.history_anchors(), [href])
        self.assertEqual(self.filtered_groups(), [self.gid])
        self.session.save()
        reopened = self.project.episode(self.episode.id)
        self.assertEqual(reopened.text_history.suggestion_state(record, reopened.document.members[self.mid]), "open")

        history.redo()
        self.assertEqual(current_text(self.session.doc.members[self.mid]), "你好呀")
        self.assertIn("已改用（第 1 版）", self.panel.toPlainText())
        self.assertEqual(self.history_anchors(), [])
        self.assertEqual(self.filtered_groups(), [])
        self.session.save()
        reopened = self.project.episode(self.episode.id)
        self.assertEqual(reopened.text_history.suggestion_state(record, reopened.document.members[self.mid]), "adopted")

    def test_rewritten_note_and_adopting_original_preserves_source(self):
        original = self.session.doc.members[self.mid]
        identities = {r.identity(i) for r in original.runs if r.kind == "text" for i in range(len(r.text))}
        self.edit("旧改稿")
        self.edit("改写稿")
        doc, ep = self.session.doc, self.session.episode
        member = doc.members[self.mid]
        entries = self.history.version_list(member, doc, ep.sources)
        restored = suggestion_record(ep.id, member, entries[1],
                                     dict(text="你好啊", batch="再校", verdict="pending"), AT, source="file")
        rewritten = suggestion_record(ep.id, member, entries[0],
                                      dict(text="初次建议", batch="一校", verdict="rewritten", adopted_text="改写稿",
                                           verdict_reason="措辞调整"), AT, source="file")
        self.history.add_suggestions([restored, rewritten], doc)
        self.window._suggestions_changed(self.gid)
        plain = self.panel.toPlainText()
        self.assertIn("待定的建议 · 再校 · 裁定：待定", plain)
        self.assertIn("建议原文（改写后采纳） · 一校 · 裁定：改写后采纳 · 措辞调整", plain)
        self.assertIn("改写后写入的是第 2 版", plain)
        self.assertEqual(self.history_anchors(), [f"adopt:{self.mid}:{restored['id']}"])
        self.click_link("改用这一版", f"adopt:{self.mid}:{restored['id']}")
        member = doc.members[self.mid]
        self.assertEqual(current_text(member), "你好啊")
        self.assertEqual({r.identity(i) for r in member.runs if r.kind == "text" for i in range(len(r.text))},
                         identities)

    def test_queued_rejection_survives_save_and_autosave_recovery(self):
        self.edit("未保存版")
        dialog = self.open_review(self.change("未保存版"))
        self.reject(dialog, status="已驳回 · 手改")
        self.assertEqual(dialog.message.text(), QUEUED)
        self.assertFalse(dialog.message.isHidden())
        self.assertFalse(self.history.path.exists())
        target, suggestion = self.history.pending
        self.assertEqual((suggestion["target"], suggestion["author"], suggestion["batch"]),
                         (target["id"], "变更单", "审议稿"))
        episode = self.session.episode
        journal = episode.dir / "journal"
        self.assertEqual(TextHistory.load_autosave(journal), [target, suggestion])
        # Compare the real autosave and saved document, as on application restart.
        recovered = self.project.episode(episode.id)
        snapshot, _ = recovered.autosave_recovery()
        recovered.accept_autosave(snapshot)
        self.assertEqual(recovered.text_history.pending, [target, suggestion])
        self.assertTrue(recovered.text_history.has_open_suggestions(recovered.document.members[self.mid]))
        self.session.save()
        self.assertEqual(self.history.pending, [])
        on_disk = self.project.episode(episode.id)
        self.assertEqual(on_disk.text_history.records[-2:], (target, suggestion))
        self.assertIsNone(on_disk.autosave_recovery())

    def test_rejection_with_option_off_no_text_or_no_target_and_on_decision_error(self):
        action = self.window.action_hub.action("tools.record_rejected")
        self.assertTrue(action.isChecked())
        dialog = self.open_review(self.change())
        action.trigger()
        self.assertFalse(self.window.settings.value("history/record_rejected", True, type=bool))
        self.reject(dialog)
        self.assertTrue(dialog.message.isHidden())
        self.assertFalse(self.history.path.exists())
        action.trigger()
        dialog = self.open_review(self.change("不存在", id="unmatched"),
                                  self.change(id="no-text", expect={"source_tags_off": False},
                                              set={"source_tags_off": True}),
                                  self.change(id="io-failure", proposed="另一个建议"))
        for index in (0, 1):
            self.reject(dialog, index)
            self.assertTrue(dialog.message.isHidden())
        review_ui.ChangesetReviewUI.select(dialog, 2)
        with patch("subkit_app.views.changeset_review.write_json_atomic", side_effect=OSError("测试写入错误")):
            dialog.reject_button.click()
        self.assertIn("测试写入错误", dialog.message.text())
        self.assertEqual(len(read_json(dialog.path)["decisions"]), 3)
        self.assertFalse(self.history.has_suggestions)

    def test_recording_option_f1_opens_its_manual_section(self):
        action = self.window.action_hub.action("tools.record_rejected")
        self.assertEqual(action.text(), "驳回变更单条目时记成未采纳的建议")
        self.assertEqual(action.property("help_anchor"), "text-history-suggestions")
        menu = next(item.menu() for item in self.window.tools_menu.actions() if item.text() == "修改历史")
        menu.popup(self.window.pos())
        menu.setActiveAction(action)
        self.app.processEvents()
        with patch.object(help_ui, "open_manual") as opener:
            QTest.keyClick(menu, Qt.Key.Key_F1)
            opener.assert_called_once_with("text-history-suggestions")
        menu.close()
