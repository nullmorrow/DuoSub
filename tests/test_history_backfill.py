"""Recover text versions from real DuoSub backups and changesets in scratch projects."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from subkit import duosub_cli
from subkit.core import instance
from subkit.core.changeset import apply_changes, changeset_backup_label, load_changeset
from subkit.core.delivery import MANIFEST_NAME
from subkit.core.editor_text import editing_text
from subkit.core.history_backfill import load_backfill_changesets, plan_backfill, write_backfill
from subkit.core.ops import Editor
from subkit.core.text_history import text_hash
from subkit.core.workspace import DOCUMENT_FILE, Project
from subkit.model.document import Document, Group, Member, Run
from subkit.model.serialize import load_document, run_to_json, save_document
from tests.test_duosub_cli import _cli, _project_files


def _local(year, month, day, hour=0, minute=0, second=0):
    return datetime(year, month, day, hour, minute, second).astimezone()


class BackfillTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.project = Project.create(self.folder / "回填.DuoSub", "回填", translation="zh-Hans")
        self.episode = self.project.add_episode("S01E01")
        self.document = self.episode.dir / DOCUMENT_FILE
        self.history = self.episode.dir / "history.jsonl"
        self.changesets = self.project.root / "改动集"
        self.changesets.mkdir()
        members = {}
        for mid, lane, lang, style, text in (
            ("cn", "translation", "zh-Hans", "CN", "原句"),
            ("ja", "original", "ja", "JP", "日本語"),
        ):
            path = self.folder / f"{lang}.srt"
            path.write_text(f"1\n00:00:01,000 --> 00:00:03,000\n{text}\n\n", encoding="utf-8")
            source = self.episode.add_source(path, lang=lang, lane=lane)
            members[mid] = Member(mid, "pair", lang, lane, "dialogue", 1000, 3000, style=style,
                                  runs=[Run(text, src=source.id, e=0, b=len(text))])
        self.episode.document = Document(self.episode.id, groups=[Group("pair", members=list(members))],
                                         members=members)
        editor = Editor(self.episode.document, self.episode.sources)
        editor.replace_editor_text("cn", "旧句{@注:说明}")
        label = "初/校"
        name = changeset_backup_label(label)
        self.oldest = self.backup(name, "20240101-000000", rename=f"document-20240101-{name}.json")
        nested = self.changesets / "nested"
        nested.mkdir()
        self.matching = nested / "10-匹配.json"
        self.write_changeset(self.matching, label=label)
        changeset = load_changeset(self.matching)
        apply_changes(editor, changeset.changes, label=changeset.label, changeset=changeset)
        self.after_tool = self.backup("手调前", "20240102-120034")
        editor.replace_editor_text("cn", "手调稿")
        self.after_manual = self.backup("另存稿", "20240103-090807", rename="另存稿.json")
        timestamp = _local(2024, 1, 3, 9, 8, 7).timestamp()
        os.utime(self.after_manual, (timestamp, timestamp))
        editor.replace_text("ja", "補足")
        self.episode.save()
        self.locations = ("--episode", "E01", "--changesets", str(self.changesets))

    def backup(self, label, stamp, *, rename=None):
        self.episode.save()
        with patch("subkit.core.workspace.time.strftime", return_value=stamp):
            path = self.episode.backup(label)
        return path if rename is None else path.rename(path.with_name(rename))

    def write_changeset(self, path, *, label="初/校", author="校对", before="旧句{@注:说明}",
                        after="统一稿{@注:说明}", episode=1):
        change = dict(id="校-1", episode=episode, group="pair", member="cn",
                      expect={"text": before}, set={"text": after}, reason="统一称呼", confidence="high")
        data = dict(format="duosub-changeset", format_version=1, label=label, author=author,
                    batch="术语初校", changes=[change])
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def plan(self):
        return plan_backfill(self.episode, load_backfill_changesets([self.changesets]))

    def raw_records(self):
        return [json.loads(line) for line in self.history.read_bytes().splitlines()]

    def invoke(self, *args, command=("history", "backfill"), code=0):
        out, err = StringIO(), StringIO()
        with patch.object(instance, "duosub_running", return_value=False), redirect_stdout(out), redirect_stderr(err):
            try:
                result = duosub_cli.main([*command, str(self.project.root), *args])
            except SystemExit as exc:
                result = exc.code
        self.assertEqual(result, code, out.getvalue() + err.getvalue())
        self.assertIsNone(instance.held_project_lock(self.project.root))
        return out.getvalue(), err.getvalue()

    def test_exact_records_and_filename_order(self):
        self.write_changeset(self.changesets / "00-错集.json", author="错集", episode="E02")
        self.write_changeset(self.changesets / "01-错文字.json", author="错文字", after="其他句")
        self.write_changeset(self.changesets / "z-也匹配.json", author="排序靠后")
        plan = self.plan()
        self.assertEqual(plan.backups, [path.name for path in (self.oldest, self.after_tool, self.after_manual)])
        self.assertEqual([(i.label, i.matched, i.unmatched) for i in plan.intervals],
                         [("变更单前-初校", 1, 0), ("手调前", 0, 1), ("另存稿", 0, 1)])
        self.assertEqual(len(plan.before_oldest), 1)
        batch, = plan.batches
        self.assertEqual({key: value for key, value in batch.items() if key != "id"}, {
            "type": "batch", "at": _local(2024, 1, 1).isoformat(), "label": "术语初校",
            "by": "tool", "tool": "改动集", "author": "校对",
            "changeset_sha": hashlib.sha256(self.matching.read_bytes()).hexdigest(), "backfilled": True,
        })
        self.assertRegex(batch["id"], r"^b_[0-9a-f]{20}$")
        oldest, = plan.before_oldest
        matched, hand, final = [interval.records[0] for interval in plan.intervals]
        cn_source = self.episode.document.members["cn"].runs[0].render_src
        for record, member, before, after, backup, date, by, op in (
            (oldest, "cn", None, "旧句", "", _local(2024, 1, 1), "unknown", "最早的备份之前，来源不详"),
            (matched, "cn", "旧句", "统一稿", self.oldest.name, _local(2024, 1, 1), "tool", "初/校"),
            (hand, "cn", "统一稿", "手调稿", self.after_tool.name, _local(2024, 1, 2, 12, 0, 34), "unknown",
             "在「手调前」这一批前后，来源不详（可能是手改或其他工具）"),
            (final, "ja", "日本語", "補足", self.after_manual.name, _local(2024, 1, 3, 9, 8, 7), "unknown",
             "在「另存稿」这一批前后，来源不详（可能是手改或其他工具）"),
        ):
            keys = ("type", "episode", "group", "member", "lane", "before", "after", "backup", "at", "by",
                    "op", "from", "backfilled")
            lane = "translation" if member == "cn" else "original"
            self.assertEqual(tuple(record[key] for key in keys),
                             ("text", "S01E01", "pair", member, lane, before, after, backup, date.isoformat(),
                              by, op, [], True))
            self.assertRegex(record["id"], r"^h_[0-9a-f]{20}$")
        self.assertEqual((matched["batch"], matched["author"], matched["tool"], matched["change"],
                          matched["reason"], matched["confidence"]),
                         (batch["id"], "校对", "改动集", "校-1", "统一称呼", "high"))
        self.assertEqual(matched["runs"], [run_to_json(run) for run in load_document(self.after_tool).members["cn"].runs])
        self.assertIsNotNone(cn_source)
        self.assertEqual(matched["src_events"], [[cn_source, 0]])
        self.assertEqual([(record["tool"], record.get("batch")) for record in (oldest, hand, final)],
                         [(None, None)] * 3)
        self.assertEqual(editing_text(load_document(self.oldest).members["cn"]), "旧句{@注:说明}")

    def test_cli_exact_dry_run_and_idempotent_write_keep_delivery_current(self):
        export = self.folder / "成品"
        self.invoke("--out", str(export), "--no-embed-fonts", command=("export",))
        before = _project_files(self.project.root)
        result = _cli("history", "backfill", str(self.project.root), *self.locations, module=False)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(result.stdout, (
            "S01E01\n"
            "  「变更单前-初校」之后：对上 1，对不上 0\n"
            "  「手调前」之后：对上 0，对不上 1\n"
            "  「另存稿」之后：对上 0，对不上 1\n"
            "  最早的备份之前：来源不详 1\n"
            "合计：对上 1，对不上 2，来源不详（最早的备份之前） 1\n"
        ))
        out, err = self.invoke(*self.locations, "--json")
        self.assertEqual(err, "")
        self.assertEqual(json.loads(out), {
            "episodes": [{"episode": "S01E01", "intervals": [
                {"label": "变更单前-初校", "matched": 1, "unmatched": 0},
                {"label": "手调前", "matched": 0, "unmatched": 1},
                {"label": "另存稿", "matched": 0, "unmatched": 1},
            ], "before_oldest": 1, "skipped_backups": []}],
            "total": {"matched": 1, "unmatched": 2, "before_oldest": 1},
            "skipped_changesets": [],
        })
        self.assertEqual(_project_files(self.project.root), before)
        out, err = self.invoke(*self.locations, "--write")
        self.assertEqual((out, err), (result.stdout + "已写入 4 条回填记录\n", ""))
        self.assertEqual(self.document.read_bytes(), before[self.document.relative_to(self.project.root).as_posix()])
        status, err = self.invoke("--manifest", str(export / MANIFEST_NAME), command=("status",))
        self.assertEqual(err, "")
        self.assertIn("# 0 集需要重新导出 · 0 集本集文件有变化", status)
        raw = self.history.read_bytes()
        self.assertNotIn(b"\r", raw)
        header, baseline, block, oldest, batch, matched, hand, final = self.raw_records()
        self.assertEqual(header, {"format": "duosub-history", "format_version": 1, "episode": "S01E01"})
        self.assertEqual(baseline["type"], "baseline")
        self.assertEqual(baseline["members"], {"cn": text_hash("手调稿"), "ja": text_hash("補足")})
        self.assertEqual({key: block[key] for key in ("type", "label", "backups", "changesets")}, {
            "type": "backfill", "label": "回填", "backups": [self.oldest.name, self.after_tool.name, self.after_manual.name],
            "changesets": [str(self.matching.relative_to(self.project.root))],
        })
        self.assertRegex(block["id"], r"^h_[0-9a-f]{20}$")
        self.assertIsNotNone(datetime.fromisoformat(block["at"]).tzinfo)
        self.assertEqual((oldest["by"], matched["by"], hand["by"], final["by"]), ("unknown", "tool", "unknown", "unknown"))
        self.assertEqual(matched["batch"], batch["id"])
        out, err = self.invoke(*self.locations, "--json", "--write")
        self.assertEqual((json.loads(out)["written"], err), (0, ""))
        self.assertEqual(self.history.read_bytes(), raw)

    def test_skips_non_documents_and_invalid_changesets(self):
        bad_backup = self.oldest.with_name("坏备份.json")
        bad_backup.write_text('{"format":"subkit-document","members":[]}', encoding="utf-8")
        other_backup = self.oldest.with_name("其他格式.json")
        other_backup.write_text('{"format":"other"}', encoding="utf-8")
        unrelated = self.changesets / "无关.json"
        unrelated.write_text('{"format":"other"}', encoding="utf-8")
        bad_changeset = self.changesets / "坏变更.json"
        bad_changeset.write_text('{"format":"duosub-changeset","format_version":-1}', encoding="utf-8")
        out, err = self.invoke(*self.locations, "--json")
        self.assertEqual(err, "")
        data = json.loads(out)
        self.assertEqual({item["path"] for item in data["episodes"][0]["skipped_backups"]},
                         {"坏备份.json", "其他格式.json"})
        self.assertEqual(data["skipped_changesets"], [
            {"path": str(bad_changeset), "reason": "变更 单 的 format_version：应为 1"},
        ])
        self.assertEqual(data["total"], {"matched": 1, "unmatched": 2, "before_oldest": 1})

    def test_live_boundary_excludes_newer_backups_and_preserves_live_writer_order(self):
        editor = Editor(self.episode.document, self.episode.sources)
        history = self.episode.text_history
        history.attach(editor)
        self.addCleanup(history.detach)
        with patch("subkit.core.text_history._now", return_value=_local(2024, 1, 4).isoformat()):
            with editor.writing(by="manual", tool="DuoSub"):
                editor.replace_text("cn", "临时")
                editor.replace_text("cn", "手调稿")
                editor.replace_text("ja", "新しい台詞")
        with patch("subkit.core.text_history._now", return_value=_local(2024, 1, 6).isoformat()):
            self.episode.save()
        self.backup("实时编辑后", "20240105-000000")
        self.backup("开始留痕后", "20240107-000000")
        plan = self.plan()
        self.assertEqual(plan.backups, [self.oldest.name, self.after_tool.name, self.after_manual.name])
        boundary, = plan.intervals[-1].records
        self.assertEqual((boundary["before"], boundary["after"], boundary["runs"], boundary["src_events"]),
                         ("日本語", "補足", None, []))
        self.assertEqual(write_backfill(self.episode, plan), 4)
        self.assertEqual(write_backfill(self.episode, plan), 0)
        self.episode.reset_text_history()
        history = self.episode.text_history
        cn = self.episode.document.members["cn"]
        self.assertEqual([record["after"] for record in history.versions("cn")],
                         ["旧句", "统一稿", "手调稿", "临时", "手调稿"])
        self.assertEqual([entry.text for entry in history.version_list(cn, self.episode.document, self.episode.sources)],
                         ["原句", "旧句", "统一稿", "手调稿", "临时", "手调稿"])
        self.assertEqual(history.state(cn), "manual")
        batch, = history.batches()           # the backfill block itself is not offered as a batch
        self.assertTrue(batch["backfilled"])
        self.assertEqual(history.text_before_batch(cn, batch["id"]), "旧句")
        self.assertFalse(history.has_unflushed)

    def test_open_session_keeps_pending_records_and_writes_only_backfill(self):
        editor = Editor(self.episode.document, self.episode.sources)
        history = self.episode.text_history
        history.attach(editor)
        self.addCleanup(history.detach)
        editor.replace_text("cn", "尚未保存")
        pending = list(history.pending)
        before = self.document.read_bytes()
        plan = self.plan()
        self.assertEqual(write_backfill(self.episode, plan), 4)
        self.assertIs(self.episode.text_history, history)
        self.assertEqual(history.pending, pending)
        self.assertNotIn(pending[0]["id"], {record.get("id") for record in self.raw_records()})
        self.assertEqual(self.document.read_bytes(), before)
        self.assertEqual([r["after"] for r in history.versions("cn")], ["旧句", "统一稿", "手调稿", "尚未保存"])

    def test_final_interval_records_new_members_separately(self):
        doc = self.episode.document
        member = doc.members.pop("ja")
        member.id = "new-ja"
        doc.members[member.id] = member
        doc.groups[0].members[1] = member.id
        doc.structure_changed()
        self.episode.save()
        plan = self.plan()
        interval = plan.intervals[-1]
        self.assertEqual((interval.matched, interval.unmatched, interval.created), (0, 0, 1))
        record, = interval.records
        self.assertEqual((record["member"], record["before"], record["after"], record["from"]),
                         ("new-ja", None, "補足", []))
        self.assertEqual(record["op"], "在「另存稿」这一批前后新增，来源不详")

    def test_cli_write_rolls_history_back_after_append_failure(self):
        for existing in (False, True):
            if existing:
                header = {"format": "duosub-history", "format_version": 1, "episode": self.episode.id}
                self.history.write_bytes((json.dumps(header) + "\n").encode("utf-8"))
            original = self.history.read_bytes() if existing else None
            document = self.document.read_bytes()

            def fail_after_append(episode, plan):
                self.assertEqual(write_backfill(episode, plan), 4)
                self.assertNotEqual(self.history.read_bytes(), original)
                raise OSError("模拟追加后失败")

            with self.subTest(existing=existing), patch.object(duosub_cli, "write_backfill", fail_after_append):
                out, err = self.invoke(*self.locations, "--write", code=2)
                self.assertEqual(out, "")
                self.assertIn("回填写入失败，已撤回本次历史文件改动 · S01E01：模拟追加后失败", err)
                self.assertEqual(self.document.read_bytes(), document)
                self.assertEqual(self.history.read_bytes() if self.history.exists() else None, original)

    def test_cli_write_rolls_back_earlier_episode_when_later_episode_fails(self):
        other = self.project.add_episode("S01E02", number=2)
        shutil.copytree(self.episode.dir / "sources", other.dir / "sources", dirs_exist_ok=True)
        other.sources = self.episode.sources
        other.document = load_document(self.document)
        other.document.episode = other.id
        other.save()
        backup = load_document(self.after_manual)
        backup.episode = other.id
        backup_dir = other.dir / "journal" / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        save_document(backup, backup_dir / "document-20240103-底稿.json")
        other_history = other.dir / self.history.name
        before = _project_files(self.project.root)

        def fail_on_second_episode(episode, plan):
            written = write_backfill(episode, plan)
            if episode.id == other.id:
                self.assertTrue(self.history.is_file())
                self.assertTrue(other_history.is_file())
                raise OSError("第二集追加失败")
            return written

        with patch.object(duosub_cli, "write_backfill", fail_on_second_episode):
            out, err = self.invoke("--changesets", str(self.changesets), "--write", code=2)
        self.assertEqual(out, "")
        self.assertIn("已撤回本次历史文件改动 · S01E02：第二集追加失败", err)
        self.assertEqual(_project_files(self.project.root), before)

    def test_cli_write_requires_closed_project(self):
        before = self.document.read_bytes()
        lock = instance.lock_project(self.project.root, kind="duosub")
        try:
            self.assertFalse(lock.released)
            result = _cli("history", "backfill", str(self.project.root), *self.locations, "--write", module=False)
            self.assertEqual((result.returncode, result.stdout), (2, ""))
            self.assertIn("正在 DuoSub 里打开", result.stderr)
            self.assertFalse(lock.released)
        finally:
            lock.release()
        self.assertFalse(self.history.exists())
        self.assertEqual(self.document.read_bytes(), before)
