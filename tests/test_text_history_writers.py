"""Writer attribution for stored subtitle text, including per-entry approvals."""

from hashlib import sha256
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from subkit.core import batch, changeset, listening, merge, passages, review_import
from subkit.core.ops import Editor
from subkit.core.text_history import TextHistory
from subkit.listening import Candidate, ListeningResult
from subkit.model.document import Document, Group, Run
from tests import test_batch_core as batch_fixture
from tests import test_changeset_review_ui as changeset_ui
from tests import test_listening_mainwindow as listening_ui
from tests import test_passages as passage_fixture
from tests import test_review_import_ui as review_ui
from tests.test_merge_joint import joint_doc
from tests.test_text_origin import single


class WriterAssertions:
    def assert_writer(self, record, before, after, tool, *, by="tool", approved_by=None):
        self.assertEqual(
            (record["type"], record["before"], record["after"], record["by"], record["tool"], record["approved_by"]),
            ("text", before, after, by, tool, approved_by),
        )

    def attach_history(self, editor):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        history = TextHistory(path, editor.doc.episode)
        history.attach(editor)
        self.addCleanup(history.detach)
        return history


class CoreWriters(WriterAssertions, unittest.TestCase):
    def test_changeset_records_tool_and_no_approval_in_core(self):
        for report in (False, True):
            with self.subTest(report=report):
                doc, sources = single("旧文字")
                editor = Editor(doc, sources)
                history = self.attach_history(editor)
                change = changeset.Change("change", "E1", "g", None, "m", {"text": "旧文字"}, {"text": "新文字"}, None)
                if report:
                    rows, _ = changeset.apply_changes_with_report(editor, [change], label="测试", episode="E1")
                    self.assertEqual([row["status"] for row in rows], ["ok"])
                else:
                    changeset.apply_changes(editor, [change], label="测试")
                record, = history.pending
                self.assert_writer(record, "旧文字", "新文字", "改动集")

    def test_review_import_records_tool_and_no_approval_in_core(self):
        doc, sources = single("銀行軟體")
        editor = Editor(doc, sources)
        history = self.attach_history(editor)
        item = review_import.Answer("g", "zh-Hant", "text", "銀行", "銀行", "銀號", "复核")
        suggestion = review_import.match(doc, sources, None, item)
        self.assertTrue(review_import.apply(editor, suggestion))
        record, = history.pending
        self.assert_writer(record, "銀行軟體", "銀號軟體", "审议包导入")

    def test_listening_records_tool_and_no_approval_in_core(self):
        doc, sources = single("你好")
        editor = Editor(doc, sources)
        history = self.attach_history(editor)
        candidate = Candidate("こんにちは", 100, 1000, ["fixture"], "")
        result = ListeningResult([candidate], {}, 0, 1200, "test", [])
        mid = listening.adopt(editor, "g", candidate, candidate.text, 100, 1000, result)
        record, = history.pending
        self.assertEqual(record["member"], mid)
        self.assert_writer(record, None, "こんにちは", "AI听译")

    def test_insert_passage_records_tool(self):
        sample = Document("sample", groups=[Group("g", "song")])
        passage_fixture.member(sample, "g", "m", "天空")
        doc = Document("target")
        editor = Editor(doc, {})
        history = self.attach_history(editor)
        plan = passages.plan(doc, passage_fixture.recorded(sample), passage_fixture.match())
        action, = plan.lines[0].actions
        self.assertEqual(action.kind, "insert_group")
        self.assertEqual(passages.apply(editor, plan, [action.id]).inserted_lines, 1)
        record, = history.pending
        self.assert_writer(record, None, "天空", "重复段落")

    def test_batch_hiding_records_each_tool_and_only_actual_changes(self):
        cases = (
            ("♪うた♪", batch._hide_effect_overlap, ([(100, 550)],), "批量隐藏重叠歌词"),
            ("ウゥ…", batch._hide_unpaired_interjections, (), "批量隐藏语气词"),
        )
        for text, hide, args, tool in cases:
            with self.subTest(tool=tool):
                doc, sources = single(text)
                member = doc.members["m"]
                member.lang, member.lane = "ja", "original"
                editor = Editor(doc, sources)
                history = self.attach_history(editor)
                episode = SimpleNamespace(document=doc, sources=sources)
                self.assertEqual(hide(episode, *args, editor=editor), 1)
                self.assertEqual(hide(episode, *args, editor=editor), 0)
                record, = history.pending
                self.assert_writer(record, text, "", tool)

    def test_merge_joint_cut_uses_tool_when_recording(self):
        doc = joint_doc()
        editor = Editor(doc, {})
        history = self.attach_history(editor)
        original = doc.members["jp"].text
        # Merge normally constructs a fresh baseline. Supply its temporary editor with a recorder.
        with patch("subkit.core.ops.Editor", return_value=editor):
            self.assertEqual(merge.split_joint_groups(doc, "cut"), 1)
        by_text = {record["after"]: record for record in history.pending}
        self.assertEqual(set(by_text), {"で どんな奴や", "自分の狙とるその子供っちゅうのは"})
        self.assert_writer(by_text["で どんな奴や"], original, "で どんな奴や", "合并自动拆分")
        self.assert_writer(by_text["自分の狙とるその子供っちゅうのは"], None,
                           "自分の狙とるその子供っちゅうのは", "合并自动拆分")


