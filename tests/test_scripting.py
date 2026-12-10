"""The public script interface on saved projects and a real project lock."""

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from subkit import scripting
from subkit.core import instance
from subkit.core.workspace import DOCUMENT_FILE, EPISODE_FILE, Project
from subkit.model.document import Document, Group, Member, Run
from subkit.model.serialize import read_json, save_document, write_json_atomic
from subkit.proc import run


def _snapshot(root, *, directories=False):
    return {path.relative_to(root): hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
            for path in root.rglob("*") if directories or path.is_file()}


def _records(episode):
    path = episode.dir / "history.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()][1:]


class ScriptSessionTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project = Project.create(root / "脚本.DuoSub", "脚本")
        self.first = self.make_episode(1)
        self.second = self.make_episode(2)

    def make_episode(self, number):
        episode = self.project.add_episode(f"S01E{number:02}", number=number)
        member = Member("m", "g", "zh-Hant", "translation", "dialogue", 100, 1000,
                        runs=[Run("原文字句", ins="i", b=4)])
        episode.document = Document(episode.id, groups=[Group("g", "dialogue", ["m"])], members={"m": member})
        episode.save(record_coordinates=False)
        return episode

    def session(self, *, write=True, batch="校订 第 2 批"):
        return scripting.script_session(self.project.root, write=write, tool="doc_ops.py", author="校对者", batch=batch)

    def test_shared_batch_nested_reasons_and_new_members(self):
        baseline = {ep.id: (ep.dir / DOCUMENT_FILE).read_bytes() for ep in (self.first, self.second)}
        with self.session() as s:
            ep = s.open(self.first.id, jp_sep="・")
            self.assertEqual((ep.id, ep.dir, ep.sources, ep.editor.jp_sep), (self.first.id, self.first.dir, {}, "・"))
            self.assertIs(ep.document, ep.editor.doc)
            self.assertEqual(ep.editor.reading_engine_factory, ep.reading_engine)
            self.assertIs(s.open("1"), ep)
            with s.writing(reason="外层默认", reasons={"m": "外层明细"}):
                ep.editor.replace_text("m", "修改文字")
                with s.writing(reason="内层默认"):
                    second = s.open(self.second.id, reading_engine_factory=lambda: None)
                    self.assertIsNot(second.editor.reading_engine_factory, second.reading_engine)
                    second.editor.replace_text("m", "另一集")
                with s.writing(reason="新成员理由", reasons={"m": "拆开原成员"}):
                    gid = ep.document.groups[0].id
                    new_group = ep.editor.split(gid, cn_at=2)
                    new_mid, = ep.document.group(new_group).members
                ep.editor.replace_text(new_mid, "尾句")
            ep.editor.replace_text("m", "新首句")
            backups = s.save()

        self.assertEqual(backups.keys(), baseline.keys())
        for eid, path in backups.items():
            self.assertRegex(path.name, r"^document-\d{8}-\d{6}-校订 第 2 批\.json$")
            self.assertEqual(path.read_bytes(), baseline[eid])
        batch_ids = set()
        for episode, expected in (
            (self.first, [("m", "修改文字", "外层明细"), ("m", "修改", "拆开原成员"),
                          (new_mid, "文字", "新成员理由"), (new_mid, "尾句", "外层默认"), ("m", "新首句", None)]),
            (self.second, [("m", "另一集", "内层默认")]),
        ):
            records = _records(episode)
            batch, = [record for record in records if record["type"] == "batch"]
            self.assertEqual((batch["label"], batch["by"], batch["tool"], batch["author"]),
                             ("校订 第 2 批", "tool", "doc_ops.py", "校对者"))
            batch_ids.add(batch["id"])
            texts = [record for record in records if record["type"] == "text"]
            self.assertEqual([(r["member"], r["after"], r["reason"]) for r in texts], expected)
            for record in texts:
                self.assertEqual((record["batch"], record["by"], record["tool"], record["author"]),
                                 (batch["id"], "tool", "doc_ops.py", "校对者"))
        self.assertEqual(len(batch_ids), 1)
        stored = read_json(self.first.dir / DOCUMENT_FILE)
        self.assertNotIn("coordinate_playres", stored)
        self.assertEqual(stored["members"]["m"]["text_src"]["by"], "tool")

    def test_dry_run_leaves_entire_tree_unchanged(self):
        before = _snapshot(self.project.root, directories=True)
        with self.session(write=False) as s:
            ep = s.open(self.first.id)
            with s.writing(reason="只试跑"):
                self.assertTrue(ep.editor.replace_text("m", "在内存更新"))
            self.assertIsNone(ep.editor.history.recorder)
            self.assertIsNone(instance.held_project_lock(self.project.root))
            self.assertEqual(_snapshot(self.project.root, directories=True), before)
            with self.assertRaisesRegex(ValueError, "试跑会话不能保存"):
                s.save()
        self.assertEqual(_snapshot(self.project.root, directories=True), before)

    def test_round_trip_guard_only_applies_to_writes(self):
        path = self.first.dir / DOCUMENT_FILE
        data = read_json(path)
        data["members"]["m"]["start"] = -30
        write_json_atomic(path, data)
        before = path.read_bytes()
        with self.session(write=False) as s:
            self.assertEqual(s.open(self.first.id).document.members["m"].start, 0)
        with self.session() as s:
            with self.assertRaisesRegex(ValueError, f"^打开后保存会改写无关字段：{self.first.id}$"):
                s.open(self.first.id)
        self.assertEqual(path.read_bytes(), before)

    def test_no_text_change_creates_no_history_or_batch(self):
        with self.session() as s:
            s.open(self.first.id).editor.replace_text("m", "已改写")
            s.save()
        before = _snapshot(self.project.root, directories=True)
        with self.session() as s:
            self.assertFalse(s.open(self.first.id).editor.replace_text("m", "已改写"))
            self.assertEqual(s.save(), {})
        self.assertEqual(_snapshot(self.project.root, directories=True), before)

        history_path = self.first.dir / "history.jsonl"
        original_history = history_path.read_bytes()
        with self.session() as s:
            s.open(self.first.id).editor.set_member_time("m", start=110)
            s.open(self.second.id).editor.set_member_time("m", start=120)
            self.assertEqual(s.save().keys(), {self.first.id, self.second.id})
        self.assertEqual(history_path.read_bytes(), original_history)
        self.assertFalse((self.second.dir / "history.jsonl").exists())

        with self.session() as s:
            s.open(self.first.id).editor.replace_text("m", "同名的新批次")
            s.save()
        batches = [r for r in _records(self.first) if r["type"] == "batch"]
        self.assertEqual(len({r["id"] for r in batches}), 2)
        self.assertEqual([r["label"] for r in batches], ["校订 第 2 批"] * 2)

    def test_failure_after_second_document_write_restores_all_episode_files(self):
        with self.session(batch="旧批次") as s:
            s.open(self.first.id).editor.replace_text("m", "上一版")
            s.save()
        source_path = self.project.root.parent / "译文.srt"
        source_path.write_text("1\n00:00:00,100 --> 00:00:01,000\n原文字句\n\n", encoding="utf-8")
        source = self.second.add_source(source_path, lang="zh-Hant", lane="translation")
        self.second.document.members["m"].runs = [Run("原文字句", src=source.id, e=0, b=4)]
        self.second.save(record_coordinates=False)
        before = _snapshot(self.project.root)

        def fail_in_second(doc, path, **kwargs):
            save_document(doc, path, **kwargs)
            if path.parent == self.second.dir:
                self.assertEqual(read_json(path)["format_version"], 2)
                self.assertTrue((self.second.dir / "document.v1.bak.json").is_file())
                after = _snapshot(self.project.root)
                for episode in (self.first, self.second):
                    relative = (episode.dir / DOCUMENT_FILE).relative_to(self.project.root)
                    self.assertNotEqual(after[relative], before[relative])
                    self.assertEqual(_records(episode)[-1]["after"], "失败版")
                raise OSError("第二集写入后失败")

        with self.session() as s:
            first = s.open(self.first.id)
            first.editor.replace_text("m", "失败版")
            s.open(self.second.id).editor.replace_text("m", "失败版")
            with patch.object(scripting, "save_document", side_effect=fail_in_second):
                with self.assertRaisesRegex(OSError, "第二集写入后失败"):
                    s.save()
        self.assertEqual(_snapshot(self.project.root), before)
        self.assertIsNone(first.editor.history.recorder)

    def test_partial_backup_is_removed_on_failure(self):
        before = _snapshot(self.project.root)

        def fail_copy(source, target):
            target.write_bytes(source.read_bytes()[:10])
            raise OSError("备份没写完")

        with self.session() as s:
            s.open(self.first.id).editor.replace_text("m", "新句")
            with patch("subkit.core.workspace.shutil.copy2", side_effect=fail_copy):
                with self.assertRaisesRegex(OSError, "备份没写完"):
                    s.save()
        self.assertEqual(_snapshot(self.project.root), before)

    def test_changed_files_refuse_before_backups_or_saves(self):
        for filename in (DOCUMENT_FILE, EPISODE_FILE, "history.jsonl"):
            with self.subTest(filename=filename):
                path = self.second.dir / filename
                original = path.read_bytes() if path.exists() else None
                with self.session() as s:
                    s.open(self.first.id).editor.replace_text("m", "新句")
                    s.open(self.second.id).editor.replace_text("m", "新句")
                    path.write_bytes((original or b"") + b"\n")
                    expected = _snapshot(self.project.root)
                    expected.pop(Path("cache/duosub.lock"))
                    with self.assertRaisesRegex(ValueError, "核对后集文件已变化，请重新试跑"):
                        s.save()
                self.assertEqual(_snapshot(self.project.root), expected)
                if original is None:
                    path.unlink()
                else:
                    path.write_bytes(original)

    def test_real_project_lock_held_until_session_exit(self):
        env = dict(os.environ)
        env.pop("DUOSUB_PROJECT_LOCKS", None)
        code = """
import sys
from subkit.core.instance import ProjectBusy, lock_project
try:
    with lock_project(sys.argv[1], kind="duosub"):
        pass
except ProjectBusy:
    sys.exit(3)
"""

        def phase():
            result = run([sys.executable, "-c", code, self.project.root], env=env, capture_output=True,
                         encoding="utf-8", timeout=20)
            self.assertEqual(result.stderr, "")
            return result.returncode

        with self.session() as s:
            self.assertEqual(phase(), 3)
            s.open(self.first.id).editor.replace_text("m", "新句")
            s.save()
            self.assertEqual(phase(), 3)
        self.assertEqual(phase(), 0)

    def test_auto_recovery_for_selected_episode_blocks_writes_only(self):
        journal = self.second.dir / "journal"
        saved = self.second.dir / DOCUMENT_FILE
        data = read_json(saved)
        data["revision"] += 1
        autosave = journal / "autosave.json"
        write_json_atomic(autosave, data)
        mtime = saved.stat().st_mtime + 30
        os.utime(autosave, (mtime, mtime))
        with self.session() as s:
            s.open(self.first.id)
            with self.assertRaisesRegex(instance.ProjectUnknown, "有 DuoSub 没正常关闭时留下的自动保存"):
                s.open(self.second.id)
        with self.session(write=False) as s:
            self.assertNotEqual(s.open(self.second.id).document.revision, data["revision"])
