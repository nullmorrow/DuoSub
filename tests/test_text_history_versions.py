"""Versions, reverts, writer marks and comparison baselines for text history."""

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest
from unittest.mock import patch

from subkit.core.changeset import apply_changes, parse_changeset
from subkit.core.ops import Editor, RevertResult
from subkit.core.text_history import NEW, TextHistory, VersionEntry
from subkit.core.text_origin import SAME, TextOrigins, current_text, hidden_pieces, judge
from subkit.model.document import Annotation, Document, Group, Member, Run
from subkit.model.serialize import document_to_json, load_document, run_from_json, save_document
from subkit.model.validate import validate
from tests import test_stage0 as stage0
from tests.test_text_origin import single


AT = "2026-12-10T18:01:02+11:00"
ORIGINAL = "原句"


class VersionsTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.doc, self.sources = single(ORIGINAL)
        self.editor = Editor(self.doc, self.sources)
        self.history = TextHistory(self.folder, "E1")
        self.addCleanup(self.history.detach)
        self.enterContext(patch("subkit.core.text_history._now", return_value=AT))

    @property
    def member(self):
        return self.doc.members["m"]

    def entries(self):
        return self.history.version_list(self.member, self.doc, self.sources)

    def apply(self, *changes):
        payload = dict(format="duosub-changeset", format_version=1, label="初修", author="Claude", changes=[
            dict(id=i, episode="E1", group=self.doc.members[mid].group, member=mid,
                 expect={"text": current_text(self.doc.members[mid])}, set={"text": after}, reason="统一称呼")
            for i, (mid, after) in enumerate(changes, 1)
        ])
        changeset = parse_changeset(json.dumps(payload, ensure_ascii=False))
        apply_changes(self.editor, changeset.changes, label=changeset.label, changeset=changeset)

    def add_member(self, mid, text):
        gid = f"g-{mid}"
        member = Member(mid, gid, "zh-Hant", "translation", "dialogue", 1200, 2000,
                        runs=[Run(text, ins=f"i-{mid}", b=len(text))])
        self.doc.members[mid] = member
        self.doc.groups.append(Group(gid, members=[mid]))
        self.doc.structure_changed()
        return member

    def test_b1_changeset_then_manual_shows_exact_version_fields(self):
        self.history.attach(self.editor)
        self.apply(("m", "第一稿"))
        with self.editor.writing(by="manual"):
            self.editor.replace_text("m", "手改稿")
        batch, tool, manual = self.history.pending
        self.assertEqual(batch["label"], "初修")
        self.assertEqual(self.entries(), [
            VersionEntry(0, ORIGINAL, "原字幕"),
            VersionEntry(1, "第一稿", "Claude", record_id=tool["id"], previous_text=ORIGINAL,
                         batch_label="初修", reason="统一称呼", at=AT),
            VersionEntry(2, "手改稿", "手改", record_id=manual["id"], previous_text="第一稿", at=AT),
        ])
        self.assertEqual(self.history.mark_state(self.member), "manual")
        self.assertFalse(self.history.path.exists())

    def test_b2_two_edits_keep_source_and_both_versions(self):
        self.history.attach(self.editor)
        with self.editor.writing(by="manual", device="tablet"):
            self.editor.replace_text("m", "平板稿")
        with self.editor.writing(tool="试写工具"):
            self.editor.replace_text("m", "工具稿")
        self.assertEqual([(v.number, v.text, v.previous_text, v.writer) for v in self.entries()], [
            (0, ORIGINAL, None, "原字幕"),
            (1, "平板稿", ORIGINAL, "手改（平板）"),
            (2, "工具稿", "平板稿", "工具：试写工具"),
        ])

    def test_b4_undo_multiple_lines_and_reload_document_and_history(self):
        self.add_member("m2", "另一句")
        self.history.attach(self.editor)
        self.apply(("m", "改一"), ("m2", "改二"))
        self.editor.history.undo()
        entries = {}
        for mid, before, after in (("m", ORIGINAL, "改一"), ("m2", "另一句", "改二")):
            member = self.doc.members[mid]
            entries[mid] = self.history.version_list(member, self.doc, self.sources)
            self.assertEqual([(v.number, v.text, v.writer, v.undone) for v in entries[mid]], [
                (0, ORIGINAL if mid == "m" else None, "原字幕", False),
                (1, after, "Claude", True),
                (2, before, "撤销", False),
            ])
            self.assertEqual(current_text(member), before)
            self.assertIsNone(self.history.state(member))
        self.history.flush()
        path = self.folder / "document.json"
        save_document(self.doc, path)
        doc = load_document(path)
        reopened = TextHistory(self.folder, "E1")
        reopened.load(doc)
        for mid, expected in entries.items():
            member = doc.members[mid]
            self.assertEqual(reopened.version_list(member, doc, self.sources), expected)
            self.assertEqual(reopened.mark_state(member), "before_history")
        self.editor.history.redo()
        self.assertEqual([(v.text, v.writer, v.undone) for v in self.entries()], [
            (ORIGINAL, "原字幕", False), ("改一", "Claude", False),
            (ORIGINAL, "撤销", False), ("改一", "重做", False),
        ])
        self.assertEqual(self.history.mark_state(self.member), "tool")

    def test_undo_to_unstamped_baseline_ignores_later_undone_write_with_same_text(self):
        self.editor.replace_text("m", "旧稿")
        self.history.attach(self.editor)
        self.editor.replace_text("m", "工具稿")
        with self.editor.writing(by="manual"):
            self.editor.replace_text("m", "旧稿")
        self.editor.history.undo()
        self.editor.history.undo()
        self.history.flush()
        self.history.load(self.doc)
        self.assertEqual(current_text(self.member), "旧稿")
        self.assertIsNone(self.history.state(self.member))
        self.assertEqual(self.history.mark_state(self.member), "before_history")
        self.assertEqual([(v.writer, v.undone) for v in self.entries()], [
            ("原字幕", False), ("工具：未声明", True), ("手改", True), ("撤销", False), ("撤销", False),
        ])

    def test_b6_ack_pending_tool_version_and_later_manual_edit(self):
        self.history.attach(self.editor)
        with self.editor.writing(by="manual"):
            self.editor.replace_text("m", "手改稿")
        self.apply(("m", "工具稿"))
        manual, _, tool = self.history.pending
        self.assertEqual(self.history.mark_state(self.member), "manual_overwritten")
        self.assertEqual(self.history.overwritten_record(self.member), {"tool": tool, "manual": manual})
        self.editor.history.undo()
        self.assertEqual(self.history.mark_state(self.member), "manual")
        self.editor.history.redo()
        self.assertEqual(self.history.mark_state(self.member), "manual_overwritten")

        before = document_to_json(self.doc)
        self.history.ack("m", tool["id"])
        saved = self.history.path.read_bytes()
        persisted = list(map(json.loads, saved.splitlines()))
        self.assertEqual([record.get("type") for record in persisted], [None, "baseline", "ack"])
        self.assertEqual(persisted[-1]["of"], tool["id"])
        self.assertEqual(document_to_json(self.doc), before)
        self.assertEqual(self.history.mark_state(self.member), "tool")
        self.assertIsNone(self.history.overwritten_record(self.member))

        self.history.flush()
        reopened = TextHistory(self.folder, "E1")
        reopened.load(self.doc)
        self.assertEqual(reopened.mark_state(self.member), "tool")
        self.assertIsNone(reopened.overwritten_record(self.member))
        with self.editor.writing(by="manual"):
            self.editor.replace_text("m", "再手改")
        self.assertEqual(self.history.mark_state(self.member), "manual")

    def test_later_manual_edit_resolves_overwrite_even_when_tool_stamp_returns(self):
        self.history.attach(self.editor)
        with self.editor.writing(by="manual"):
            self.editor.replace_text("m", "手改稿")
        self.apply(("m", "工具稿"))
        with self.editor.writing(by="manual"):
            self.editor.replace_text("m", "复校")
        self.editor.history.undo()
        self.assertEqual(current_text(self.member), "工具稿")
        self.assertEqual(self.history.mark_state(self.member), "tool")
        self.assertIsNone(self.history.overwritten_record(self.member))

    def test_baseline_same_changed_and_new_across_two_batches(self):
        same = self.add_member("same", "全角！")
        quiet = self.add_member("quiet", "旁白")
        self.history.attach(self.editor)
        with self.editor.writing(batch="第一批", author="甲"):
            self.editor.replace_text("m", "一校")
            self.editor.replace_text("same", "全角!")
        first = self.history.batches()[0]
        new_member = Member("new", "g", "ja", "original", "dialogue", 100, 1000,
                            runs=[Run("new", ins="i-new", b=3)])

        def add_line(tx):
            tx.add_member(new_member)
            tx.group("g").members.append(new_member.id)

        self.editor.history.run("添加一行", add_line)
        with self.editor.writing(batch="第二批", author="乙"):
            self.editor.replace_text("m", "二校")
        second, previous = self.history.batches()
        self.assertEqual(previous, first)
        self.assertEqual([(b["label"], b["by"], b["author"], b["at"]) for b in (second, first)], [
            ("第二批", "tool", "乙", AT), ("第一批", "tool", "甲", AT),
        ])
        self.assertEqual(
            [(self.history.text_before_batch(member, first["id"]), self.history.changed_since(member, first["id"]),
              self.history.text_before_batch(member, second["id"]), self.history.changed_since(member, second["id"]))
             for member in (self.member, same, new_member, quiet)],
            [(ORIGINAL, "changed", "一校", "changed"),
             ("全角！", "same", "全角!", "same"),
             (NEW, "new", "new", "same"),
             ("旁白", "same", "旁白", "same")],
        )
        self.assertIsNone(self.history.text_before_batch(self.member, "missing"))
        self.assertEqual(self.history.changed_since(self.member, "missing"), "same")

    def test_backfill_batches_sort_by_time_and_supply_historical_text(self):
        self.history.attach(self.editor)
        self.apply(("m", "实写"))
        live = self.history.batches()[0]
        # The shape history_backfill writes: a block record, then a backfilled batch and its text records.
        block = dict(type="backfill", id="block", label="回填", at="2026-12-10T00:00:00+11:00")
        earlier = dict(type="batch", id="backfill", label="回填批次", by="tool", author="甲",
                       at="2026-12-09T00:00:00+11:00", backfilled=True)
        text = dict(type="text", id="old", at=earlier["at"], member="m", by="tool", author="甲",
                    batch=earlier["id"], before="旧稿", after=ORIGINAL, backfilled=True)
        self.history.add_pending([block, earlier, text])
        self.assertEqual(self.history.batches(), [live, earlier])      # the block is not a batch to choose
        self.assertEqual(self.history.text_before_batch(self.member, earlier["id"]), "旧稿")
        self.assertEqual(self.history.text_before_batch(self.member, live["id"]), ORIGINAL)
        backfilled = next(v for v in self.entries() if v.record_id == "old")
        self.assertEqual((backfilled.backfilled, backfilled.writer, backfilled.batch_label), (True, "甲", "回填批次"))

    def test_before_history_restore_and_unknown(self):
        self.editor.replace_text("m", "旧手改")
        snapshot = document_to_json(self.doc)
        self.history.attach(self.editor)
        self.assertIsNone(self.history.mark_state(self.member))
        self.assertEqual(self.entries(), [VersionEntry(0, ORIGINAL, "原字幕")])
        other = self.add_member("m2", "其他行")
        self.editor.replace_text(other.id, "工具新稿")
        self.history.flush()
        self.assertEqual(self.history.mark_state(self.member), "before_history")
        self.assertEqual(document_to_json(self.doc)["members"]["m"], snapshot["members"]["m"])
        backup, _ = single(ORIGINAL)
        self.editor.restore_document(backup)
        self.assertEqual(self.history.mark_state(self.member), "restore")
        self.assertEqual((self.entries()[-1].writer, self.entries()[-1].text), ("还原", ORIGINAL))
        self.history.flush()
        self.member.runs = [Run("外部修改", ins="external", b=4)]
        self.history.load(self.doc)
        self.assertEqual(self.history.mark_state(self.member), "unknown")
        self.history.flush()
        self.assertEqual(self.history.mark_state(self.member), "unknown")
        self.assertEqual((self.entries()[-1].writer, self.entries()[-1].text), ("来源不详", "外部修改"))

    def test_remerge_reattaches_source_events_to_a_new_member_id(self):
        self.history.attach(self.editor)
        self.apply(("m", "旧稿"))
        batch, old = self.history.pending
        remerged, _ = single(ORIGINAL)
        remerged.members["new"] = replace(remerged.members.pop("m"), id="new")
        remerged.groups[0].members = ["new"]
        self.history.note_remerge(remerged)
        self.history.flush()
        self.history.load(remerged)
        fresh = remerged.members["new"]
        self.assertEqual(self.history.version_list(fresh, remerged, self.sources), [
            VersionEntry(0, ORIGINAL, "原字幕"),
            VersionEntry(1, "旧稿", "Claude", record_id=old["id"], previous_text=ORIGINAL, batch_label="初修",
                         reason="统一称呼", at=AT, separator="整集重新合并之前"),
        ])
        self.assertEqual(self.history.mark_state(fresh), "before_history")
        self.assertEqual(self.history.changed_since(fresh, batch["id"]), "new")


    def revert(self, record_id=None):
        return self.editor.revert_text("m", record_id, history=self.history)

    def assert_source_restored(self, original_runs):
        self.assertEqual(self.revert(), RevertResult(True, None))
        self.assertEqual(self.member.runs, original_runs)
        self.assertEqual(self.doc.tombstones, [])
        self.assertEqual(hidden_pieces(self.doc, self.member), [])
        self.assertEqual(judge(self.member, self.sources).status, SAME)
        report = validate(self.doc, self.sources)
        self.assertTrue(report.ok, report.issues)

    def test_b8_source_after_typed_edit_and_automatic_origin_refresh(self):
        original_runs = self.member.runs
        self.history.attach(self.editor)
        origins = TextOrigins(self.doc, self.sources)
        self.editor.history.listeners.append(lambda tx, how: origins.apply_step(tx))
        self.editor.replace_text("m", "改稿")
        self.assertEqual(origins.status("m"), "changed")
        self.assert_source_restored(original_runs)
        self.assertIsNone(origins.status("m"))
        record = self.history.pending[-1]
        self.assertEqual((record["by"], record["tool"], record["op"], record["after"]),
                         ("manual", "DuoSub", "退回到第 0 版", ORIGINAL))

    def test_b8_source_after_delete_clears_tombstone(self):
        original_runs = self.member.runs
        self.history.attach(self.editor)
        self.editor.delete_range("m", 0, 1)
        self.assertEqual([(s.src, s.e, s.a, s.b, s.text, s.member) for s in self.doc.tombstones],
                         [("t", 0, 0, 1, "原", "m")])
        self.assert_source_restored(original_runs)

    def test_b8_source_after_hide_keeps_identity_anchored_annotation_and_undo(self):
        original_runs = self.member.runs
        self.doc.annotations["a"] = Annotation("a", "pinyin", "m", [{"src": "t", "e": 0, "a": 0, "b": 1}],
                                               "原", "yuán", status="confirmed", origin="manual")
        self.history.attach(self.editor)
        cid = self.editor.hide_range("m", 0, 1)
        hidden = self.doc.comments[cid]
        snapshot = deepcopy(document_to_json(self.doc))
        self.assert_source_restored(original_runs)
        self.assertEqual(self.doc.annotations["a"].text, "yuán")
        self.assertEqual(self.doc.group("g").comments, [])
        self.editor.history.undo()
        self.assertEqual(self.doc.comments[cid], hidden)
        restored = document_to_json(self.doc)
        self.assertEqual({k: v for k, v in restored.items() if k != "revision"},
                         {k: v for k, v in snapshot.items() if k != "revision"})

    def test_b8_source_after_hiding_a_piece_with_a_source_space(self):
        self.doc, self.sources = single("原 句")
        self.editor = Editor(self.doc, self.sources)
        original_runs = self.member.runs
        self.history.attach(self.editor)
        self.editor.hide_range("m", 0, 2)
        self.assertEqual(current_text(self.member), "句")
        self.assert_source_restored(original_runs)

    def test_exact_tool_revert_restores_stored_text_runs(self):
        self.history.attach(self.editor)
        self.apply(("m", "工具句"))
        record = self.history.pending[-1]
        self.editor.replace_text("m", "又一稿")
        self.history.flush()
        self.history.load(self.doc)
        self.assertEqual(self.revert(record["id"]), RevertResult(True, None))
        self.assertEqual(self.member.runs, [run_from_json(data) for data in record["runs"]])
        self.assertEqual(self.history.pending[-1]["op"], "退回到第 1 版")

    def test_b6_manual_revert_resolves_overwrite_and_undo_restores_runs_and_stamp(self):
        self.history.attach(self.editor)
        with self.editor.writing(by="manual"):
            self.editor.replace_text("m", "手改句")
        manual = self.history.pending[-1]
        self.apply(("m", "工具稿"))
        previous_runs, previous_stamp = self.member.runs, self.member.extra["text_src"]
        self.assertEqual(self.history.mark_state(self.member), "manual_overwritten")
        previous_steps = len(self.editor.history.done)
        with self.editor.writing(tool="外层工具"):
            self.assertEqual(self.revert(manual["id"]), RevertResult(True, None))
        self.assertEqual(self.history.mark_state(self.member), "manual")
        self.assertIsNone(self.history.overwritten_record(self.member))
        self.assertEqual(self.editor.manual_overwrites, [])
        self.assertEqual(len(self.editor.history.done), previous_steps + 1)
        record = self.history.pending[-1]
        self.assertEqual((record["by"], record["tool"], record["op"], record["overwrote_manual"]),
                         ("manual", "DuoSub", "退回到第 1 版", None))
        self.assertEqual(self.member.runs, [run_from_json(data) for data in manual["runs"]])
        self.editor.history.undo()
        self.assertEqual(self.member.runs, previous_runs)
        self.assertEqual(self.member.extra["text_src"], previous_stamp)

    def test_revert_same_text_is_noop_even_with_different_identities(self):
        self.history.attach(self.editor)
        self.editor.replace_text("m", "改稿")
        self.editor.replace_text("m", ORIGINAL)
        snapshot = document_to_json(self.doc)
        done, records = tuple(self.editor.history.done), self.history.records
        self.assertEqual(self.revert(), RevertResult(True, None))
        self.assertEqual(document_to_json(self.doc), snapshot)
        self.assertEqual(tuple(self.editor.history.done), done)
        self.assertEqual(self.history.records, records)

    def test_reject_unknown_record_and_other_lineage(self):
        self.add_member("other", "别行")
        self.history.attach(self.editor)
        self.editor.replace_text("other", "改过的别行")
        foreign = self.history.pending[-1]["id"]
        for record_id in ("missing", foreign):
            with self.subTest(record_id=record_id), self.assertRaisesRegex(ValueError, "这一行没有这个文字版本"):
                self.revert(record_id)
        self.assertEqual(current_text(self.member), ORIGINAL)
        self.assertEqual(len(self.editor.history.done), 1)

    def test_keeps_current_ass_controls_and_retains_only_unrestored_tombstone_ranges(self):
        doc, sources = single(r"甲乙丙{\i1}丁")
        self.doc, self.sources = doc, sources
        self.member.runs = [Run("甲乙丙", src="t", e=0, b=3),
                            Run(r"{\i1}", "tag", src="t", e=0, a=3, b=8),
                            Run("丁", src="t", e=0, a=8, b=9)]
        self.editor = Editor(doc, sources)
        self.history.attach(self.editor)
        self.editor.delete_range("m", 1, 2)
        record = self.history.pending[-1]
        self.editor.history.undo()
        self.editor.replace_text("m", "另")
        self.assertEqual([(s.a, s.b) for s in doc.tombstones], [(0, 3), (8, 9)])
        # A present-day formatting edit is kept while the historical text returns.
        control = Run(r"{\b1}", "tag", ins="format", b=5)
        self.member.runs.append(control)
        self.assertEqual(self.revert(record["id"]), RevertResult(True, None))
        self.assertEqual(self.member.runs, [*(run_from_json(r) for r in record["runs"]), control])
        self.assertEqual([(s.a, s.b, s.text) for s in doc.tombstones], [(1, 2, "乙")])
        report = validate(doc, sources)
        self.assertTrue(report.ok, report.issues)

    def test_kept_tag_does_not_split_a_restored_ass_line_break(self):
        self.member.runs = [Run("原", src="t", e=0, b=1), Run(r"\N", "sep"),
                            Run("句", src="t", e=0, a=1, b=2)]
        self.history.attach(self.editor)
        self.editor.insert_text("m", 4, "末")
        record = self.history.pending[-1]
        self.editor.replace_text("m", "改稿")
        control = Run(r"{\b1}", "tag", ins="format", b=5)
        prefix, typed = self.member.runs
        self.member.runs = [prefix, typed.slice(0, 1), control, typed.slice(1, 2)]
        self.assertEqual(self.revert(record["id"]), RevertResult(True, None))
        restored = [run_from_json(r) for r in record["runs"]]
        restored.insert(1, control)
        self.assertEqual(self.member.runs, restored)
        report = validate(self.doc, self.sources)
        self.assertTrue(report.ok, report.issues)

    def test_partial_hidden_comment_splits_around_returning_text(self):
        self.doc, self.sources = single("甲乙丙")
        self.editor = Editor(self.doc, self.sources)
        self.history.attach(self.editor)
        self.editor.replace_text("m", "乙")
        record = self.history.pending[-1]
        self.editor.history.undo()
        original_runs = self.member.runs
        self.editor.hide_range("m", 0, 3)
        self.assertEqual(self.revert(record["id"]), RevertResult(True, None))
        self.assertEqual(self.member.runs, [Run("乙", src="t", e=0, a=1, b=2)])
        self.assertEqual([c.content for c in hidden_pieces(self.doc, self.member)], ["甲", "丙"])
        report = validate(self.doc, self.sources)
        self.assertTrue(report.ok, report.issues)
        self.assert_source_restored(original_runs)
        self.assertEqual(self.revert(record["id"]), RevertResult(True, None))
        self.assertEqual([(s.a, s.b, s.text, s.member) for s in self.doc.tombstones],
                         [(0, 1, "甲", "m"), (2, 3, "丙", "m")])
        report = validate(self.doc, self.sources)
        self.assertTrue(report.ok, report.issues)

    def test_text_only_record_without_a_run_snapshot(self):
        self.history.attach(self.editor)
        self.history.add_pending([dict(type="text", id="backfilled", member="m", by="unknown", after="旧稿")])
        self.assertEqual(self.revert("backfilled"), RevertResult(False, None))
        self.assertEqual(current_text(self.member), "旧稿")
        self.assertEqual(self.history.pending[-1]["op"], "退回到第 1 版")


