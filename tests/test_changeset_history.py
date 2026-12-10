"""Changeset text provenance, overwrite warnings and CLI write reports."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from subkit import duosub_cli
from subkit.core import instance
from subkit.core.changeset import (Changeset, ChangesetError, apply_changes, apply_changes_with_report,
                                   check_change, check_changes, load_changeset)
from subkit.core.ops import Editor
from subkit.core.text_history import TextHistory
from subkit.core.workspace import DOCUMENT_FILE, Project
from subkit.model.document import Document, Group, Member, Run
from subkit.model.serialize import load_document
from tests.test_text_origin import single


AT = "2026-01-02T03:04:59-09:30"
WARNING = "这一行现在是你手改的文字，写入会覆盖它"
DATED_WARNING = "这一行现在是你手改的文字（01-02 03:04），写入会覆盖它"


def text_change(before="原句", after="校订", **fields):
    return dict(id=42, episode="E1", group="g", member="m", expect={"text": before}, set={"text": after}) | fields


class ChangesetHistoryTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.folder / "改动集.json"
        self.doc, self.sources = single("原句")
        self.editor = Editor(self.doc, self.sources)
        self.history = TextHistory(self.folder, "E1")

    def write_changeset(self, *changes, **metadata):
        payload = dict(format="duosub-changeset", format_version=1, label="校订单", changes=changes) | metadata
        raw = (json.dumps(payload, ensure_ascii=False, indent=2).replace("\n", "\r\n") + "\r\n").encode("utf-8")
        self.path.write_bytes(raw)
        return raw

    def manual_edit(self):
        self.history.attach(self.editor)
        self.addCleanup(self.history.detach)
        with patch("subkit.core.text_history._now", return_value=AT), self.editor.writing(by="manual", tool="DuoSub"):
            self.editor.replace_text("m", "手改稿")
        record, = self.history.pending
        return record

    def test_old_changeset_keeps_entire_check_and_apply_reports(self):
        self.write_changeset(text_change())
        parsed = load_changeset(self.path)
        old_call = Changeset(parsed.label, parsed.changes)
        self.assertEqual((old_call.author, old_call.batch, parsed.author, parsed.batch), (None, None, None, "校订单"))
        expected = [{"id": 42, "episode": "E1", "row": 1, "group": "g", "member": "m", "field": "text",
                     "expected": "原句", "current": "原句", "new": "校订", "status": "ok", "message": ""}]
        self.assertEqual(check_changes(self.doc, old_call.changes), expected)
        self.assertEqual(check_changes(self.doc, parsed.changes, history=self.history), expected)

        plain = Editor(deepcopy(self.doc), self.sources)
        recorded = Editor(deepcopy(self.doc), self.sources)
        self.history.attach(recorded)
        self.addCleanup(self.history.detach)
        expected_apply = (expected, {("g", "m", "text"): "校订"})
        self.assertEqual(apply_changes_with_report(plain, old_call.changes, label=old_call.label, episode="E1"),
                         expected_apply)
        self.assertEqual(apply_changes_with_report(recorded, parsed.changes, label=parsed.label, episode="E1",
                                                   changeset=parsed), expected_apply)
        self.assertEqual(self.history.pending[0]["label"], "校订单")

    def test_author_batch_and_per_member_metadata(self):
        self.history.attach(self.editor)
        self.addCleanup(self.history.detach)
        self.write_changeset(
            text_change(reason="统一称呼", confidence="medium"),
            dict(id="样式行", episode="E1", group="g", member="m", expect={"overrides": {}},
                 set={"overrides": {"b": True}}, reason="加粗"),
            author="校对员", batch="第一轮",
        )
        changeset = load_changeset(self.path)
        self.assertEqual((changeset.author, changeset.batch), ("校对员", "第一轮"))
        applied = apply_changes(self.editor, changeset.changes, label=changeset.label, changeset=changeset,
                                approved_by="manual")
        self.assertEqual(applied, {("g", "m", "text"): "校订", ("g", "m", "overrides"): {"b": True}})
        batch, record = self.history.pending
        self.assertEqual(batch, dict(type="batch", id=batch["id"], at=record["at"], label="第一轮",
                                     by="tool", author="校对员", tool="改动集", changeset_sha=None))
        self.assertEqual({key: record[key] for key in ("author", "batch", "reason", "confidence", "change",
                                                      "approved_by", "op")},
                         dict(author="校对员", batch=batch["id"], reason="统一称呼", confidence="medium",
                              change="42", approved_by="manual", op="校订单"))

    def test_metadata_must_be_nonempty_strings(self):
        for key in ("author", "batch"):
            for invalid in ("", " \t", None, 7):
                with self.subTest(key=key, invalid=invalid):
                    self.write_changeset(text_change(), **{key: invalid})
                    with self.assertRaises(ChangesetError) as caught:
                        load_changeset(self.path)
                    self.assertEqual((caught.exception.field, caught.exception.detail), (key, "应为非空字符串"))

    def test_expect_text_src_matches_all_writers_and_null(self):
        for actual in (None, "manual", "tool", "restore", "unknown"):
            self.doc.members["m"].extra.clear()
            if actual is not None:
                self.doc.members["m"].extra["text_src"] = {"by": actual, "v": "h_original"}
            for expected in (None, "manual", "tool", "restore", "unknown"):
                with self.subTest(actual=actual, expected=expected):
                    self.write_changeset(text_change(expect={"text": "原句", "text_src": expected}, set={"text": "原句"}))
                    change, = load_changeset(self.path).changes
                    text, source = check_change(self.doc, change)
                    self.assertEqual(text["status"], "ok")
                    self.assertEqual(source, dict(id=42, episode="E1", row=1, group="g", member="m",
                                                  field="text_src", expected=expected, current=actual, new=None,
                                                  status="ok" if actual == expected else "mismatch",
                                                  message="" if actual == expected else "与期望现状不符"))

    def test_text_src_is_expect_only_and_member_level(self):
        cases = (
            (text_change(expect={"text_src": "自动", "text": "原句"}), "expect.text_src", "无效值"),
            (text_change(set={"text_src": "tool"}), "set.text_src", "只能用于核对"),
            (dict(episode="E1", group="g", expect={"hidden": False, "text_src": None}, set={"hidden": True}),
             "expect.text_src", "成员级字段需要 member"),
        )
        for change, field, message in cases:
            with self.subTest(field=field, message=message):
                self.write_changeset(change)
                with self.assertRaises(ChangesetError) as caught:
                    load_changeset(self.path)
                self.assertEqual(caught.exception.field, field)
                self.assertIn(message, caught.exception.detail)

    def test_warning_time_is_from_exact_stamp_and_uses_stored_local_time(self):
        first = self.manual_edit()
        with self.editor.writing(by="manual"):
            self.editor.replace_text("m", "较新的手改")
        self.editor.history.undo()
        self.assertEqual(self.doc.members["m"].extra["text_src"]["v"], first["id"])
        self.write_changeset(text_change("手改稿"))
        change, = load_changeset(self.path).changes
        for history, expected in ((self.history, DATED_WARNING), (None, WARNING),
                                  (TextHistory(self.folder, "E1"), WARNING)):
            with self.subTest(expected=expected, history=history):
                row, = check_changes(self.doc, [change], history=history)
                self.assertEqual((row["status"], row["message"]), ("warning", expected))

    def test_mismatch_and_error_win_over_warning(self):
        self.manual_edit()
        self.write_changeset(text_change("原句"), text_change("手改稿", id="duplicate"))
        stale, duplicate = load_changeset(self.path).changes
        first, second = check_changes(self.doc, [stale, duplicate], history=self.history)
        self.assertEqual((first["status"], first["message"]), ("mismatch", "与期望现状不符"))
        self.assertEqual((second["status"], second["message"]), ("error", "同一成员的字段重复"))

        # The expectation can pass and the setter still fail the post-write verification.
        with patch.object(self.editor, "replace_editor_text", return_value=False):
            [row], written = apply_changes_with_report(self.editor, [duplicate], label="校订单", episode="E1")
        self.assertEqual((row["status"], row["message"], written),
                         ("error", "写入复核不符，期望 '校订'，实际 '手改稿'", {}))
        self.assertEqual(self.editor.manual_overwrites, [])

    def test_core_writes_through_warning_and_links_the_manual_version(self):
        manual = self.manual_edit()
        self.write_changeset(text_change("手改稿"))
        change, = load_changeset(self.path).changes
        [row], written = apply_changes_with_report(self.editor, [change], label="校订单", episode="E1")
        self.assertEqual((row["status"], row["message"], written),
                         ("warning", DATED_WARNING, {("g", "m", "text"): "校订"}))
        self.assertEqual(self.editor.manual_overwrites, ["m"])
        record = self.history.pending[-1]
        self.assertEqual((record["before"], record["after"], record["overwrote_manual"]), ("手改稿", "校订", manual["id"]))
        self.assertEqual(self.doc.members["m"].extra["text_src"], {"by": "tool", "v": record["id"]})
        self.editor.replace_text("m", "再次校订")
        self.assertEqual(self.editor.manual_overwrites, [])
        self.assertIsNone(self.history.pending[-1]["overwrote_manual"])

    def test_unchanged_text_and_manual_writer_do_not_count_as_overwrites(self):
        manual = self.manual_edit()
        self.write_changeset(text_change("手改稿", "手改稿"))
        change, = load_changeset(self.path).changes
        [row], written = apply_changes_with_report(self.editor, [change], label="校订单", episode="E1")
        self.assertEqual((row["status"], row["message"], written),
                         ("ok", "", {("g", "m", "text"): "手改稿"}))
        self.assertEqual(self.history.pending, [manual])
        self.assertEqual(self.editor.manual_overwrites, [])
        with self.editor.writing(by="manual"):
            self.editor.replace_text("m", "再手改")
        record = self.history.pending[-1]
        self.assertEqual((record["after"], record["by"], record["overwrote_manual"]), ("再手改", "manual", None))
        self.assertEqual(self.editor.manual_overwrites, [])

    def test_uses_stamps_without_recorder_and_nested_writer_takes_precedence(self):
        stamp = {"by": "manual", "v": "h_saved"}
        self.doc.members["m"].extra["text_src"] = stamp
        self.write_changeset(text_change())
        change, = load_changeset(self.path).changes

        def tool_step(_tx):
            apply_changes(self.editor, [change], label="校订单")

        with self.editor.writing(by="manual"):
            self.editor.history.run("外层手改", tool_step)
        self.assertEqual(self.editor.manual_overwrites, ["m"])
        self.assertEqual(self.doc.members["m"].extra["text_src"], stamp)

        def manual_step(_tx):
            with self.editor.writing(by="manual"):
                self.editor.replace_text("m", "再手改")

        self.editor.history.run("外层工具", manual_step)
        self.assertEqual(self.editor.manual_overwrites, [])
        self.assertEqual(self.doc.members["m"].extra["text_src"], stamp)

    def cli_project(self, name, *, record_history=True):
        project = Project.create(self.folder / name, "覆盖手改")
        episode = project.add_episode("S01E01")
        member = Member("m", "g", "zh-Hans", "translation", "dialogue", 1000, 2000,
                        runs=[Run("原句", ins="原", b=2)])
        episode.document = Document(episode.id, members={"m": member}, groups=[Group("g", members=["m"])])
        editor = Editor(episode.document, episode.sources)
        if record_history:
            history = episode.text_history
            history.attach(editor)
            try:
                with patch("subkit.core.text_history._now", return_value=AT), editor.writing(by="manual"):
                    editor.replace_text("m", "手改稿")
            finally:
                history.detach()
            manual, = history.pending
        else:
            editor.replace_text("m", "手改稿")
            manual = {"id": "h_not_found"}
            member.extra["text_src"] = {"by": "manual", "v": manual["id"]}
        episode.save()
        return project, episode, manual["id"]

    def invoke(self, project, *options):
        out, err = StringIO(), StringIO()
        with patch.object(instance, "duosub_running", return_value=False), redirect_stdout(out), redirect_stderr(err):
            code = duosub_cli.main(["apply", str(project.root), str(self.path), *options])
        self.assertEqual((code, err.getvalue()), (0, ""), out.getvalue() + err.getvalue())
        return out.getvalue().splitlines()

    def test_cli_warning_and_human_write_count_with_dependency_waves(self):
        project, episode, manual = self.cli_project("human")
        raw = self.write_changeset(
            text_change("手改稿", episode=1, reason="统一称呼", confidence="high"),
            dict(id="隐藏组", episode=1, group="g", expect={"hidden": False}, set={"hidden": True}, requires=[42]),
            author="校对员", batch="第二轮",
        )
        files = [episode.dir / filename for filename in (DOCUMENT_FILE, "history.jsonl")]
        before = [path.read_bytes() for path in files]
        dry = self.invoke(project, "--human")
        self.assertIn(f" · warning · 期望 \"手改稿\" · 当前 \"手改稿\" · 新值 \"校订\" · {DATED_WARNING}", dry[0])
        self.assertIn("试跑通过 · 2 个字段", dry[-1])
        self.assertEqual([path.read_bytes() for path in files], before)
        report = self.invoke(project, "--write", "--human")
        self.assertEqual(report[0], dry[0])
        self.assertEqual(report[-1], "1 行覆盖了手改")
        self.assertIn("已写入 1 集", report[-2])
        saved = load_document(files[0])
        self.assertEqual(saved.members["m"].text, "校订")
        self.assertIn("hidden", saved.groups[0].flags)
        batch, record = [json.loads(line) for line in files[1].read_bytes().splitlines()[-2:]]
        self.assertEqual(batch, dict(type="batch", id=batch["id"], at=record["at"], label="第二轮", by="tool",
                                     author="校对员", tool="改动集", changeset_sha=sha256(raw).hexdigest()))
        self.assertEqual({key: record[key] for key in ("batch", "author", "reason", "confidence", "change",
                                                      "overwrote_manual")},
                         dict(batch=batch["id"], author="校对员", reason="统一称呼", confidence="high",
                              change="42", overwrote_manual=manual))

    def test_cli_json_write_count_without_history_record(self):
        project, episode, manual = self.cli_project("json", record_history=False)
        self.write_changeset(text_change("手改稿", episode=1))
        dry = self.invoke(project)
        self.assertEqual((json.loads(dry[0])["status"], json.loads(dry[0])["message"]), ("warning", WARNING))
        self.assertFalse((episode.dir / "history.jsonl").exists())
        row, summary = self.invoke(project, "--write")
        self.assertEqual(row, dry[0])
        self.assertEqual(json.loads(summary.rsplit(" · ", 1)[-1]), {"manual_overwrites": 1})
        self.assertEqual(load_document(episode.dir / DOCUMENT_FILE).members["m"].text, "校订")
        *_, batch, record = [json.loads(line) for line in (episode.dir / "history.jsonl").read_bytes().splitlines()]
        self.assertEqual((batch["label"], record["overwrote_manual"]), ("校订单", manual))

        self.write_changeset(text_change("校订", "再校订", episode=1))
        row, summary = self.invoke(project, "--write")
        self.assertEqual(json.loads(row)["status"], "ok")
        self.assertEqual(json.loads(summary.rsplit(" · ", 1)[-1]), {"manual_overwrites": 0})
