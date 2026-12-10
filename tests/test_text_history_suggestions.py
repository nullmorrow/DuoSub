"""Suggestion matching, persistence and CLI contracts on disposable projects."""

from contextlib import redirect_stderr, redirect_stdout
import hashlib
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from subkit import duosub_cli
from subkit.core import instance
from subkit.core.ops import Editor
from subkit.core.text_history import TextHistory, _json_lines, _record, text_hash
from subkit.core.workspace import DOCUMENT_FILE, Episode, Project
from subkit.model.document import Document, Group, Member, Run
from tests.test_duosub_cli import _project_files
from tests.test_text_origin import single


FIRST = "2026-12-10T09:14:00+11:00"
SECOND = "2026-12-10T10:14:00+11:00"


class SuggestionImportTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.project = Project.create(self.folder / "工程", "建议测试")
        self.episode = self.project.add_episode("S01E01")
        source_file = self.folder / "原文.srt"
        source_file.write_text("1\n00:00:01,000 --> 00:00:03,000\n原句\n", encoding="utf-8")
        source = self.episode.add_source(source_file, lang="ja", lane="original")
        member = Member("m", "g", "ja", "original", "dialogue", 1000, 3000,
                        runs=[Run("原句", src=source.id, e=0, b=2)])
        self.episode.document = Document(self.episode.id, groups=[Group("g", members=["m"])], members={"m": member})
        self.episode.save()
        self.path = self.episode.dir / "history.jsonl"
        self.file = self.project.root / "建议.json"
        self.enterContext(patch.object(instance, "duosub_running", return_value=False))

    def invoke(self, *args, code=0):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                returned = duosub_cli.main(list(map(str, args)))
            except SystemExit as exc:
                returned = exc.code
        self.assertEqual(returned, code, out.getvalue() + err.getvalue())
        return (out if code == 0 else err).getvalue()

    def run_import(self, *options, code=0):
        return self.invoke("history", "import-suggestions", self.project.root, self.file, *options, code=code)

    def history(self, *options):
        return self.invoke("history", self.project.root, "--episode", "1", "--row", "1", *options)

    def entry(self, expected="原句", proposed="建议句", **fields):
        return {"episode": 1, "member": "m", "expect": {"text": expected}, "text": proposed,
                "verdict": "rejected", **fields}

    def write_file(self, *entries, **fields):
        data = {"format": "duosub-suggestions", "version": 1, "batch": "第一轮", "author": "审阅者",
                "decided_by": "裁定人", "suggestions": entries, **fields}
        self.file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8", newline="\n")

    def seed_versions(self):
        doc = self.episode.document
        history = self.episode.text_history
        editor = Editor(doc, self.episode.sources)
        history.attach(editor)
        self.addCleanup(history.detach)
        for at, text in ((FIRST, "旧句"), (SECOND, "现在"), (SECOND, "旧句")):
            with patch("subkit.core.text_history._now", return_value=at):
                editor.replace_text("m", text)
        self.episode.save()
        return history

    def test_exact_locating_highest_and_offset_cutoff(self):
        self.seed_versions()
        self.write_file(
            self.entry("旧句"), self.entry("现在", "历史建议"), self.entry("原句", "关于原文"),
            self.entry(proposed="旧时建议", expect={"text": "旧句", "version_at": "2026-12-09T22:14:00Z"}),
            self.entry(proposed="过早", expect={"text": "旧句", "version_at": "2026-12-09T22:13:59Z"}),
            self.entry(proposed="原文无时间", expect={"text": "原句", "version_at": "2000-01-01T00:00:00Z"}),
        )
        results = json.loads(self.run_import("--json"))["entries"]
        self.assertEqual([item["version"] for item in results], [3, 2, 0, 1, None, 0])
        self.assertIn("  第 3 版：旧句\n", self.run_import())

    def test_prehistory_is_linked_under_synthetic_entry(self):
        self.path.write_bytes(_json_lines([
            {"format": "duosub-history", "format_version": 1, "episode": self.episode.id},
            _record("text", FIRST, member="m", before="留痕前", after="原句", by="tool"),
        ]))
        self.write_file(self.entry("留痕前"))
        report = json.loads(self.run_import("--json", "--write"))
        self.assertEqual(report["entries"][0]["version"], 1)
        record, = json.loads(self.history("--json"))["members"][0]["suggestions"]
        self.assertEqual(record["target"], "prehistory")
        self.assertIn("第 1 版 · 来源不详（开始留痕之前） · 留痕前\n"
                      "      未采纳的建议 · 审阅者 · 第一轮 · 裁定：未采纳 · 裁定人 · 建议句\n",
                      self.history())

    def test_refusal_reasons_and_human_totals(self):
        self.write_file(
            self.entry(), self.entry(episode="E99"), self.entry(member="不存在"),
            self.entry(verdict=[]), self.entry(proposed="  "), self.entry(proposed="原句"),
            self.entry("没有这版"),
        )
        self.assertEqual(self.run_import().splitlines(), [
            "S01E01 m · 对上第 0 版 · 未采纳",
            "E99 m · 对不上：找不到集 E99",
            "S01E01 不存在 · 对不上：找不到成员 不存在",
            "S01E01 m · 对不上：裁定只能是 rejected、rewritten 或 pending",
            "S01E01 m · 对不上：建议的文字不能为空",
            "S01E01 m · 对不上：建议和它针对的那一版文字相同",
            "S01E01 m · 对不上：这一行没有哪一版的文字等于 expect.text",
            "  第 0 版：原句",
            "合计：对上 1，已导入过 0，对不上 6",
        ])

    def test_unrecognized_file_is_refused(self):
        self.assertIn(f"无法识别的建议文件：{self.file}", self.run_import(code=2))
        for raw in (b"[]", b"broken", b"\xff", b'{"format":"duosub-suggestions","version":true,"suggestions":[]}',
                    b'{"format":"duosub-suggestions","version":1,"suggestions":{}}',
                    b'{"format":"changeset","version":1,"suggestions":[]}'):
            with self.subTest(raw=raw):
                self.file.write_bytes(raw)
                self.assertIn(f"无法识别的建议文件：{self.file}", self.run_import("--write", code=2))
        self.assertFalse(self.path.exists())

    def test_dry_run_then_write_twice_with_duplicates_and_conflicts(self):
        entry = self.entry(reason="提出理由", verdict_reason="裁定理由", item="B-017")
        self.write_file(
            entry, {**entry, "reason": "不参与去重"}, {**entry, "verdict": "pending"},
            {**entry, "verdict_reason": "新裁定理由"}, {**entry, "decided_by": "新人"},
            {**entry, "author": "另一人", "batch": "改写轮", "verdict": "rewritten", "adopted_text": "改写句"},
            {**entry, "text": "另一个写法", "author": None, "decided_by": None, "verdict": "pending"},
        )
        before = _project_files(self.project.root)
        dry = json.loads(self.run_import("--json"))
        self.assertEqual(_project_files(self.project.root), before)
        self.assertEqual(dry["total"], {"matched": 3, "duplicate": 1, "unmatched": 0, "conflict": 3})
        self.assertEqual(dry["entries"][2], {"episode": "S01E01", "member": "m", "status": "conflict",
                                           "version": 0, "reason": "已导入过，裁定不同"})
        self.assertEqual(json.loads(self.run_import("--write", "--json")), {**dry, "written": 3})
        history_bytes = self.path.read_bytes()
        self.assertNotIn(b"\r", history_bytes)
        header, block, first, second, third = map(json.loads, history_bytes.splitlines())
        self.assertEqual(header["format_version"], 1)
        self.assertEqual(block, dict(type="suggestion_import", id=block["id"], at=block["at"],
                                    file="建议.json", sha256=hashlib.sha256(self.file.read_bytes()).hexdigest(),
                                    batch="第一轮", count=3))
        self.assertEqual(first, {"type": "suggestion", "id": first["id"], "at": block["at"], "episode": "S01E01",
                                 "member": "m", "group": "g", "lane": "original", "target": "original",
                                 "expect_hash": text_hash("原句"), "text": "建议句", "author": "审阅者",
                                 "reason": "提出理由", "batch": "第一轮", "verdict": "rejected",
                                 "verdict_reason": "裁定理由", "decided_by": "裁定人", "item": "B-017",
                                 "adopted_text": None, "import": block["id"], "source": "file"})
        self.assertEqual((second["author"], second["adopted_text"], third["decided_by"]), ("另一人", "改写句", None))
        self.assertEqual(self.run_import("--write").splitlines()[-2:], [
            "合计：对上 0，已导入过 4，对不上 3", "已写入 0 条建议",
        ])
        after = _project_files(self.project.root)
        self.assertEqual(after.pop(self.path.relative_to(self.project.root).as_posix()), history_bytes)
        self.assertEqual(after, before)
        self.assertEqual(json.loads(self.history("--json"))["members"][0]["suggestions"], [first, second, third])
        self.assertEqual(self.history().splitlines()[1:], [
            "    第 0 版 · 原字幕 · 原句",
            "      未采纳的建议 · 审阅者 · 第一轮 · 提出理由 · 裁定：未采纳 · 裁定人 · 裁定理由 · 建议句",
            "      建议原文（改写后采纳） · 另一人 · 改写轮 · 提出理由 · 裁定：改写后采纳 · 裁定人 · 裁定理由 · 建议句",
            "      待定的建议 · 第一轮 · 提出理由 · 裁定：待定 · 裁定理由 · 另一个写法",
        ])
        query = self.invoke("query", self.project.root, "--episode", "1", "--row", "1", "--no-export")
        self.assertIsNone(json.loads(query.splitlines()[0])["members"][0]["versions"])
        reopened = Episode.open(self.project, self.episode.dir)
        self.assertIsNone(reopened.text_history.mark_state(reopened.document.members["m"]))
        self.assertEqual(reopened.text_history.versions("m"), [])
        self.assertEqual(reopened.text_history.batches(), [])

    def test_write_checks_held_lock_and_refuses_file_changed_after_matching(self):
        self.write_file(self.entry())
        document = self.episode.dir / DOCUMENT_FILE
        initial = document.read_bytes()
        matcher = duosub_cli.SuggestionMatcher.match

        def match_then_change(instance_matcher, *args):
            self.assertIsNotNone(instance.held_project_lock(self.project.root))
            result = matcher(instance_matcher, *args)
            document.write_bytes(initial + b"\n")
            return result

        with patch.object(duosub_cli.SuggestionMatcher, "match", match_then_change):
            error = self.run_import("--write", code=2)
        self.assertIn("核对后集文件已变化，请重新试跑", error)
        self.assertIsNone(instance.held_project_lock(self.project.root))
        self.assertFalse(self.path.exists())
        self.assertEqual(document.read_bytes(), initial + b"\n")

    def test_existing_history_is_append_only_and_old_index_still_loads(self):
        history = self.seed_versions()
        before = self.path.read_bytes()
        document = (self.episode.dir / DOCUMENT_FILE).read_bytes()
        version_ids = [item["id"] for item in history.versions("m")]
        self.write_file(self.entry("旧句"))
        self.run_import("--write")
        self.assertTrue(self.path.read_bytes().startswith(before))
        self.assertEqual((self.episode.dir / DOCUMENT_FILE).read_bytes(), document)

        class Phase2Index(TextHistory):
            def _index(self, record):
                if record.get("type") in ("suggestion_import", "suggestion"):
                    self._position += 1
                    self._by_id[record["id"]] = record
                else:
                    super()._index(record)

        old_reader = Phase2Index(self.episode.dir, self.episode.id)
        old_reader.load(self.episode.document)
        self.assertEqual([item["id"] for item in old_reader.versions("m")], version_ids)
        self.assertEqual(old_reader.mark_state(self.episode.document.members["m"]), "tool")


class SuggestionHistoryTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.doc, self.sources = single("原句")
        self.member = self.doc.members["m"]
        self.history = TextHistory(self.folder, self.doc.episode)
        self.history.load(self.doc)

    def suggestion(self, target, *, text="另一个写法", mid="m", verdict="rejected"):
        return _record("suggestion", FIRST, member=mid, target=target, text=text, verdict=verdict,
                       expect_hash=text_hash("原句"), batch="批次", author=None)

    def entries(self):
        return self.history.version_list(self.member, self.doc, self.sources, include_prehistory=True)

    def test_independent_append_does_not_flush_pending_and_preserves_file_order(self):
        queued = self.suggestion("original")
        target_record = _record("text", FIRST, member="m", before="原句", after="版本", by="tool")
        self.history.add_pending([target_record])
        to_pending = [queued, self.suggestion(target_record["id"])]
        self.assertFalse(self.history.add_suggestions(to_pending, self.doc))
        self.assertEqual(self.history.load_autosave(self.folder / "journal"), [target_record, *to_pending])
        self.assertFalse(self.history.path.exists())

        immediate = self.suggestion("original")
        self.assertTrue(self.history.add_suggestions([immediate], self.doc))
        self.assertEqual(self.history.pending, [target_record, *to_pending])
        self.assertEqual(self.history.suggestions_for(self.member, self.entries())[0], [immediate, queued])
        self.history.flush()
        self.history.load(self.doc)
        self.assertEqual(self.history.suggestions_for(self.member, self.entries())[0], [immediate, queued])

    def test_states_cache_and_lineage_use_target_id(self):
        ancestor = _record("text", FIRST, member="previous", before="原句", after="旧版", by="tool")
        child = _record("text", SECOND, member="m", before="旧版", after="原句", by="tool",
                        **{"from": ["previous"]})
        self.history.add_pending([ancestor, child])
        self.history.flush()
        suggestion = self.suggestion(ancestor["id"], mid="previous")
        self.assertTrue(self.history.add_suggestions([suggestion], self.doc))
        self.assertIn([suggestion], self.history.suggestions_for(self.member, self.entries()).values())
        self.assertTrue(self.history.has_open_suggestions(self.member))
        with patch.object(self.history, "_version_lineage", side_effect=AssertionError("expected cached lookup")):
            self.assertTrue(self.history.has_open_suggestions(self.member))
        self.assertEqual(self.history.suggestion_state(suggestion, self.member), "open")
        closed = self.suggestion("original", verdict="rewritten")
        self.assertEqual(self.history.suggestion_state(closed, self.member), "closed")
        self.assertEqual(self.history.suggestion_state(self.suggestion("original", text="原句"), self.member), "closed")
        adoption = _record("text", SECOND, member="m", before="原句", after=suggestion["text"], by="manual",
                           adopted_suggestion=suggestion["id"])
        self.history.add_pending([adoption])
        self.assertEqual(self.history.suggestion_state(suggestion, self.member), "adopted")
        self.assertFalse(self.history.has_open_suggestions(self.member))

    def test_first_text_edit_after_suggestion_only_append_establishes_baseline(self):
        self.history.add_suggestions([self.suggestion("original")], self.doc)
        self.assertFalse(self.history.has_records)
        before = self.history.path.read_bytes()
        self.history.load(self.doc)
        self.assertFalse(self.history.has_version_history)
        editor = Editor(self.doc, self.sources)
        self.history.attach(editor)
        self.addCleanup(self.history.detach)
        editor.replace_text("m", "修改之后")
        self.history.flush()
        self.assertTrue(self.history.path.read_bytes().startswith(before))
        self.assertTrue(self.history.has_version_history)
        self.history.load(self.doc)
        self.assertEqual(self.history.mark_state(self.member), "tool")
        self.assertEqual([entry.text for entry in self.entries()], ["原句", "修改之后"])

    def test_history_only_records_leave_batch_comparison_unchanged(self):
        batch = _record("batch", FIRST, label="真实批次")
        self.history.add_pending([batch])
        self.history.flush()
        before = (self.history.mark_state(self.member), self.history.changed_since(self.member, batch["id"]),
                  self.history.batches(), self.entries())
        self.history.add_suggestions([self.suggestion("original")], self.doc)
        self.history.load(self.doc)
        after = (self.history.mark_state(self.member), self.history.changed_since(self.member, batch["id"]),
                 self.history.batches(), self.entries())
        self.assertEqual(before, after)