class SeasonWriter(WriterAssertions, unittest.TestCase):
    setUp = batch_fixture.BatchCoreTests.setUp
    put = batch_fixture.BatchCoreTests.put
    run_fast = batch_fixture.BatchCoreTests.run_fast

    def test_season_persists_hiding_attribution_with_document_stamp(self):
        key = "S01E001"
        self.put(key + ".ass", batch_fixture.ass_text([(100, 300, "Chinese", "啊")]))
        self.put(key + ".srt", "1\n00:00:01,000 --> 00:00:03,000\nウゥ…\n\n"
                             "2\n00:00:10,000 --> 00:00:11,000\nオラ オラ オラ！\n")
        result = self.run_fast(batch.BatchOptions(require_video=False))
        row, = result.episodes
        self.assertEqual(row.status, "完成", row.reason)
        self.assertEqual(row.hidden_interjections, 1)
        episode = batch.Project.open(result.project).episode(key)
        baseline, record = episode.text_history.records
        self.assertEqual(baseline["type"], "baseline")
        self.assert_writer(record, "オラ オラ オラ！", "", "批量隐藏语气词")
        member = episode.document.members[record["member"]]
        self.assertEqual(member.extra["text_src"], {"by": "tool", "v": record["id"]})


class MainWindowWriters(WriterAssertions, changeset_ui.ToolchainUI, unittest.TestCase):
    def change(self):
        return changeset.Change("change", self.episode.id, "target", None, "m_target",
                                {"text": "旧文字"}, {"text": "新文字"}, None)

    def test_inner_tool_overrides_mainwindow_edit(self):
        self.assertTrue(self.window._edit(lambda: changeset.apply_changes(
            self.session.editor, [self.change()], label="自动写入")))
        record, = self.episode.text_history.pending
        self.assert_writer(record, "旧文字", "新文字", "改动集")

    def test_plain_typed_edit_is_manual(self):
        self.window._on_text("m_target", "键入文字")
        record, = self.episode.text_history.pending
        self.assert_writer(record, "旧文字", "键入文字", "DuoSub", by="manual")

    def test_changeset_dialog_approval_is_tool_with_manual_approval(self):
        change = self.change()
        dialog = changeset_ui.ChangesetReviewUI.open_review(
            self, dict(id=change.id, episode=change.episode, group=change.group, member=change.member,
                       expect=change.expect, set=change.values), label="测试批准")
        changeset_ui.ChangesetReviewUI.select(dialog, 0)
        self.assertTrue(dialog.approve_button.isEnabled())
        dialog.approve_button.click()
        batch_record, record = self.episode.text_history.pending
        self.assert_writer(record, "旧文字", "新文字", "改动集", approved_by="manual")
        self.assertEqual(batch_record, dict(type="batch", id=record["batch"], at=record["at"], label="测试批准",
                                            by="tool", author=None, tool="改动集",
                                            changeset_sha=sha256((self.path / "导入.json").read_bytes()).hexdigest()))


class ReviewDialogWriter(WriterAssertions, unittest.TestCase):
    setUpClass = review_ui.ReviewAnswersUI.__dict__["setUpClass"]
    setUp = review_ui.ReviewAnswersUI.setUp
    dispose = review_ui.ReviewAnswersUI.dispose
    dialog = review_ui.ReviewAnswersUI.dialog

    def test_review_approval_is_tool_with_manual_approval(self):
        history = self.attach_history(self.ed)
        item = review_ui.answer(kind="text", target="银行", lang="zh-Hans", old="银行", new="银号")
        dialog = self.dialog([item])
        self.assertTrue(dialog.rows[0].buttons["采用"].isEnabled())
        dialog.rows[0].buttons["采用"].click()
        record, = history.pending
        self.assert_writer(record, "银行软件", "银号软件", "审议包导入", approved_by="manual")


class ListeningDialogWriter(WriterAssertions, unittest.TestCase):
    setUpClass = listening_ui.ListeningMainWindow.__dict__["setUpClass"]
    setUp = listening_ui.ListeningMainWindow.setUp
    _dispose = listening_ui.ListeningMainWindow._dispose
    group = listening_ui.ListeningMainWindow.group
    select = listening_ui.ListeningMainWindow.select
    prepare = listening_ui.ListeningMainWindow.prepare
    dialog = listening_ui.ListeningMainWindow.dialog

    def test_candidate_approval_is_tool_with_manual_approval(self):
        self.prepare()
        history = self.attach_history(self.session.editor)
        _, dialog = self.dialog()
        self.assertTrue(dialog.choose())
        record, = history.pending
        self.assert_writer(record, None, "風船はいかがですか", "AI听译", approved_by="manual")

    def test_typing_without_candidate_is_manual(self):
        self.prepare()
        history = self.attach_history(self.session.editor)
        _, dialog = self.dialog()
        dialog.candidate = Candidate("手で入力", dialog.candidate.start_ms, dialog.candidate.end_ms, [], "", kind="manual")
        self.assertTrue(dialog.choose())
        record, = history.pending
        self.assert_writer(record, None, "手で入力", "DuoSub", by="manual")


if __name__ == "__main__":
    unittest.main()