class LineageTests(unittest.TestCase):
    setUp = stage0.Stage0.setUp
    tearDown = stage0.Stage0.tearDown
    merged = stage0.Stage0.merged

    def make_history(self):
        doc = self.merged()
        editor = Editor(doc, self.sources)
        history = TextHistory(self.ep_dir, "E1")
        history.attach(editor)
        self.addCleanup(history.detach)
        return doc, editor, history

    def test_b7_split_both_halves_and_merge_both_histories(self):
        doc, editor, history = self.make_history()
        head = next(m for m in doc.members.values() if current_text(m) == "あっ 今日は いい天気だね")
        editor.insert_text(head.id, 3, "追加 ")
        gid = editor.split(head.group, jp_at=editor.visible_text(head.id).index("今日"))
        tail = editor.lane_member(doc.group(gid), "original")
        for member, text in ((head, "あっ 追加"), (tail, "今日は いい天気だね")):
            entries = history.version_list(member, doc, self.sources)
            self.assertEqual([(v.text, v.separator) for v in entries[1:]], [
                ("あっ 追加 今日は いい天気だね", None), (text, "在这里拆成两行"),
            ])
        editor.insert_text(tail.id, len(editor.visible_text(tail.id)), "！")
        editor.merge_with_next(head.group)
        entries = history.version_list(head, doc, self.sources)
        self.assertEqual([(v.text, v.separator) for v in entries[1:]], [
            ("あっ 追加 今日は いい天気だね", None),
            ("あっ 追加", "在这里拆成两行"),
            ("今日は いい天気だね", "在这里拆成两行"),
            ("今日は いい天気だね！", None),
            ("あっ 追加  今日は いい天気だね！", "和下一行合并"),
        ])

    def test_b7_move_uses_current_source_row_or_falls_back_when_gone(self):
        doc, editor, history = self.make_history()
        first = next(m for m in doc.members.values() if current_text(m) == "こんにちは")
        second = next(m for m in doc.members.values() if current_text(m) == "あっ 今日は いい天気だね")
        editor.insert_text(first.id, 5, "追加")
        self.assertTrue(editor.move_phrase(first.group, "original", "tail_to_next", at=0))
        self.assertNotIn(first.id, doc.members)
        self.assertEqual(doc.group_index(first.group) + 1, 2)
        entries = history.version_list(second, doc, self.sources)
        self.assertEqual([(v.text, v.separator) for v in entries[1:]], [
            ("こんにちは追加", None), ("こんにちは追加  あっ 今日は いい天気だね", "从第 2 行移入"),
        ])
        editor.delete_group(first.group)
        self.assertEqual(history.version_list(second, doc, self.sources)[-1].separator, "从别的行移入")


    def test_b8_moved_source_reverts_by_text_without_duplicating_identities(self):
        doc, editor, history = self.make_history()
        first = next(m for m in doc.members.values() if current_text(m) == "こんにちは")
        neighbour = next(m for m in doc.members.values() if current_text(m) == "あっ 今日は いい天気だね")
        editor.insert_text(first.id, 5, "！")
        record = history.pending[-1]
        self.assertTrue(editor.move_phrase(first.group, "original", "tail_to_next", at=3))
        self.assertEqual(doc.group_index(neighbour.group) + 1, 3)
        moved_runs = list(neighbour.runs)
        before = len(editor.history.done)
        self.assertEqual(editor.revert_text(first.id, record["id"], history=history),
                         RevertResult(False, "原字已在第 3 行，按文字退回"))
        self.assertEqual(len(editor.history.done), before + 1)
        self.assertEqual(current_text(first), "こんにちは！")
        self.assertEqual(first.runs[1].text, "ちは！")
        self.assertIsNone(first.runs[1].src)
        self.assertIsNotNone(first.runs[1].ins)
        self.assertEqual(neighbour.runs, moved_runs)
        result = validate(doc, self.sources)
        self.assertTrue(result.ok, result.issues)
        self.assertTrue(all(counts["duplicate"] == counts["missing"] == 0 for counts in result.ledger.values()))
        self.assertEqual((history.pending[-1]["op"], history.pending[-1]["by"]),
                         ("退回到第 1 版", "manual"))


