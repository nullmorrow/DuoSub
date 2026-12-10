"""Offscreen tests for the source panel's text versions and history actions."""

import json
import unittest
from unittest.mock import patch

from PySide6.QtCore import Qt, QUrl
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

from subkit.core.changeset import apply_changes, parse_changeset
from subkit.core.text_origin import SAME, current_text
from subkit_app.views.group_editor import _OriginLine
from subkit_app.views.group_table import C_CN
from tests import test_text_origin_ui as origin_ui


class TextHistoryPanel(unittest.TestCase):
    setUpClass = origin_ui.TextOriginUI.__dict__["setUpClass"]
    dispose = origin_ui.TextOriginUI.dispose
    session = origin_ui.TextOriginUI.session
    member = origin_ui.TextOriginUI.member
    index = origin_ui.TextOriginUI.index

    def setUp(self):
        origin_ui.TextOriginUI.setUp(self)
        self.enterContext(patch("subkit.core.text_history._now", return_value="2026-12-10T18:01:02+11:00"))
        member = self.member("你好啊")
        self.mid, self.gid = member.id, member.group
        self.panel = self.window.source
        self.history = self.session.episode.text_history
        self.editor = self.session.editor
        self.window.select_group(self.gid)

    def edit(self, text):
        self.window._on_text(self.mid, text)

    def apply(self, text, *, author="Claude"):
        change = dict(id=1, episode=self.episode.id, group=self.gid, member=self.mid,
                      expect={"text": current_text(self.session.doc.members[self.mid])},
                      set={"text": text}, reason="统一称呼")
        payload = dict(format="duosub-changeset", format_version=1, label="初修", changes=[change])
        if author is not None:
            payload["author"] = author
        changeset = parse_changeset(json.dumps(payload, ensure_ascii=False))
        apply_changes(self.editor, changeset.changes, label=changeset.label, changeset=changeset)
        return self.history.pending[-1]["id"]

    def tooltip(self):
        return self.index(self.gid, C_CN).data(Qt.ItemDataRole.ToolTipRole).splitlines()[-1]

    def origin_label(self):
        return dict(self.window.editor.cn_edits)[self.mid].parentWidget().findChild(_OriginLine)

    def history_anchors(self):
        anchors = []
        block = self.panel.document().begin()
        while block.isValid():
            for fragment in block:
                href = fragment.fragment().charFormat().anchorHref()
                if href.startswith(("revert:", "keep:")):
                    anchors.append(href)
            block = block.next()
        return anchors

    def click_link(self, label, href):
        self.assertIn(href, self.history_anchors())
        self.window.dock_source.show()
        self.window.dock_source.raise_()
        self.app.processEvents()
        cursor = self.panel.document().find(label)
        self.assertFalse(cursor.isNull())
        cursor.setPosition(cursor.selectionStart() + 1)
        self.panel.setTextCursor(cursor)
        self.panel.ensureCursorVisible()
        self.app.processEvents()
        point = self.panel.cursorRect(cursor).center()
        self.assertEqual(self.panel.anchorAt(point), href)
        QTest.mouseClick(self.panel.viewport(), Qt.MouseButton.LeftButton, pos=point)

    def test_b1_three_versions_have_exact_text_links_and_diff(self):
        tool = self.apply("你好呀")
        self.edit("您好呀")
        self.assertFalse(self.history.path.exists())
        self.assertIn("版本（共 3 版）", self.panel.toPlainText().splitlines())   # unsaved edits show already
        self.session.save()
        self.assertEqual(self.panel.toPlainText().splitlines()[:7], [
            "翻译（简中） · 改过",
            "现在：您好呀",
            "原字幕：你好啊",
            "版本（共 3 版）",
            "第 0 版 · 原字幕 · 你好啊   退回到这一版",
            "第 1 版 · Claude · 初修 · 统一称呼 · 12-10 18:01 · 你好啊呀   退回到这一版",
            "第 2 版 · 手改 · 12-10 18:01 · 你您好呀",
        ])
        self.assertEqual(self.history_anchors(), [f"revert:{self.mid}:0", f"revert:{self.mid}:{tool}"])
        doc = self.panel.document()
        version = doc.find("第 1 版")
        for char, color, underline, strike in (("啊", "#cf222e", False, True), ("呀", "#1a7f37", True, False)):
            fmt = doc.find(char, version).charFormat()
            self.assertEqual((fmt.foreground().color().name(), fmt.fontUnderline(), fmt.fontStrikeOut()),
                             (color, underline, strike))
        self.assertEqual(self.origin_label().toolTip(), "原字幕：你好啊　共 3 版")
        self.assertEqual(self.tooltip(), "原字幕的翻译（简中）：你好啊（手改 · 共 3 版）")
        self.click_link("退回到这一版", f"revert:{self.mid}:0")
        self.assertEqual(current_text(self.session.doc.members[self.mid]), "你好啊")
        self.assertEqual(self.session.origins.get(self.mid).status, SAME)
        self.assertEqual(self.history.pending[-1]["op"], "退回到第 0 版")
        self.assertEqual(self.panel.toPlainText().splitlines()[:2],
                         ["翻译（简中） · 现在与原字幕相同", "版本（共 4 版）"])
        self.assertEqual(self.origin_label().toolTip(), "原字幕：你好啊　共 4 版")

    def test_separator_and_undone_version_styles(self):
        member = self.member("あっ 今日は いい天気だね")
        self.window.select_group(member.group)
        self.editor.insert_text(member.id, 3, "追加 ")
        self.editor.split(member.group, jp_at=self.editor.visible_text(member.id).index("今日"))
        self.session.save()
        document = self.panel.document()
        separator = document.find("在这里拆成两行")
        self.assertFalse(separator.isNull())
        self.assertTrue(separator.charFormat().fontItalic())
        self.assertEqual(separator.charFormat().foreground().color().name(), "#8c959f")
        self.assertTrue(separator.block().next().text().startswith("第 "))
        self.editor.history.undo()
        self.editor.history.undo()
        lines = self.panel.toPlainText().splitlines()
        self.assertIn("原声（日语） · 现在与原字幕相同", lines)
        self.assertEqual(sum("（已撤销）" in line for line in lines), 2)
        undone = document.find("（已撤销）")
        self.assertEqual(undone.charFormat().foreground().color().name(), "#8c959f")
        self.assertTrue(undone.block().text().endswith("（已撤销）   退回到这一版"))

    def test_before_history_version_has_no_link_and_number_matches_revert(self):
        self.history.detach()
        self.edit("你早啊")
        self.session.save()
        self.history.load(self.session.doc)
        self.history.attach(self.editor)
        other = self.member("こんにちは")
        self.window._on_text(other.id, "こんばんは")
        self.session.save()
        self.assertEqual(self.panel.toPlainText().splitlines()[3:6], [
            "版本（共 2 版）",
            "第 0 版 · 原字幕 · 你好啊   退回到这一版",
            "第 1 版 · 来源不详（开始留痕之前） · 你好早啊",
        ])
        self.assertEqual(self.history_anchors(), [f"revert:{self.mid}:0", f"revert:{other.id}:0"])
        self.assertEqual(self.origin_label().toolTip(), "改过 · 来源不详（开始留痕之前）　原字幕：你好啊")
        self.assertEqual(self.tooltip(), "原字幕的原声（日语）：こんにちは（手改 · 共 2 版）")
        self.assertIn("原字幕的翻译（简中）：你好啊（来源不详（开始留痕之前） · 共 2 版）",
                      self.index(self.gid, C_CN).data(Qt.ItemDataRole.ToolTipRole).splitlines())

        tool = self.apply("你早呀")
        self.assertIn("原字幕的翻译（简中）：你好啊（Claude · 共 3 版）",
                      self.index(self.gid, C_CN).data(Qt.ItemDataRole.ToolTipRole).splitlines())
        self.edit("真早呀")
        self.assertEqual(self.panel.toPlainText().splitlines()[3:8], [
            "版本（共 4 版）",
            "第 0 版 · 原字幕 · 你好啊   退回到这一版",
            "第 1 版 · 来源不详（开始留痕之前） · 你好早啊",
            "第 2 版 · Claude · 初修 · 统一称呼 · 12-10 18:01 · 你早啊呀   退回到这一版",
            "第 3 版 · 手改 · 12-10 18:01 · 你真早呀",
        ])
        self.panel.anchorClicked.emit(QUrl(f"revert:{self.mid}:{tool}"))
        self.assertEqual(current_text(self.session.doc.members[self.mid]), "你早呀")
        self.assertEqual(self.history.pending[-1]["op"], "退回到第 2 版")

    def test_by_text_revert_link_announces_the_source_owner(self):
        first = self.member("こんにちは")
        neighbour = self.member("あっ 今日は いい天気だね")
        self.window.select_group(first.group)
        self.editor.insert_text(first.id, 5, "！")
        record_id = self.history.pending[-1]["id"]
        self.editor.move_phrase(first.group, "original", "tail_to_next", at=3)
        self.session.save()
        href = f"revert:{first.id}:{record_id}"
        self.assertIn(href, self.history_anchors())
        neighbour_runs = list(neighbour.runs)
        status = self.window.statusBar()
        self.window.watch_mode = True
        self.addCleanup(setattr, self.window, "watch_mode", False)
        with (patch.object(self.editor, "revert_text", wraps=self.editor.revert_text) as revert,
              patch.object(status, "showMessage", wraps=status.showMessage) as show,
              patch.object(self.window.player, "message") as message):
            self.panel.anchorClicked.emit(QUrl(href))
        revert.assert_called_once_with(first.id, record_id, history=self.history)
        self.assertEqual(current_text(first), "こんにちは！")
        self.assertEqual(neighbour.runs, neighbour_runs)
        expected = "原字已在第 3 行，按文字退回"
        show.assert_called_once_with(expected, 8000)
        message.assert_called_once_with(expected, 2500)
        self.assertEqual(status.currentMessage(), expected)

    def test_keep_link_writes_only_ack_and_refreshes_views(self):
        self.edit("你好呀")
        manual_id = self.history.pending[-1]["id"]
        tool_id = self.apply("您好呀", author=None)
        self.session.save()
        self.assertIn("手改被工具覆盖：退回到手改版 保留工具版本",
                      self.panel.toPlainText().splitlines())
        keep = f"keep:{self.mid}:{tool_id}"
        self.assertIn(f"revert:{self.mid}:{manual_id}", self.history_anchors())
        self.assertEqual(self.tooltip(), "原字幕的翻译（简中）：你好啊（手改被覆盖 · 共 3 版）")
        saved = self.session.episode.dir / "document.json"
        before_doc, before_history = saved.read_bytes(), self.history.path.read_bytes()
        revision = self.session.doc.revision
        with patch.object(self.window.model, "refresh_groups", wraps=self.window.model.refresh_groups) as row:
            self.click_link("保留工具版本", keep)
        row.assert_called_once_with({self.gid})
        self.assertEqual(saved.read_bytes(), before_doc)
        written = self.history.path.read_bytes()
        self.assertTrue(written.startswith(before_history))
        ack, = map(json.loads, written[len(before_history):].splitlines())
        self.assertEqual((ack["type"], ack["member"], ack["of"]), ("ack", self.mid, tool_id))
        self.assertEqual(self.session.doc.revision, revision)
        self.assertFalse(self.session.dirty)
        self.assertEqual(self.history.mark_state(self.session.doc.members[self.mid]), "tool")
        self.assertNotIn("手改被工具覆盖：", self.panel.toPlainText())
        self.assertNotIn("退回到手改版", self.panel.toPlainText())
        self.assertNotIn("保留工具版本", self.panel.toPlainText())
        self.assertNotIn(keep, self.history_anchors())
        self.assertEqual(self.tooltip(), "原字幕的翻译（简中）：你好啊（工具：改动集 · 共 3 版）")
        self.assertEqual(self.origin_label().toolTip(), "原字幕：你好啊　共 3 版")

    def test_keep_failure_preserves_warning_and_document_state(self):
        self.edit("你好呀")
        tool_id = self.apply("您好呀")
        self.session.save()
        before = self.history.path.read_bytes()
        with (patch.object(self.history, "ack", side_effect=OSError("无法写入")),
              patch.object(QMessageBox, "warning") as warning):
            self.panel.anchorClicked.emit(QUrl(f"keep:{self.mid}:{tool_id}"))
        warning.assert_called_once_with(self.window, "双语字幕工坊", "保存修改历史失败：无法写入")
        self.assertEqual(self.history.path.read_bytes(), before)
        self.assertEqual(self.history.mark_state(self.session.doc.members[self.mid]), "manual_overwritten")
        self.assertFalse(self.session.dirty)

    def test_phase_one_html_is_unchanged_without_history_records_or_object(self):
        group = self.session.doc.group(self.gid)
        self.assertFalse(self.history.has_records)
        self.edit("你好")
        self.assertFalse(self.history.path.exists())
        self.assertTrue(self.history.has_records)
        self.assertEqual(self.panel.toPlainText().splitlines()[:4],
                         ["翻译（简中） · 改过", "现在：你好", "原字幕：你好啊", "版本（共 2 版）"])
        self.assertEqual(self.tooltip(), "原字幕的翻译（简中）：你好啊（手改 · 共 2 版）")
        # Without a history object the panel is exactly the phase-1 comparison.
        self.panel.set_data(self.session.doc, self.session.episode.sources, self.session.origins,
                            languages=self.project.languages)
        self.panel.show_group(group)
        self.assertEqual(self.panel.toPlainText().splitlines()[:3],
                         ["翻译（简中） · 改过", "现在：你好", "原字幕：你好啊"])
        self.assertNotIn("版本（", self.panel.toHtml())
        self.assertEqual(self.history_anchors(), [])
        other = self.member("あっ 今日は いい天気だね")
        self.panel.anchorClicked.emit(QUrl(f"g:{other.group}"))
        self.assertEqual(self.window.current_gid, other.group)
