"""DuoSub CLI contracts exercised against saved temporary projects."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from subkit.core import version_info
from subkit.core.changeset import load_changeset
from subkit.core.ops import Editor
from subkit.core.workspace import Project
from subkit.model.document import Document, Group, Member, Run
from subkit.model.serialize import write_json_atomic
from subkit.proc import run
from subkit_app import APP_VERSION


ROOT = Path(__file__).resolve().parents[1]


def _cli(*args, cwd=ROOT, module=True):
    env = dict(os.environ, PYTHONIOENCODING="ascii", PYTHONDONTWRITEBYTECODE="1")
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(ROOT / "src"), env.get("PYTHONPATH"))))
    if module:
        command = ["-m", "subkit.duosub_cli"]
    else:
        command = ["-c", """
import runpy
import sys
try:
    runpy.run_module("subkit.duosub_cli", run_name="__main__")
finally:
    assert not any(name.partition(".")[0] == "PySide6" for name in sys.modules)
"""]
    return run([sys.executable, *command, *args], cwd=cwd, env=env, capture_output=True,
               encoding="utf-8", timeout=40)


def _project_files(root):
    """Bytes and directory entries outside the permitted export cache."""
    return {path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None
            for path in root.rglob("*") if path.relative_to(root).parts[0] != "cache"}


class ApplyDependencyTests(unittest.TestCase):
    def test_requires_rejects_different_or_unresolved_episodes(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Project.create(Path(folder) / "依赖.DuoSub", "依赖")
            project.add_episode("S01E01")
            project.add_episode("S01E02", number=2)
            path = Path(folder) / "变更单.json"
            entries = [dict(id="甲", episode=1, group="g1", expect={"hidden": False}, set={"hidden": True}),
                       dict(id="乙", group="g2", expect={"hidden": False}, set={"hidden": True}, requires=["甲"])]
            before = _project_files(project.root)
            for selector, message in (("E02", "必须属于同一集"), ("E09", "无法解析")):
                with self.subTest(selector=selector):
                    changes = [entries[0], dict(entries[1], episode=selector)]
                    path.write_text(json.dumps(dict(format="duosub-changeset", format_version=1,
                                                    label="依赖", changes=changes), ensure_ascii=False),
                                    encoding="utf-8")
                    result = _cli("apply", str(project.root), str(path), module=False)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("变更 乙 的 requires", result.stderr)
                    self.assertIn(message, result.stderr)
            self.assertEqual(_project_files(project.root), before)


class SuggestCLITests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.project = Project.create(self.folder / "规则.DuoSub", "规则")
        episode = self.project.add_episode("S01E01")
        lines = [("neighbour", "dialogue", 1000, 2245, "普通文本", {"end": "tool"}),
                 ("second", "alt", 2053, 3250, "茍貍茍", {"start": "adopted"})]
        members = [Member(f"m_{gid}", gid, "zh-Hant", "translation", role, start, end,
                          style="CN.Alt" if role == "alt" else "CN",
                          runs=[Run(text, ins=f"i_{gid}", b=len(text))], extra={"time_src": sources})
                   for gid, role, start, end, text, sources in lines]
        episode.document = Document(episode.id, groups=[Group(m.group, members=[m.id]) for m in members],
                                    members={m.id: m for m in members})
        episode.save()
        self.project.add_episode("S01E02", number=2)
        self.before = _project_files(self.project.root)
        self.out = self.folder / "建议.json"

    def suggest(self, *args):
        return _cli("suggest", str(self.project.root), *args, module=False)

    def test_suggest_writes_only_changes_and_apply_dry_run_accepts_dependencies(self):
        result = self.suggest("--episode", "2", "--episode", "E01", "--episode", "S01E01",
                              "--out", str(self.out), "--label", "规则复核")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr, "")
        *records, summary = result.stdout.splitlines()
        time, position, note = map(json.loads, records)
        self.assertEqual([(row["kind"], row["rule"], row["episode"]) for row in (time, position, note)],
                         [("change", "alt", "S01E01"), ("change", "alt", "S01E01"), ("info", "variant", "S01E01")])
        self.assertEqual(time["set"], {"end": 2053})
        self.assertEqual(position["requires"], [time["id"]])
        self.assertEqual(note["chars"], ["茍", "貍"])
        prefix = f"# 建议 2 条（top 0 · alt 2 · flicker 0）· 提示 1 条 · 已写入 {self.out} · DuoSub {APP_VERSION}"
        self.assertTrue(summary.startswith(prefix), summary)
        self.assertRegex(summary[len(prefix):], r"^ \(source_sha [0-9a-f]{12}\)$")
        changeset = load_changeset(self.out)
        self.assertEqual(changeset.label, "规则复核")
        self.assertEqual([(change.id, change.requires) for change in changeset.changes],
                         [(time["id"], ()), (position["id"], (time["id"],))])
        raw = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual(raw["changes"], [{k: v for k, v in row.items() if k not in ("kind", "rule")}
                                          for row in (time, position)])
        applied = _cli("apply", str(self.project.root), str(self.out), module=False)
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        self.assertIn("# 试跑通过", applied.stdout.splitlines()[-1])
        self.assertEqual(_project_files(self.project.root), self.before)

    def test_suggest_rules_flicker_writes_read_only_changeset(self):
        episode = self.project.add_episode("S01E03", number=3)
        members = [Member(f"m_{gid}", gid, "zh-Hant", "translation", "dialogue", start, end,
                          style="CN", runs=[Run("台詞", ins=f"i_{gid}", b=2)])
                   for gid, start, end in (("before", 1000, 2000), ("after", 2040, 3200))]
        episode.document = Document(episode.id, groups=[Group(m.group, members=[m.id]) for m in members],
                                    members={m.id: m for m in members})
        episode.save()
        before = _project_files(self.project.root)
        result = self.suggest("--rules", "flicker", "--episode", "3", "--out", str(self.out))
        self.assertEqual(result.returncode, 1, result.stderr)
        record, summary = result.stdout.splitlines()
        change = json.loads(record)
        self.assertEqual((change["kind"], change["rule"], change["id"], change["set"]),
                         ("change", "flicker", "flicker-S01E03-1-end", {"end": 2040}))
        self.assertIn("flicker 1", summary)
        self.assertEqual(load_changeset(self.out).changes[0].values, {"end": 2040})
        default = self.suggest("--episode", "3")
        self.assertEqual(default.returncode, 1, default.stderr)
        self.assertEqual(json.loads(default.stdout.splitlines()[0]), change)
        self.assertEqual(_project_files(self.project.root), before)

    def test_suggest_exit_codes_default_label_and_existing_output(self):
        empty = self.suggest("--episode", "E02", "--out", str(self.out))
        self.assertEqual(empty.returncode, 0, empty.stderr)
        self.assertEqual(len(empty.stdout.splitlines()), 1)
        self.assertIn("# 建议 0 条（top 0 · alt 0 · flicker 0）· 提示 0 条", empty.stdout)
        self.assertFalse(self.out.exists())

        info = self.suggest("--rules", "variant", "--out", str(self.out))
        self.assertEqual(info.returncode, 1, info.stderr)
        self.assertEqual(json.loads(info.stdout.splitlines()[0])["kind"], "info")
        self.assertFalse(self.out.exists())

        unknown = self.suggest("--rules", "unknown", "--out", str(self.out))
        self.assertEqual(unknown.returncode, 2, unknown.stderr)
        self.assertIn("未知建议规则：unknown", unknown.stderr)
        self.assertFalse(self.out.exists())

        changes = self.suggest("--rules", "alt", "--out", str(self.out))
        self.assertEqual(changes.returncode, 1, changes.stderr)
        self.assertRegex(load_changeset(self.out).label, r"^规则建议-\d{8}-\d{6}$")
        saved = self.out.read_bytes()
        exists = self.suggest("--episode", "E02", "--out", str(self.out))
        self.assertEqual(exists.returncode, 2, exists.stderr)
        self.assertEqual(exists.stdout, "")
        self.assertIn("输出文件已存在", exists.stderr)
        self.assertEqual(self.out.read_bytes(), saved)
        self.assertEqual(_project_files(self.project.root), self.before)


class VersionTests(unittest.TestCase):
    def test_version_is_one_utf8_json_line_without_qt_and_uses_source_checkout(self):
        with tempfile.TemporaryDirectory() as folder:
            result = _cli("version", cwd=folder, module=False)
            human = _cli("version", "--human", cwd=folder)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        info = json.loads(result.stdout)
        self.assertEqual(set(info), {"app", "commit", "dirty", "source_sha"})
        self.assertEqual(info["app"], APP_VERSION)
        self.assertRegex(info["source_sha"], r"^[0-9a-f]{12}$")
        if (ROOT / ".git").exists():
            git = ["git", "--no-optional-locks", "-C", str(ROOT)]
            for key, command in (("commit", ["rev-parse", "--short", "HEAD"]),
                                 ("dirty", ["status", "--porcelain", "--untracked-files=no"])):
                actual = run([*git, *command], capture_output=True, encoding="utf-8", timeout=10)
                if actual.returncode == 0:
                    output = actual.stdout.strip()
                    self.assertEqual(info[key], bool(output) if key == "dirty" else output)
        self.assertEqual(human.returncode, 0, human.stderr)
        self.assertIn(f"源码指纹 {info['source_sha']}", human.stdout)

    def test_source_sha_tracks_paths_and_exact_bytes_without_git(self):
        with tempfile.TemporaryDirectory() as folder:
            src = Path(folder) / "src"
            module_path = src / "subkit" / "core" / "version_info.py"
            module_path.parent.mkdir(parents=True)
            (src / "z.py").write_bytes(b"x = 1\r\n")
            (src / "a.py").write_bytes(b"x = 2\n")
            (src / "ignored.txt").write_bytes(b"ignored")
            (src / "folder.py").mkdir()
            with patch.object(version_info, "__file__", str(module_path)):
                info = version_info.version_info()
                self.assertEqual(info["source_sha"],
                                 hashlib.sha256(b"a.py\0x = 2\n\0z.py\0x = 1\r\n\0").hexdigest()[:12])
                self.assertIsNone(info["commit"])
                self.assertIsNone(info["dirty"])
                (src / "z.py").rename(src / "m.py")
                self.assertNotEqual(version_info.version_info()["source_sha"], info["source_sha"])


class QueryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.project = Project.create(self.folder / "查询测试.DuoSub", "查询测试", translation="zh-Hans")
        self.project.data["settings"]["display"] = {"zh_script": "traditional"}
        self.episode = self.project.add_episode("S01E04", number=4)
        earlier = self.project.add_episode("S01E002", number=2)
        self.project.add_episode("S01E03", number=3)  # an episode without a document
        self.raw = [r"{\i1}字句只在原文提及共同", "後半"]
        path = self.folder / "原声.ass"
        path.write_text(
            "[Script Info]\nPlayResX: 1920\nPlayResY: 1080\n[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            f"Dialogue: 0,0:01:31.82,0:01:33.00,JP,,0,0,0,Banner;10;0,{self.raw[0]}\n"
            f"Dialogue: 0,0:01:31.82,0:01:33.00,JP,,0,0,0,,{self.raw[1]}\n",
            encoding="utf-8",
        )
        source = self.episode.add_source(path, lang="ja", lane="original")
        tag = r"{\i1}"
        japanese = Member(
            "m_ja", "g_pair", "ja", "original", "dialogue", 91815, 93000,
            layer=2, style="JP", effect="Banner;10;0", overrides={"pos": [100, 200]},
            runs=[Run(tag, "tag", src=source.id, e=0, b=len(tag)),
                  Run("字", src=source.id, e=0, a=len(tag), b=len(tag) + 1),
                  Run("句", src=source.id, e=0, a=len(tag) + 1, b=len(tag) + 2),
                  Run("後半", src=source.id, e=1, b=2)],
            extra={"source_tags_off": True, "time_manual": True, "time_src": {"start": "tool"}},
        )
        chinese = Member("m_cn", "g_pair", "zh-Hans", "translation", "dialogue", 91820, 92995,
                         style="CN", runs=[Run("头发开发", ins="i_cn", b=4)], extra={"time_manual": True})
        overlap = Member("m_overlap", "g_overlap", "ja", "original", "dialogue", 91820, 93000,
                         style="JP", runs=[Run("共同另一组", ins="i_overlap", b=5)],
                         extra={"time_src": {"start": "adopted", "end": "autotime"}})
        boundary = Member("m_boundary", "g_boundary", "ja", "original", "dialogue", 93000, 94995,
                          style="JP", runs=[Run("下一组", ins="i_next", b=3)])
        self.save_episode(self.episode, [
            Group("g_pair", state="confirmed", members=["m_ja", "m_cn"]),
            Group("g_overlap", members=["m_overlap"]),
            Group("g_boundary", members=["m_boundary"], flags=["hidden"]),
        ], japanese, chinese, overlap, boundary)
        editor = Editor(self.episode.document, self.episode.sources)
        editor.hide_range("m_ja", 0, 1)
        editor.set_overrides({"m_ja": {"pos": [100, 200]}}, manual=True)
        self.episode.save()

        other = Member("m_early", "g_early", "ja", "original", "dialogue", 100, 200, style="JP",
                       runs=[Run("共同先出现", ins="i_early", b=5)])
        self.save_episode(earlier, [Group("g_early", members=[other.id])], other)

    @staticmethod
    def save_episode(episode, groups, *members):
        episode.document = Document(episode.id, groups=groups, members={member.id: member for member in members})
        episode.save()

    def query(self, *args, module=True):
        return _cli("query", str(self.project.root), *args, module=module)

    def records(self, *args, module=True):
        result = self.query(*args, module=module)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        *lines, summary = result.stdout.splitlines()
        self.assertRegex(summary, rf"^# .+ · DuoSub {APP_VERSION.replace('.', '[.]')} \(source_sha [0-9a-f]{{12}}\)$")
        return [json.loads(line) for line in lines], summary

    def test_group_and_member_locators_include_the_whole_group(self):
        groups, summary = self.records("--group", "g_pair", "--no-export")
        by_member, _ = self.records("--member", "m_cn", "--no-export")
        self.assertEqual(groups, by_member)
        self.assertIn("1 group · S01E04 row 1", summary)
        self.assertEqual(len(groups), 1)
        record = groups[0]
        self.assertEqual(set(record), {"episode", "row", "group", "kind", "state", "start", "end", "time_text", "members"})
        self.assertEqual((record["episode"], record["row"], record["group"], record["kind"], record["state"]),
                         ("S01E04", 1, "g_pair", "dialogue", "confirmed"))
        self.assertEqual((record["start"], record["end"], record["time_text"]),
                         (91815, 93000, "0:01:31.82–0:01:33.00"))
        japanese, chinese = record["members"]
        self.assertEqual(japanese, {
            "id": "m_ja", "lane": "original", "lang": "ja", "role": "dialogue", "style": "JP",
            "layer": 2, "start": 91815, "end": 93000, "time_src": {"start": "tool", "end": None},
            "text": "句後半", "source": self.raw, "effect": "Banner;10;0", "effect_from_source": True,
            "overrides": {"pos": [100, 200]}, "pos_src": "manual", "source_tags_off": True, "hidden": 1,
            "text_src": None, "versions": None, "writer": {"state": None, "label": None},
        })
        self.assertIsNone(chinese["pos_src"])
        self.assertEqual(chinese["time_src"], {"start": "manual", "end": "manual"})
        self.assertEqual((chinese["text"], chinese["source"], chinese["hidden"]), ("头发开发", None, 0))

    def test_row_accepts_all_episode_forms_and_group_cross_check(self):
        for episode in ("S01E04", "E04", "4", "S01E004"):
            with self.subTest(episode=episode):
                records, _ = self.records("--episode", episode, "--row", "2", "--no-export")
                self.assertEqual(records[0]["group"], "g_overlap")
                self.assertEqual(records[0]["members"][0]["time_src"], {"start": "adopted", "end": "autotime"})
        records, _ = self.records("--episode", "4", "--row", "1", "--group", "g_pair", "--no-export")
        self.assertEqual(records[0]["group"], "g_pair")
        for row, gid in (("2", "g_pair"), ("90", "g_pair"), ("1", "unknown")):
            with self.subTest(row=row, gid=gid):
                result = self.query("--episode", "4", "--row", row, "--group", gid)
                self.assertEqual((result.returncode, result.stdout), (2, ""))
                self.assertIn("行号和组 ID 对不上", result.stderr)

    def test_time_uses_exact_milliseconds_and_includes_only_the_start(self):
        for time, expected in (("91815", [1]), ("1:31.82", [1, 2]), ("0:01:31.82", [1, 2]),
                               ("92999", [1, 2]), ("93000", [3])):
            with self.subTest(time=time):
                records, _ = self.records("--episode", "4", "--time", time, "--no-export")
                self.assertEqual([record["row"] for record in records], expected)
        records, _ = self.records("--episode", "4", "--row", "3")
        self.assertEqual(records[0]["members"][0]["time_src"], {"start": None, "end": None})
        self.assertEqual(records[0]["time_text"], "0:01:33.00–0:01:35.00")
        self.assertEqual(records[0]["export"], [])

    def test_text_search_checks_editor_and_raw_sources_in_episode_order(self):
        records, summary = self.records("--text", "共同", "--no-export")
        self.assertEqual([(record["episode"], record["row"]) for record in records],
                         [("S01E002", 1), ("S01E04", 1), ("S01E04", 2)])
        self.assertIn("3 groups", summary)
        limited, _ = self.records("--text", "共同", "--limit", "2", "--no-export")
        self.assertEqual(limited, records[:2])
        scoped, _ = self.records("--episode", "4", "--text", "共同", "--no-export")
        self.assertEqual(scoped, records[1:])

    def test_single_source_and_fully_replaced_text_keep_the_raw_event(self):
        member = self.episode.document.members["m_overlap"]
        member.runs = [Run("新版字幕", ins="i_edited", b=4, render_src="o1", render_e=0)]
        self.episode.save()
        records, _ = self.records("--text", "只在原文", "--no-export")
        self.assertEqual([record["group"] for record in records], ["g_pair", "g_overlap"])
        self.assertEqual(records[1]["members"][0]["source"], self.raw[0])
        self.assertEqual(records[1]["members"][0]["text"], "新版字幕")

    def test_text_default_limit_is_twenty(self):
        groups, members = [], []
        for index in range(22):
            gid, mid = f"g_{index}", f"m_{index}"
            groups.append(Group(gid, members=[mid]))
            members.append(Member(mid, gid, "ja", "original", "dialogue", 100, 200,
                                  runs=[Run("查找上限", ins=f"i_{index}", b=4)]))
        self.save_episode(self.episode, groups, *members)
        records, _ = self.records("--text", "查找上限", "--no-export")
        self.assertEqual([record["row"] for record in records], list(range(1, 21)))

    def test_export_uses_project_direction_overrides_and_event_owners_without_qt(self):
        records, _ = self.records("--group", "g_pair", module=False)
        expected, report = self.episode.build_export()
        expected_lines = [event.to_line(expected.event_format)
                          for event, owner in zip(expected.events, report.owners, strict=True)
                          if owner["group"] == "g_pair"]
        self.assertEqual(records[0]["export"], expected_lines)
        self.assertEqual(len(expected_lines), 2)
        self.assertIn("頭髮開發", "\n".join(expected_lines))
        self.assertIn(",0:01:31.82,0:01:33.00,", expected_lines[0])
        for direction, text in (("simplified", "头发开发"), ("traditional", "頭髮開發")):
            with self.subTest(direction=direction):
                forced, _ = self.records("--group", "g_pair", "--direction", direction)
                self.assertIn(text, "\n".join(forced[0]["export"]))
        self.project.template_path().unlink()
        without_export, _ = self.records("--group", "g_pair", "--no-export")
        self.assertNotIn("export", without_export[0])

    def test_human_output_works_for_both_id_and_text_locators(self):
        for args in (("--group", "g_pair"), ("--text", "只在原文")):
            with self.subTest(args=args):
                result = self.query(*args, "--human", "--no-export")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("S01E04 第 1 行", result.stdout)
                self.assertIn('编辑文字 "句後半"', result.stdout)
                self.assertIn('位置来源 "manual"', result.stdout)
                self.assertIn("位置来源 null", result.stdout)
                self.assertTrue(result.stdout.splitlines()[-1].startswith("# 1 group"))

    def test_input_errors_are_exit_two_without_partial_results(self):
        for args in ((), ("--row", "1"), ("--time", "0:00:01.00"), ("--group", "missing"),
                     ("--member", "missing"), ("--text", "不存在匹配"), ("--episode", "3", "--row", "1"),
                     ("--text", ""), ("--episode", "bogus", "--group", "g_pair"),
                     ("--episode", "4", "--time", "1:68.00"), ("--episode", "4", "--time", "95000"),
                     ("--group", "g_pair", "--limit", "0"), ("--group", "g_pair", "--member", "m_cn"),
                     ("--text", "共同", "--row", "1", "--episode", "4"),
                     ("--group", "g_pair", "--direction", "bogus")):
            with self.subTest(args=args):
                result = self.query(*args)
                self.assertEqual((result.returncode, result.stdout), (2, ""))
                self.assertTrue(result.stderr)
        result = _cli("query", str(self.folder / "missing.DuoSub"), "--row", "1", "--episode", "4")
        self.assertEqual((result.returncode, result.stdout), (2, ""))

    def test_query_does_not_change_project_or_journal_bytes(self):
        journal = self.episode.dir / "journal"
        (journal / "backups").mkdir(parents=True)
        (journal / "backups" / "document-initial.json").write_bytes(b'{"keep": true}\r\n')
        (journal / "autosave.json").write_bytes(b'{"keep": "autosave"}\r\n')
        characters = self.project.root / "dict" / "characters.json"
        write_json_atomic(characters, {"format": "subkit-characters", "format_version": 1, "characters": []})

        # A tiny real video exercises ffprobe geometry and subsequent coordinate migration.
        video = self.folder / "anamorphic.y4m"
        video.write_bytes(b"YUV4MPEG2 W4 H2 F25:1 Ip A1:1 C420jpeg\nFRAME\n" + b"\x10" * 8 + b"\x80" * 4)
        self.episode.data["media"]["video"] = {"path": video.as_posix()}
        self.episode.save_meta()
        before = _project_files(self.project.root)
        for options in (("--no-export",), (), ("--direction", "simplified")):
            with self.subTest(options=options):
                records, _ = self.records("--group", "g_pair", *options)
                self.assertEqual(_project_files(self.project.root), before)
                self.assertEqual(records[0]["members"][0]["overrides"], {"pos": [100, 200]})
                if "export" in records[0]:
                    self.assertIn(r"\pos(112.5,200)", "\n".join(records[0]["export"]))
        mismatch = self.query("--episode", "4", "--row", "2", "--group", "g_pair")
        self.assertEqual(mismatch.returncode, 2)
        self.assertEqual(_project_files(self.project.root), before)


class StatusTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.project = Project.create(self.folder / "状态检查.DuoSub", "状态检查")
        self.episodes = [self.project.add_episode(eid, number=number)
                         for eid, number in (("S01E04", 4), ("S01E02", 2))]
        for episode in self.episodes:
            episode.document = Document(episode.id)
            episode.save()
        # The project index, rather than a path inferred from the ID, locates the files.
        relocated = self.project.root / "episodes" / "另一个目录"
        self.episodes[0].dir.rename(relocated)
        self.episodes[0].dir = relocated
        self.project.data["episodes"][0]["path"] = relocated.relative_to(self.project.root).as_posix()
        self.project.save()

        self.delivery = self.folder / "成品"
        self.delivery.mkdir()
        self.manifest_path = self.delivery / "成品清单.json"
        self.template = self.project.data["template"]["path"]
        self.extra_template = "templates/备用.ass"
        (self.project.root / self.extra_template).write_bytes(b"extra template")
        self.ass_paths = ["繁中＋日文/第04集.ass", "简中＋日文/第04集.ass", "繁中＋日文/第02集.ass"]
        for relative in self.ass_paths:
            path = self.delivery / relative
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"[Script Info]\r\n; delivered text\r\n")
        self.manifest = {
            "project": {
                "subkit-project.json": self.digest(self.project.root / "subkit-project.json"),
                "templates": {relative: self.digest(self.project.root / relative)
                              for relative in (self.template, self.extra_template)},
                "extra": {"unused": True},
            },
            # The manifest order differs from the project index.
            "episodes": {
                episode.id: {
                    "document.json": self.digest(episode.dir / "document.json"),
                    "episode.json": self.digest(episode.dir / "episode.json"),
                    "ass": {
                        relative: {"bytes": (self.delivery / relative).stat().st_size,
                                   "sha256": self.digest(self.delivery / relative), "sync": "identical", "events": 7}
                        for relative in ass
                    },
                    "extra": "ignored",
                }
                for episode, ass in ((self.episodes[1], self.ass_paths[2:]),
                                     (self.episodes[0], self.ass_paths[:2]))
            },
            "evidence": {"sync": "not-needed.json"},
        }
        self.save_manifest()

    @staticmethod
    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def save_manifest(self):
        self.manifest_path.write_text(json.dumps(self.manifest, ensure_ascii=False), encoding="utf-8")

    def status(self, *args, project=None, manifest=None, module=True):
        # Capture both trees, including the manifest, journal and any export cache.
        before = _project_files(self.folder)
        result = _cli("status", str(project or self.project.root), "--manifest",
                      str(manifest or self.manifest_path), *args, module=module)
        self.assertEqual(_project_files(self.folder), before)
        return result

    def records(self, expected_code, **options):
        result = self.status(**options)
        self.assertEqual(result.returncode, expected_code, result.stderr)
        self.assertEqual(result.stderr, "")
        *lines, summary = result.stdout.splitlines()
        self.assertRegex(summary, rf"^# .+ · DuoSub {APP_VERSION.replace('.', '[.]')} \(source_sha [0-9a-f]{{12}}\)$")
        return [json.loads(line) for line in lines], summary

    def test_unchanged_files_use_project_order_and_manifest_relative_paths(self):
        records, summary = self.records(0, module=False)
        self.assertEqual(records, [
            {"episode": "S01E04", "project": "same", "shared": [],
             "ass": dict.fromkeys(self.ass_paths[:2], "same"), "newer": False},
            {"episode": "S01E02", "project": "same", "shared": [],
             "ass": dict.fromkeys(self.ass_paths[2:], "same"), "newer": False},
        ])
        self.assertIn("0 集本集文件有变化", summary)
        self.assertIn("0 份成品不一致", summary)
        human = self.status("--human")
        self.assertEqual(human.returncode, 0, human.stderr)
        self.assertIn("S01E04 · 工程相同", human.stdout)
        self.assertIn(f"成品相同 · {self.ass_paths[0]}", human.stdout)
        self.assertEqual(human.stdout.splitlines()[-1], summary)

    def test_document_change_and_missing_episode_metadata_are_reported(self):
        doc = self.episodes[0].dir / "document.json"
        doc.write_bytes(doc.read_bytes() + b"\r\n")
        (self.episodes[1].dir / "episode.json").unlink()
        records, summary = self.records(1)
        self.assertEqual([record["project"] for record in records], ["changed", "missing"])
        self.assertEqual([record["newer"] for record in records], [True, True])
        self.assertIn("2 集需要重新导出 · 2 集本集文件有变化", summary)
        self.assertIn("0 份成品不一致", summary)

    def test_ass_changes_and_missing_files_do_not_make_project_newer(self):
        path = self.delivery / self.ass_paths[0]
        original = path.read_bytes()
        path.write_bytes(original.replace(b"delivered", b"corrected"))
        self.assertEqual(path.stat().st_size, len(original))
        (self.delivery / self.ass_paths[1]).unlink()
        records, summary = self.records(1)
        self.assertEqual(records[0]["ass"], dict(zip(self.ass_paths[:2], ("changed", "missing"))))
        self.assertEqual(records[1]["ass"], {self.ass_paths[2]: "same"})
        self.assertTrue(all(not record["newer"] for record in records))
        self.assertIn("0 集需要重新导出 · 0 集本集文件有变化", summary)
        self.assertIn("2 份成品不一致", summary)

    def test_changed_and_missing_shared_files_make_every_episode_newer(self):
        self.project.data["name"] = "已改名"
        self.project.save()
        (self.project.root / self.template).unlink()
        (self.project.root / self.extra_template).write_bytes(b"modified template")
        records, summary = self.records(1)
        for record in records:
            self.assertEqual(record["project"], "same")
            self.assertEqual(record["shared"], ["subkit-project.json", self.template, self.extra_template])
            self.assertIs(record["newer"], True)
        self.assertIn("0 集本集文件有变化", summary)
        self.assertIn("3 份共用文件有变化", summary)
        self.assertIn("2 集需要重新导出", summary)

    def test_new_episode_and_ass_from_removed_episode(self):
        self.project.data["episodes"].pop()
        self.project.add_episode("S01E03", number=3)
        (self.delivery / self.ass_paths[2]).unlink()
        records, summary = self.records(1)
        self.assertEqual([record["episode"] for record in records], ["S01E04", "S01E03"])
        self.assertEqual(records[1], {"episode": "S01E03", "project": "not_in_manifest",
                                      "shared": ["subkit-project.json"], "ass": {}, "newer": True})
        self.assertIn("1 份成品不一致", summary)

    def test_input_errors_exit_two_without_results(self):
        bad_json = self.delivery / "坏清单.json"
        bad_json.write_text("{", encoding="utf-8")
        bad_shape = self.delivery / "坏格式.json"
        bad_shape.write_text('{"project":[],"episodes":{}}', encoding="utf-8")
        non_project = self.folder / "不是工程"
        non_project.mkdir()
        project_file = non_project / "subkit-project.json"
        project_file.write_text('{"format":"other"}', encoding="utf-8")
        for options in ({"manifest": self.delivery / "找不到.json"}, {"manifest": bad_json},
                        {"manifest": bad_shape}, {"project": self.folder / "missing"},
                        {"project": non_project}):
            with self.subTest(options=options):
                result = self.status(**options)
                self.assertEqual((result.returncode, result.stdout), (2, ""))
                self.assertIn("error:", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
        project_file.write_text("{", encoding="utf-8")
        result = self.status(project=non_project)
        self.assertEqual((result.returncode, result.stdout), (2, ""))

    def test_manual_links_cli_chapter_and_uses_human_flag(self):
        manual = (ROOT / "docs/manual/index.html").read_text(encoding="utf-8")
        toc = manual.split('<ol id="toc">', 1)[1].split("</ol>", 1)[0]
        self.assertIn('href="#cli"', toc)
        chapter = '<h2 id="cli">命令行（给 AI 和脚本用）</h2>'
        self.assertLess(manual.index("批量处理一季（私有功能）</h2>"), manual.index(chapter))
        self.assertLess(manual.index(chapter), manual.index('<section id="dialogue-align">'))
        body = manual.split(chapter, 1)[1].split("</section>", 1)[0]
        self.assertIn("<code>--human</code>", body)
        self.assertIn("<code>status 工程 --manifest 成品清单.json</code>", body)


if __name__ == "__main__":
    unittest.main()