class MarkPerformanceTests(unittest.TestCase):
    def test_mark_state_on_4000_members_takes_under_20_ms(self):
        doc = Document("E1")
        history = TextHistory(Path(self.enterContext(TemporaryDirectory())), "E1")
        for i in range(4000):
            mid = f"m{i}"
            text = "这是用于测量的字幕文本"
            member = Member(mid, "g", "zh-Hant", "translation", "dialogue", i, i + 100,
                            runs=[Run(text, ins=mid, b=len(text))])
            doc.members[mid] = member
        history.load(doc)
        writes, expected = [], []
        for i, member in enumerate(doc.members.values()):
            by = ("manual", "tool", "restore", "unknown", "tool", "before_history")[i % 6]
            if by != "before_history":
                record = dict(type="text", id=f"h{i}", member=member.id, by=by, after=current_text(member))
                # Exercise both the stamp lookup and the unstamped lookup, plus the overwrite path.
                if i % 6 != 1:
                    member.extra["text_src"] = {"by": by, "v": record["id"]}
                if i % 6 == 4:
                    record["overwrote_manual"] = f"old{i}"
                    by = "manual_overwritten"
                writes.append(record)
            expected.append(by)
        history.add_pending(writes)
        history.flush()
        start = perf_counter()
        states = [history.mark_state(member) for member in doc.members.values()]
        elapsed = (perf_counter() - start) * 1000
        print(f"S5 A1 mark_state: 4000 members in {elapsed:.3f} ms", flush=True)
        self.assertEqual(states, expected)
        self.assertLess(elapsed, 20.0)
