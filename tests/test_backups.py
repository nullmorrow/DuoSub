"""Backup listing, document differences, undo and guarded CLI persistence."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import datetime
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from subkit import duosub_cli
from subkit.core import instance
from subkit.core.backups import diff_documents, list_backups
from subkit.core.ops import Editor
from subkit.core.workspace import DOCUMENT_FILE, EPISODE_FILE, Episode, Project
from subkit.model.document import Annotation, Comment, Document, Group, Member, Run, Tombstone
from subkit.model.serialize import document_to_json, load_document, save_document
from tests.test_duosub_cli import _cli, _project_files


def _member(gid, text, *, start=1000):
    return Member(f"m_{gid}", gid, "ja", "original", "dialogue", start, start + 1000, style="JP",
                  runs=[Run(text, ins=f"i_{gid}", b=len(text))], rev=8, extra={"unknown": {"value": [1]}})


def _document(episode="S01E04"):
    first = _member("first", "字幕", start=1005)
    second = _member("second", "歌", start=2500)
    first.speaker = {"label": "人物", "by": "user"}
    annotation = Annotation("ruby", "ruby", first.id, [{"ins": "i_first", "a": 0, "b": 2}],
                            "字幕", "じまく", status="confirmed", origin="manual")
    return Document(
        episode, revision=17, groups=[Group("first", members=[first.id], comments=["note"], flags=["hidden"]),
                                      Group("second", kind="song", members=[second.id])],
        members={first.id: first, second.id: second},
        comments={"note": Comment("note", "first", "note", text="手记", extra={"unknown": ["保留"]})},
        annotations={annotation.id: annotation},
        karaoke={"track": {"id": "track", "beats": [{"t0": 2500, "t1": 2800}]}},
        tombstones=[Tombstone("o1", 2, 0, 1, "旧", "op")],
        rules=[{"type": "ruby", "words": ["字幕"]}], extra={"unknown": {"values": [1, 2]}},
    )


class DocumentBackupTests(unittest.TestCase):
    def test_listing_uses_name_time_and_numeric_suffix(self):
        with TemporaryDirectory() as folder:
            episode = Path(folder)
            journal = episode / "journal"
            saved = journal / "backups"
            saved.mkdir(parents=True)
            entries = [
                (saved, "document-20261205-231456-精修.json"),
                (saved, "document-20261205-231456-精修-2.json"),
                (saved, "document-20261205-231456-精修-10.json"),
                (journal, "autosave-discarded-20261206-000001.json"),
                (journal, "autosave-discarded-20261206-000001-1.json"),
                (journal, "autosave.json"),
                (journal, "document-20261207-000001-放错目录.json"),
                (saved, "document-20261305-231456-坏日期.json"),
                (saved, "document-20261205-251456-坏时间.json"),
            ]
            for index, (parent, name) in enumerate(entries):
                path = parent / name
                path.write_text("{}", encoding="utf-8")
                os.utime(path, (1000000000 - index, 1000000000 - index))
            (saved / "document-20261207-000001-目录.json").mkdir()
            backups = list_backups(episode)
            self.assertEqual([item.name for item in backups], [entries[i][1] for i in (4, 3, 2, 1, 0)])
            self.assertEqual([item.label for item in backups], ["放弃的自动保存"] * 2 + ["精修"] * 3)
            self.assertEqual(backups[0].time, datetime(2026, 12, 6, 0, 0, 1))
            self.assertEqual(backups[-1].path, saved / entries[0][1])
            self.assertEqual(list_backups(episode / "missing"), [])

    def test_diff_groups_and_all_categories(self):
        old = _document()
        new = deepcopy(old)
        first = new.members["m_first"]
        first.runs[0].text = "修改"
        first.start = 1059
        first.style, first.role = "JP.Top", "top"
        first.overrides = {"pos": [100, 200], "i": True}
        first.effect = "Banner;2;0"
        new.groups[0].flags.remove("hidden")
        new.annotations["ruby"].text = "しゅうせい"
        new.groups.pop()
        del new.members["m_second"]
        extra = _member("new", "新增", start=2000)
        new.groups.insert(0, Group("new", members=[extra.id]))
        new.members[extra.id] = extra
        new.extra = {}
        diff = diff_documents(new, old)
        self.assertEqual([(g.group, g.row, g.start) for g in diff.added], [("new", 1, 2000)])
        self.assertEqual([(g.group, g.row, g.start) for g in diff.removed], [("second", 2, 2500)])
        self.assertEqual([(g.group, g.row, g.start) for g in diff.changed], [("first", 2, 1059)])
        self.assertEqual((diff.changed[0].current, diff.changed[0].backup), ("修改", "字幕"))
        self.assertEqual([name for name, count in diff.category_counts().items() if count == 1],
                         ["text", "time", "style", "position", "overrides", "effect", "hidden", "annotations"])
        self.assertEqual(diff.document_fields, ("extra",))

    def test_diff_compares_individual_times_and_hidden_fragments(self):
        before = _document()
        translation = _member("first", "译文", start=1100)
        translation.id, translation.end = "cn", 1950
        before.groups[0].members.append(translation.id)
        before.members[translation.id] = translation
        after = deepcopy(before)
        after.members["cn"].start += 1
        after.comments["note"].kind = "user_hidden"
        self.assertEqual(before.group_time(before.groups[0]), after.group_time(after.groups[0]))
        categories = diff_documents(after, before).changed[0].categories
        self.assertIn("time", categories)
        self.assertIn("hidden", categories)

    def test_diff_reports_reordering_and_bounds_preview(self):
        before = _document()
        after = deepcopy(before)
        after.groups.reverse()
        after.members["m_first"].runs[0].text = "很长" * 100
        self.assertEqual(diff_documents(after, before).document_fields, ("order",))
        preview = diff_documents(after, before).changed[0].current
        self.assertEqual(len(preview), 80)
        self.assertTrue(preview.endswith("…"))

    def test_restore_undo_redo_preserves_every_content_field(self):
        doc = _document()
        before = deepcopy(doc)
        backup = _document()
        backup.revision = 4
        backup.groups.reverse()
        backup.groups[1] = Group("added", members=["m_added"], state="confirmed")
        backup.members = {"m_added": _member("added", "替换", start=3111), "m_second": backup.members["m_second"]}
        backup.members["m_second"].start = -20
        backup.members["m_added"].rev = 2
        backup.comments = {"new_note": Comment("new_note", "second", "note", text="备份评注")}
        backup.groups[0].comments = ["new_note"]
        backup.annotations = {"other": Annotation("other", "ruby", "m_added", [{"ins": "i_added", "a": 0, "b": 2}],
                                                  "替换", "たいかん", status="hidden")}
        backup.karaoke = {"new": {"id": "new", "beats": [{"t0": -20, "t1": 2800}]}}
        backup.rules = [{"new": {"value": [3]}}]
        backup.tombstones = [Tombstone("old", 2, 5, 6, "消", "older_op")]
        backup.extra = {"backup": {"nested": [3]}}
        snapshot = deepcopy(backup)
        editor = Editor(doc, {})
        self.assertEqual(doc.group_index("first"), 0)
        self.assertTrue(editor.restore_document(backup, "还原精修"))
        self.assertEqual(len(editor.history.done), 1)
        tx = editor.history.done[0]
        self.assertEqual(tx.label, "还原精修")
        self.assertTrue(tx.keeps_text)
        self.assertTrue(tx.reading_rules_changed)
        self.assertEqual(doc.group_index("added"), 1)
        self.assertEqual(doc.revision, 18)
        snapshot.revision = 18
        self.assertEqual(doc, snapshot)
        backup.extra["backup"]["nested"].append(99)
        backup.members["m_added"].runs[0].text = "改了备份对象"
        self.assertIs(editor.history.undo(), tx)
        before.revision = 19
        self.assertEqual(doc, before)
        self.assertEqual(list(doc.members), list(before.members))
        self.assertEqual(doc.group_index("first"), 0)
        self.assertIs(editor.history.redo(), tx)
        snapshot.revision = 20
        self.assertEqual(doc, snapshot)
        self.assertEqual(list(doc.members), list(snapshot.members))

    def test_restore_same_content_preserves_redo_stack(self):
        doc = _document()
        editor = Editor(doc, {})
        editor.hide_many(["first"], False)
        undone = editor.history.undo()
        backup = deepcopy(doc)
        backup.revision = 0
        revision = doc.revision
        self.assertFalse(editor.restore_document(backup))
        self.assertEqual(doc.revision, revision)
        self.assertEqual(editor.history.done, [])
        self.assertEqual(editor.history.undone, [undone])

    def test_restore_refuses_other_episode(self):
        editor = Editor(_document(), {})
        with self.assertRaisesRegex(ValueError, "集号对不上"):
            editor.restore_document(_document("S01E05"))
        self.assertEqual(editor.history.done, [])


class BackupCliTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Project.create(Path(temp.name) / "还原.DuoSub", "还原试验")
        self.episode = self.project.add_episode("S01E04", number=4)
        self.episode.document = _document()
        self.episode.save()
        self.previous = deepcopy(self.episode.document)
        self.previous.revision = 4
        self.previous.members["m_first"].runs[0] = Run("旧字", ins="i_first", b=2)
        self.backup = self.episode.backup_document(self.previous, "精修")
        self.args = ("restore", str(self.project.root), "--episode", "4", "--backup", self.backup.name)

    def _invoke(self, *options):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(instance, "duosub_running", return_value=False), redirect_stdout(out), redirect_stderr(err):
            try:
                result = duosub_cli.main([*self.args, *options])
            except SystemExit as exc:
                result = exc.code
        return result, out.getvalue(), err.getvalue()

    def test_memory_backup_uses_same_collisions_and_leaves_saved_bytes(self):
        saved = self.episode.dir / DOCUMENT_FILE
        original = saved.read_bytes()
        with patch("subkit.core.workspace.time.strftime", return_value="20261206-193000"):
            copied = self.episode.backup("还原前")
            memory = self.episode.backup_document(self.previous, "还原前")
        self.assertEqual(copied.name, "document-20261206-193000-还原前.json")
        self.assertEqual(memory.name, "document-20261206-193000-还原前-1.json")
        self.assertEqual(copied.read_bytes(), original)
        self.assertEqual(load_document(memory), self.previous)
        self.assertEqual(saved.read_bytes(), original)

    def test_cli_list_and_preview_are_read_only_and_qt_free(self):
        journal = self.episode.dir / "journal"
        discarded = journal / "autosave-discarded-20201206-231919.json"
        discarded.write_bytes(self.backup.read_bytes())
        before = _project_files(self.project.root)
        listing = _cli("backups", str(self.project.root), "--episode", "E04", module=False)
        self.assertEqual(listing.returncode, 0, listing.stderr)
        *rows, summary = listing.stdout.splitlines()
        self.assertTrue(summary.startswith("# "))
        records = list(map(json.loads, rows))
        self.assertEqual([(r["episode"], r["name"], r["label"]) for r in records],
                         [("S01E04", self.backup.name, "精修"), ("S01E04", discarded.name, "放弃的自动保存")])
        preview = _cli(*self.args[:-1], discarded.name, module=False)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        row, summary = preview.stdout.splitlines()
        self.assertEqual(json.loads(row), {
            "episode": "S01E04", "status": "changed", "group": "first", "row": 1, "start": 1005,
            "current": "字幕", "backup": "旧字", "categories": ["text"],
        })
        self.assertIn("# S01E04 · 试跑", summary)
        self.assertEqual(_project_files(self.project.root), before)

    def test_cli_write_backs_up_saved_bytes_then_restores(self):
        path = self.episode.dir / DOCUMENT_FILE
        original = path.read_bytes()
        result, out, err = self._invoke("--write")
        self.assertEqual(result, 0, out + err)
        self.assertIn("已从备份还原", out)
        self.assertFalse((self.project.root / "cache" / "duosub.lock").exists())
        backups = list_backups(self.episode.dir)
        previous, = [item for item in backups if item.label == "还原前"]
        self.assertEqual(previous.path.read_bytes(), original)
        restored = load_document(path)
        expected = deepcopy(self.previous)
        expected.revision = self.episode.document.revision + 1
        history_file = self.episode.dir / "history.jsonl"
        records = [json.loads(line) for line in history_file.read_text(encoding="utf-8").splitlines()]
        record, = [row for row in records if row.get("type") == "text"]
        expected.members["m_first"].extra["text_src"] = {"by": "restore", "v": record["id"]}
        self.assertEqual(document_to_json(restored), document_to_json(expected))

    def test_cli_write_identical_content_is_read_only(self):
        same = deepcopy(self.episode.document)
        same.revision = 3
        backup = self.episode.backup_document(same, "相同")
        self.args = (*self.args[:-1], backup.name)
        before = _project_files(self.project.root)
        result, out, err = self._invoke("--write")
        self.assertEqual(result, 0, out + err)
        self.assertIn("文档内容相同", out)
        self.assertEqual(_project_files(self.project.root), before)

    def test_cli_legacy_backup_keeps_its_document_fields_and_second_restore_is_noop(self):
        self.previous.extra.pop("coordinate_playres")
        save_document(self.previous, self.backup)
        result, out, err = self._invoke("--write")
        self.assertEqual(result, 0, out + err)
        self.assertEqual(load_document(self.episode.dir / DOCUMENT_FILE).extra, self.previous.extra)
        before = _project_files(self.project.root)
        result, out, err = self._invoke("--write")
        self.assertEqual(result, 0, out + err)
        self.assertIn("文档内容相同", out)
        self.assertEqual(_project_files(self.project.root), before)

    def test_cli_guard_refuses_busy_or_unknown_project(self):
        before = _project_files(self.project.root)
        failures = (instance.ProjectBusy(self.project.root, "还原试验", {"kind": "duosub"}),
                    instance.ProjectUnknown("无法确认《还原试验》有没有在 DuoSub 里打开：查不到 DuoSub 是否在运行。"))
        for failure in failures:
            with self.subTest(failure=failure), patch.object(instance, "require_project_closed", side_effect=failure):
                result, _, err = self._invoke("--write")
                self.assertEqual(result, 2)
                self.assertEqual(err.splitlines()[-1].split("error: ", 1)[-1], str(failure))
                self.assertEqual(_project_files(self.project.root), before)
                self.assertEqual(self._invoke()[0], 0)

    def test_cli_refuses_path_or_wrong_episode(self):
        before = _project_files(self.project.root)
        self.args = (*self.args[:-1], "../" + self.backup.name)
        result, _, err = self._invoke("--write")
        self.assertEqual(result, 2)
        self.assertIn("找不到备份", err)
        self.assertEqual(_project_files(self.project.root), before)
        self.previous.episode = "S01E05"
        save_document(self.previous, self.backup)
        self.args = (*self.args[:-1], self.backup.name)
        before = _project_files(self.project.root)
        result, _, err = self._invoke("--write")
        self.assertEqual(result, 2)
        self.assertIn("集号对不上", err)
        self.assertEqual(_project_files(self.project.root), before)

    def test_cli_rejects_incomplete_or_broken_backup_before_writing(self):
        malformed = {"format": "subkit-document", "episode": "S01E04"}
        broken = document_to_json(self.previous)
        broken["groups"][0]["members"] = ["missing"]
        for data, message in ((malformed, "缺少有效的字幕组或成员"), (broken, "备份文档有错误")):
            with self.subTest(message=message):
                self.backup.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                before = _project_files(self.project.root)
                result, _, err = self._invoke("--write")
                self.assertEqual(result, 2)
                self.assertIn(message, err)
                self.assertEqual(_project_files(self.project.root), before)

    def test_cli_rechecks_after_backup_and_preserves_external_write(self):
        for changed in (DOCUMENT_FILE, EPISODE_FILE):
            with self.subTest(changed=changed):
                path = self.episode.dir / changed
                original = path.read_bytes()
                external = original + b"\n"

                def backup_then_change(episode, label):
                    backup = Episode.backup(episode, label)
                    path.write_bytes(external)
                    return backup

                with patch.object(duosub_cli._ApplyEpisode, "backup", backup_then_change):
                    result, out, err = self._invoke("--write")
                self.assertEqual(result, 2, out + err)
                self.assertIn("核对后集文件已变化", err)
                self.assertEqual(path.read_bytes(), external)
                path.write_bytes(original)

    def test_cli_save_failure_rolls_back_document_and_metadata(self):
        files = [self.episode.dir / name for name in (DOCUMENT_FILE, EPISODE_FILE)]
        originals = [path.read_bytes() for path in files]
        save = duosub_cli._ApplyEpisode.save

        def fail_after_save(episode, **options):
            save(episode, **options)
            self.assertNotEqual(files[0].read_bytes(), originals[0])
            files[1].write_bytes(b"partially written")
            raise OSError("模拟保存失败")

        with patch.object(duosub_cli._ApplyEpisode, "save", fail_after_save):
            result, out, err = self._invoke("--write")
        self.assertEqual(result, 2, out + err)
        self.assertIn("已撤回本次文件改动", out)
        self.assertIn("模拟保存失败", out)
        self.assertEqual([path.read_bytes() for path in files], originals)
        previous, = [item for item in list_backups(self.episode.dir) if item.label == "还原前"]
        self.assertEqual(previous.path.read_bytes(), originals[0])


if __name__ == "__main__":
    unittest.main()
