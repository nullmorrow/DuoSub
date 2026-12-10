"""Text history is an audit of transactions, independent of the undo stack and of Qt."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from statistics import median
from time import perf_counter
from unittest.mock import patch

from tests import test_stage0 as stage0
from tests.test_text_origin import single
from subkit.core.ops import Editor
from subkit.core.text_history import TextHistory, text_hash
from subkit.core.text_origin import current_text
from subkit.model.document import Document, Group, Member, Run
from subkit.model.serialize import document_to_json, run_to_json


ORIGINAL = "不行 萬萬不可"


class TextHistoryTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.directory = Path(directory)
        self.doc, self.sources = single(ORIGINAL)
        self.editor = Editor(self.doc, self.sources)
        self.history = TextHistory(self.directory, "E1")
        self.history.load(self.doc)
        self.history.attach(self.editor)
        self.addCleanup(self.history.detach)

    def test_no_recorder_preserves_document_json(self):
        self.history.detach()
        plain = Editor(copy.deepcopy(self.doc), self.sources)

        def edits(editor):
            with patch("subkit.core.ops.new_id", side_effect=lambda prefix: prefix + str(next(ids))):
                with patch("subkit.core.ops.time.strftime", return_value="2026-12-10T16:00:00+1100"):
                    editor.replace_editor_text("m", "另寫")
                    editor.insert_text("m", 2, "吧")
                    editor.set_format("m", {"bold": True})
                    editor.history.undo()
                    editor.history.redo()
            return document_to_json(editor.doc)

        ids = iter(range(20))
        expected = edits(plain)
        ids = iter(range(20))
        with self.editor.writing(by="manual"):
            self.assertEqual(edits(self.editor), expected)
        self.assertNotIn("text_src", self.doc.members["m"].extra)
        self.assertEqual(self.history.pending, [])
        self.assertFalse(self.history.path.exists())

    def test_replace_records_exact_fields_and_stamp(self):
        with self.editor.writing(by="manual", tool="DuoSub", author="甲", device="tablet", approved_by="manual",
                                 reasons={"m": "精简"}, confidences={"m": "high"}, changes={"m": "12"}):
            self.editor.replace_text("m", "另寫")
        [record] = self.history.pending
        member = self.doc.members["m"]
        tx = self.editor.history.done[-1]
        self.assertRegex(record["id"], r"^h_[0-9a-f]{20}$")
        self.assertRegex(record["at"], r"T\d\d:\d\d:\d\d[+-]\d\d:\d\d$")
        self.assertIsNotNone(datetime.fromisoformat(record["at"]).utcoffset())
        self.assertEqual(record, {
            "type": "text", "id": record["id"], "at": record["at"], "tx": tx.op,
            "episode": "E1", "group": "g", "member": "m", "lane": "translation",
            "by": "manual", "tool": "DuoSub", "author": "甲", "batch": None, "reason": "精简",
            "confidence": "high", "change": "12", "device": "tablet", "approved_by": "manual",
            "op": "编辑文字", "before": ORIGINAL, "after": "另寫", "runs": [
                {"kind": "tag", "ins": member.runs[0].ins, "a": 0, "b": 0,
                 "render_src": "t", "render_e": 0, "text": ""},
                {"ins": member.runs[1].ins, "a": 0, "b": 2, "text": "另寫"},
            ], "src_events": [["t", 0]], "from": [], "overwrote_manual": None,
        })
        self.assertEqual(member.extra["text_src"], {"by": "manual", "v": record["id"]})
        self.assertEqual(tx.text_records, [record])
        self.assertEqual(self.history.versions("m"), [record])
        self.assertEqual(self.history.state(member), "manual")

    def test_nested_declarations_and_undeclared_manual_parameter(self):
        with self.editor.writing(by="manual", tool="外层", reasons={"m": "外层说明"}):
            with self.editor.writing(tool="内层"):
                self.editor.replace_text("m", "第一句")
            self.editor.replace_text("m", "第二句")
        self.editor.replace_text("m", "第三句", manual=True)
        self.assertEqual([(r["after"], r["by"], r["tool"], r["reason"]) for r in self.history.pending], [
            ("第一句", "tool", "内层", None), ("第二句", "manual", "外层", "外层说明"),
            ("第三句", "tool", "未声明", None),
        ])

    def test_composite_step_uses_scoped_writer_and_rolls_back(self):
        def composite(tx):
            with self.editor.writing(tool="第一层"):
                with self.editor.writing(tool="第二层"):
                    self.editor.replace_text("m", "写好了")
        with self.editor.writing(by="manual"):
            self.editor.history.run("合成步骤", composite)
        [record] = self.history.pending
        self.assertEqual((record["op"], record["by"], record["tool"], record["before"], record["after"]),
                         ("合成步骤", "tool", "第二层", ORIGINAL, "写好了"))
        stamp = self.doc.members["m"].extra["text_src"].copy()

        def fail(tx):
            self.editor.replace_text("m", "失败的写入")
            raise ValueError("失败")
        with self.assertRaisesRegex(ValueError, "失败"):
            self.editor.history.run("失败步骤", fail)
        self.assertEqual(current_text(self.doc.members["m"]), "写好了")
        self.assertEqual(self.doc.members["m"].extra["text_src"], stamp)
        self.assertEqual(self.history.pending, [record])

    def test_tag_only_format_and_undo_do_not_add_history(self):
        self.editor.replace_editor_text("m", ORIGINAL + "{@注:测试}")
        self.assertEqual(self.doc.members["m"].runs[-1].kind, "tag")
        self.editor.set_format("m", {"bold": True})
        self.editor.history.undo()
        self.editor.history.undo()
        self.editor.history.redo()
        self.assertEqual(self.history.pending, [])
        self.assertNotIn("text_src", self.doc.members["m"].extra)

    def test_undo_redo_restore_the_stamps_and_record_their_own_versions(self):
        with self.editor.writing(by="manual", tool="DuoSub"):
            self.editor.replace_text("m", "第一版")
        self.editor.replace_text("m", "工具版")
        first, second = self.history.pending
        self.editor.history.undo()
        undo = self.history.pending[-1]
        self.assertEqual(self.doc.members["m"].extra["text_src"], {"by": "manual", "v": first["id"]})
        self.assertEqual((undo["by"], undo["tool"], undo["op"], undo["undo_of"], undo["before"], undo["after"]),
                         ("manual", "DuoSub", "撤销：编辑文字", [second["id"]], "工具版", "第一版"))
        self.assertEqual(undo["runs"], first["runs"])
        self.editor.history.redo()
        redo = self.history.pending[-1]
        self.assertEqual(self.doc.members["m"].extra["text_src"], {"by": "tool", "v": second["id"]})
        self.assertEqual((redo["by"], redo["op"], redo["redo_of"], redo["before"], redo["after"]),
                         ("manual", "重做：编辑文字", [second["id"]], "第一版", "工具版"))
        self.assertEqual(self.history.state(self.doc.members["m"]), "tool")
        self.assertEqual(self.history.versions("m"), [first, second, undo, redo])

    def test_undo_brings_back_the_earlier_writer_not_manual(self):
        members = self.doc.members  # undo and redo put snapshot objects back into the document
        self.editor.replace_text("m", "工具版")
        self.editor.history.undo()
        self.assertNotIn("text_src", members["m"].extra)
        self.assertIsNone(self.history.state(members["m"]))

        self.history.flush()
        members["m"].runs = [Run("外部改字", ins="external", b=4)]
        self.history.reconcile(self.doc)
        self.history.flush()
        self.editor.replace_text("m", "再改")
        self.editor.history.undo()
        self.assertEqual(self.history.pending[-1]["by"], "manual")
        self.assertEqual(self.history.state(members["m"]), "unknown")
        self.editor.history.redo()
        self.assertEqual(self.history.state(members["m"]), "tool")

    def test_delete_and_undo_handle_an_absent_member(self):
        self.editor.delete_member("m")
        [delete] = self.history.pending
        self.assertEqual((delete["op"], delete["before"], delete["after"], delete["runs"], delete["src_events"]),
                         ("删除这一行", ORIGINAL, "", None, [["t", 0]]))
        self.editor.history.undo()
        self.assertNotIn("text_src", self.doc.members["m"].extra)
        self.assertEqual((self.history.pending[-1]["before"], self.history.pending[-1]["after"]), (None, ORIGINAL))
        self.editor.history.redo()
        self.assertNotIn("m", self.doc.members)
        self.assertEqual((self.history.pending[-1]["before"], self.history.pending[-1]["after"]), (ORIGINAL, ""))

    def test_flush_load_and_batch_order(self):
        self.history.flush()
        self.assertFalse(self.history.path.exists())
        self.assertEqual(text_hash("abc"), "ba7816bf8f01cfea")
        with self.editor.writing(tool="应用", author="甲", batch="入口值", batch_label="两次修订", changeset_sha="sha"):
            self.editor.replace_text("m", "一次")
            self.history.flush()
            self.editor.replace_text("m", "二次")
        self.history.flush()
        raw = self.history.path.read_bytes()
        self.assertNotIn(b"\r", raw)
        self.assertTrue(raw.endswith(b"\n"))
        self.assertIn("两次修订".encode("utf-8"), raw)
        header, baseline, batch, first, second = map(json.loads, raw.splitlines())
        self.assertEqual(header, {"format": "duosub-history", "format_version": 1, "episode": "E1"})
        self.assertEqual((baseline["type"], baseline["members"]), ("baseline", {"m": text_hash(ORIGINAL)}))
        self.assertRegex(batch["id"], r"^b_[0-9a-f]{20}$")
        self.assertEqual(batch, {"type": "batch", "id": batch["id"], "at": batch["at"], "by": "tool",
                                 "label": "两次修订", "author": "甲", "tool": "应用", "changeset_sha": "sha"})
        self.assertEqual([first["batch"], second["batch"]], [batch["id"]] * 2)
        self.assertEqual(self.history.pending, [])
        reopened = TextHistory(self.directory, "E1")
        reopened.load(self.doc)
        self.assertEqual(reopened.versions("m"), [first, second])
        self.assertEqual(reopened.state(self.doc.members["m"]), "tool")
        self.assertEqual(reopened.reconcile(self.doc), {})

    def test_separate_scopes_of_one_batch_share_one_record(self):
        # Approving a changeset entry by entry declares the same batch once per entry.
        for text in ("一次", "二次"):
            with self.editor.writing(tool="改动集", author="甲", batch="初修", changeset_sha="sha"):
                self.editor.replace_text("m", text)
        with self.editor.writing(tool="改动集", author="甲", batch="初修", changeset_sha="other"):
            self.editor.replace_text("m", "三次")
        batches = [r for r in self.history.pending if r["type"] == "batch"]
        texts = [r for r in self.history.pending if r["type"] == "text"]
        self.assertEqual(len(batches), 2)
        self.assertEqual([r["batch"] for r in texts], [batches[0]["id"], batches[0]["id"], batches[1]["id"]])
        self.history.flush()
        reopened = TextHistory(self.directory, "E1")
        reopened.load(self.doc)
        reopened.attach(self.editor)
        self.addCleanup(reopened.detach)
        with self.editor.writing(tool="改动集", author="甲", batch="初修", changeset_sha="sha"):
            self.editor.replace_text("m", "四次")
        self.assertEqual([r["type"] for r in reopened.pending], ["text"])
        self.assertEqual(reopened.pending[0]["batch"], batches[0]["id"])
        self.assertEqual([b["id"] for b in reopened.batches()], [batches[1]["id"], batches[0]["id"]])

    def test_truncated_tail_recovers_and_unknown_record_type_is_preserved(self):
        self.editor.replace_text("m", "已保存")
        self.history.flush()
        future = {"type": "future", "id": "unrecognized", "member": "m", "after": "ignored"}
        intact = self.history.path.read_bytes() + json.dumps(future).encode("utf-8") + b"\n"
        self.history.path.write_bytes(intact + b'{"type":"text","after":"\xe4')
        reopened = TextHistory(self.directory, "E1")
        with self.assertWarnsRegex(RuntimeWarning, "第 5 行不完整"):
            reopened.load(self.doc)
        self.assertEqual(reopened.records[-1], future)
        self.assertEqual([r["after"] for r in reopened.versions("m")], ["已保存"])
        reopened.attach(self.editor)
        self.addCleanup(reopened.detach)
        self.editor.replace_text("m", "新记录")
        reopened.flush()
        self.assertTrue(reopened.path.read_bytes().startswith(intact))
        reopened.load(self.doc)
        self.assertEqual([r["after"] for r in reopened.versions("m")], ["已保存", "新记录"])

    def test_valid_final_record_without_lf_stays_intact(self):
        self.editor.replace_text("m", "已保存")
        self.history.flush()
        intact = self.history.path.read_bytes()
        self.history.path.write_bytes(intact[:-1])
        self.history.load(self.doc)
        self.editor.replace_text("m", "继续写")
        self.history.flush()
        self.assertTrue(self.history.path.read_bytes().startswith(intact))
        self.history.load(self.doc)
        self.assertEqual([r["after"] for r in self.history.versions("m")], ["已保存", "继续写"])

    def test_failed_fsync_keeps_pending_for_a_single_retry(self):
        self.editor.replace_text("m", "试写")
        [record] = self.history.pending
        with patch("subkit.core.text_history.os.fsync", side_effect=OSError("磁盘错误")):
            with self.assertRaisesRegex(OSError, "磁盘错误"):
                self.history.flush()
        self.assertEqual(self.history.pending, [record])
        self.assertEqual(self.history.path.read_bytes(), b"")
        self.history.flush()
        self.history.load(self.doc)
        self.assertEqual(self.history.versions("m"), [record])

    def test_reconcile_external_change_without_editing_the_stamp(self):
        self.assertEqual(self.history.reconcile(self.doc), {})
        self.editor.replace_text("m", "中间版")
        self.history.flush()
        member = self.doc.members["m"]
        stamp = member.extra["text_src"].copy()
        member.runs = [Run("外部改字", ins="external", b=4)]
        self.assertEqual(self.history.reconcile(self.doc), {"m": "来源不详"})
        self.assertEqual(self.history.state(member), "unknown")
        self.assertEqual(self.history.pending, [])
        self.history.flush()
        record = self.history.versions("m")[-1]
        self.assertEqual((record["type"], record["by"], record["tool"], record["op"], record["before"], record["after"]),
                         ("text", "unknown", None, "来源不详", None, "外部改字"))
        self.assertEqual(member.extra["text_src"], stamp)
        self.history.load(self.doc)
        self.assertEqual(self.history.reconcile(self.doc), {})
        self.assertEqual(self.history.state(member), "unknown")

    def test_durable_log_can_be_ahead_of_a_stamped_document(self):
        self.editor.replace_text("m", "已提交")
        self.history.flush()
        committed = copy.deepcopy(self.doc)
        self.editor.replace_text("m", "只写了日志")
        self.history.flush()
        self.history.load(committed)
        self.assertEqual(self.history.reconcile(committed), {})
        self.assertEqual(self.history.state(committed.members["m"]), "tool")

    def test_remerge_replaces_the_comparison_baseline(self):
        self.editor.replace_text("m", "旧版")
        remerged, _ = single(ORIGINAL)
        self.history.note_remerge(remerged)
        self.history.flush()
        first, old, remerge = self.history.records
        self.assertEqual(first["members"], {"m": text_hash(ORIGINAL)})
        self.assertEqual((remerge["type"], remerge["members"]), ("remerge", {"m": text_hash(ORIGINAL)}))
        self.history.load(remerged)
        self.assertEqual(self.history.reconcile(remerged), {})
        self.assertIsNone(self.history.state(remerged.members["m"]))
        self.assertEqual(self.history.versions("m"), [old])

    def test_autosave_atomic_recovery_and_archive(self):
        journal = self.directory / "journal"
        path = journal / "history-autosave.jsonl"
        self.history.write_autosave(journal)
        self.assertFalse(journal.exists())
        self.editor.replace_text("m", "崩溃恢复")
        [record] = self.history.pending
        self.history.write_autosave(journal)
        raw = path.read_bytes()
        self.assertNotIn(b"\r", raw)
        self.assertEqual(self.history.load_autosave(journal), [record])
        reloaded = TextHistory(self.directory, "E1")
        reloaded.load(self.doc)
        reloaded.add_pending(reloaded.load_autosave(journal))
        reloaded.add_pending(reloaded.load_autosave(journal))
        self.assertEqual(reloaded.versions("m"), [record])
        reloaded.flush()
        reloaded.discard_autosave(journal, "20261210-164527")
        self.assertFalse(path.exists())
        self.assertEqual((journal / "history-autosave-discarded-20261210-164527.jsonl").read_bytes(), raw)
        self.assertEqual(reloaded.load_autosave(journal), [])
        self.history.write_autosave(journal)
        reloaded.write_autosave(journal)
        self.assertFalse(path.exists())

    def test_ack_persists_on_its_own(self):
        self.editor.replace_text("m", "保留工具版")
        [pending] = self.history.pending
        document = document_to_json(self.doc)
        self.history.ack("m", pending["id"])
        raw = self.history.path.read_bytes()
        header, baseline, ack = map(json.loads, raw.splitlines())
        self.assertEqual((header["episode"], baseline["type"]), ("E1", "baseline"))
        self.assertEqual((ack["type"], ack["member"], ack["of"]), ("ack", "m", pending["id"]))
        self.assertEqual(self.history.pending, [pending])
        self.assertEqual(document_to_json(self.doc), document)
        self.history.flush()
        self.assertTrue(self.history.path.read_bytes().startswith(raw))
        self.assertEqual(json.loads(self.history.path.read_bytes().splitlines()[-1]), pending)

    def test_restore_declares_itself_in_a_manual_composite_step(self):
        backup = copy.deepcopy(self.doc)
        self.editor.replace_text("m", "准备还原")
        prior_stamp = self.doc.members["m"].extra["text_src"].copy()
        with self.editor.writing(by="manual", tool="DuoSub"):
            self.editor.history.run("执行备份恢复", lambda tx: self.editor.restore_document(backup))
        restore = self.history.pending[-1]
        self.assertEqual((restore["by"], restore["tool"], restore["op"], restore["before"], restore["after"]),
                         ("restore", "从备份还原", "执行备份恢复", "准备还原", ORIGINAL))
        stamp = {"by": "restore", "v": restore["id"]}
        self.assertEqual(self.doc.members["m"].extra["text_src"], stamp)
        self.editor.history.undo()
        self.assertEqual(self.doc.members["m"].extra["text_src"], prior_stamp)
        self.editor.history.redo()
        self.assertEqual(self.doc.members["m"].extra["text_src"], stamp)
        backup.members["m"].overrides["bold"] = True
        before_count = len(self.history.pending)
        self.editor.restore_document(backup)
        self.assertEqual(self.doc.members["m"].extra["text_src"], stamp)
        self.assertEqual(len(self.history.pending), before_count)


class StructuralHistoryTests(unittest.TestCase):
    setUp = stage0.Stage0.setUp
    tearDown = stage0.Stage0.tearDown
    merged = stage0.Stage0.merged

    def setup_history(self):
        doc = self.merged()
        editor = Editor(doc, self.sources)
        history = TextHistory(self.ep_dir, "E1")
        history.attach(editor)
        self.addCleanup(history.detach)
        return doc, editor, history

    def test_split_merge_lineage_is_bounded_by_each_transaction(self):
        doc, editor, history = self.setup_history()
        head = next(m for m in doc.members.values() if current_text(m) == "あっ 今日は いい天気だね")
        editor.insert_text(head.id, 3, "追加 ")
        [original] = history.pending
        gid = editor.split(head.group, jp_at=editor.visible_text(head.id).index("今日"))
        tail = editor.lane_member(doc.group(gid), "original")
        head_step, tail_step = history.pending[-2:]
        self.assertEqual((head_step["before"], head_step["after"], head_step["from"]),
                         ("あっ 追加 今日は いい天気だね", "あっ 追加", []))
        self.assertEqual((tail_step["before"], tail_step["after"], tail_step["from"]),
                         (None, "今日は いい天気だね", [head.id]))
        self.assertEqual(history.versions(tail.id), [original, tail_step])
        editor.insert_text(head.id, len(editor.visible_text(head.id)), "！")
        head_edit = history.pending[-1]
        self.assertEqual(history.versions(tail.id), [original, tail_step])
        editor.merge_with_next(head.group)
        merge, delete = history.pending[-2:]
        self.assertEqual((merge["from"], merge["after"], delete["runs"]), ([tail.id], "あっ 追加！  今日は いい天気だね", None))
        self.assertEqual(history.versions(head.id), [original, head_step, tail_step, head_edit, merge])

    def test_move_phrase_tracks_source_and_typed_characters(self):
        doc, editor, history = self.setup_history()
        first = next(m for m in doc.members.values() if current_text(m) == "こんにちは")
        second = next(m for m in doc.members.values() if current_text(m) == "あっ 今日は いい天気だね")
        editor.insert_text(first.id, 5, "追加")
        [prior] = history.pending
        self.assertTrue(editor.move_phrase(first.group, "original", "tail_to_next", at=5))
        records = {r["member"]: r for r in history.pending[1:]}
        donor, recipient = records[first.id], records[second.id]
        self.assertEqual((donor["member"], donor["after"], donor["from"]), (first.id, "こんにちは", []))
        self.assertEqual((recipient["member"], recipient["before"], recipient["after"], recipient["from"]),
                         (second.id, "あっ 今日は いい天気だね", "追加  あっ 今日は いい天気だね", [first.id]))
        self.assertEqual(history.versions(second.id), [prior, recipient])

    def test_duplicate_inherits_versions_with_new_identities(self):
        doc, editor, history = self.setup_history()
        cn = next(m for m in doc.members.values() if current_text(m) == "你好啊")
        editor.replace_text(cn.id, "你好呀")
        [prior] = history.pending
        [gid] = editor.duplicate_groups([cn.group])
        copied = editor.lane_member(doc.group(gid), "translation")
        copied_records = history.versions(copied.id)
        self.assertEqual(copied_records[0], prior)
        record = copied_records[1]
        self.assertEqual((record["before"], record["after"], record["from"], record["src_events"]),
                         (None, "你好呀", [cn.id], [["t1", 0]]))
        self.assertEqual(record["runs"], [run_to_json(r) for r in copied.runs])
        self.assertTrue(all(r.src is None for r in copied.runs))


class PerformanceTests(unittest.TestCase):
    def test_recorder_adds_under_five_ms_on_a_thousand_members(self):
        doc = Document("E1")
        for i in range(500):
            gid, cn, jp = f"g{i}", f"cn{i}", f"jp{i}"
            doc.groups.append(Group(gid, members=[cn, jp]))
            for mid, lang, lane, text in ((cn, "zh-Hans", "translation", "今天天气真好"),
                                         (jp, "ja", "original", "あっ 今日は いい天気だね")):
                doc.members[mid] = Member(mid, gid, lang, lane, "dialogue", 1000 * i, 1000 * i + 900,
                                          runs=[Run(text, ins=mid, b=len(text))])
        with tempfile.TemporaryDirectory() as directory:
            def elapsed(record):
                editor = Editor(copy.deepcopy(doc), {})
                if record:
                    history = TextHistory(Path(directory), "E1")
                    history.attach(editor)
                start = perf_counter()
                for i in range(100):
                    editor.replace_text("cn0", "今天天气真好呀" if i % 2 == 0 else "今天天气真好")
                duration = (perf_counter() - start) * 10
                if record:
                    history.detach()
                return duration

            elapsed(False)
            elapsed(True)
            baseline, recorded = zip(*[(elapsed(False), elapsed(True)) for _ in range(5)])
            without, with_history = median(baseline), median(recorded)
            overhead = with_history - without
            print(f"1000 members, median of 5 x 100 edits: {without:.3f} -> {with_history:.3f} ms/edit "
                  f"(+{overhead:.3f} ms/edit)", flush=True)
            self.assertLess(overhead, 5.0)

