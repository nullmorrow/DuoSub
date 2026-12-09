"""Season delivery through the CLI, on saved temporary projects."""

from contextlib import redirect_stdout
from io import StringIO
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from subkit.ass.document import AssDocument
from subkit.core import batch, delivery
from subkit.core.readonly import ReadOnlyEpisode, ReadOnlyProject
from subkit.core.workspace import DOCUMENT_FILE, EPISODE_FILE, PROJECT_FILE, Project
from subkit.duosub_cli import main
from subkit.model.document import Document, Group, Member, Run
from subkit.model.serialize import read_json, write_json_atomic
from tests.test_direction_fonts import _font
from tests.test_duosub_cli import _cli, _project_files


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "成品"
        self.manifest = self.out / delivery.MANIFEST_NAME
        self.project = Project.create(self.root / "工程.DuoSub", "工程")
        self.episodes = [self.project.add_episode(f"S01E{i:02d}", number=i) for i in range(1, 3)]
        for episode in self.episodes:
            member = Member("m", "g", "zh-Hant", "translation", "dialogue", 1005, 2004,
                            style="CN", runs=[Run("頭髮", ins="i", b=2)])
            episode.document = Document(episode.id, groups=[Group("g", members=["m"])], members={"m": member})
            episode.save()

    def call(self, *args):
        out = StringIO()
        with redirect_stdout(out):
            code = main(list(map(str, args)))
        *lines, summary = out.getvalue().splitlines()
        self.assertTrue(summary.startswith("# "), summary)
        return code, [json.loads(line) for line in lines], summary

    def export(self, *args, expected=0, embed=False):
        options = ["--no-embed-fonts"] if not embed else []
        code, rows, summary = self.call("export", self.project.root, "--season", "--out", self.out, *options, *args)
        self.assertEqual(code, expected, (summary, rows))
        self.assertIn("source_sha", summary)
        return rows

    def fingerprint(self):
        p = ReadOnlyProject.open(self.project.root)
        return delivery.export_inputs_sha(ReadOnlyEpisode.open(p, self.episodes[0].dir))

    def test_entrypoint_writes_compatible_manifest_and_repeats_unchanged(self):
        self.project.add_episode("S01E03", number=3)
        before = _project_files(self.project.root)
        result = _cli("export", str(self.project.root), "--out", str(self.out), "--no-embed-fonts", module=False)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        *lines, summary = result.stdout.splitlines()
        rows = [json.loads(line) for line in lines]
        self.assertEqual(len(rows), 4)
        self.assertTrue(summary.startswith("# 4 份已写入"))
        manifest = read_json(self.manifest)
        self.assertEqual(manifest["format"], "duosub-delivery-manifest")
        self.assertEqual(manifest["format_version"], 1)
        self.assertEqual(manifest["evidence"], {})
        self.assertIn("source_sha", manifest["duosub"])
        self.assertEqual(manifest["project"][PROJECT_FILE], delivery.file_sha(self.project.root / PROJECT_FILE))
        self.assertEqual(set(manifest["episodes"]), {"S01E01", "S01E02"})
        for row in rows:
            path = Path(row["path"])
            self.assertEqual(row["status"], "written")
            self.assertEqual(row["sha256"], delivery.file_sha(path))
            self.assertEqual(row["bytes"], path.stat().st_size)
            event, = AssDocument.load(path).events
            self.assertEqual((event.start, event.end), (101, 200))
            self.assertEqual(event.text, "头发" if row["direction"] == "simplified" else "頭髮")
            episode = manifest["episodes"][row["episode"]]
            export_meta = episode["ass"][path.name]
            self.assertEqual(export_meta["sync"], "identical")
            self.assertEqual(export_meta["misplaced_events"], 0)
            self.assertEqual(export_meta["events"], 1)
            self.assertEqual(export_meta["sha256"], row["sha256"])
            self.assertRegex(episode["export_inputs_sha"], r"^[a-f0-9]{64}$")
            self.assertIn(DOCUMENT_FILE, episode)
            self.assertIn(EPISODE_FILE, episode)
        stamps = {Path(row["path"]): Path(row["path"]).stat().st_mtime_ns for row in rows}
        self.assertTrue(all(row["status"] == "unchanged" for row in self.export()))
        self.assertEqual(stamps, {path: path.stat().st_mtime_ns for path in stamps})
        self.assertEqual(read_json(self.manifest), manifest)
        self.assertEqual(_project_files(self.project.root), before)

    def test_single_direction_and_video_filename_use_release_settings(self):
        self.project.data["settings"].update(
            release={"zh_both": False, "season_suffix": "custom"},
            display={"zh_script": "simplified"},
        )
        self.project.save()
        episode = self.episodes[0]
        episode.data["media"]["video"] = {"path": str(self.root / "节目 01.mkv"),
                                         "geometry": {"width": 720, "height": 480, "sample_aspect_ratio": "4:3"}}
        episode.save_meta()
        row, = self.export("--episode", "1")
        path = Path(row["path"])
        self.assertEqual(path.name, "节目 01.custom.ass")
        self.assertEqual(row["direction"], "simplified")
        self.assertEqual(AssDocument.load(path).playres, (2160, 1080))
        self.assertEqual(AssDocument.load(path).events[0].text, "头发")

    def test_non_chinese_defaults_to_one_output(self):
        self.project.data["languages"]["translation"] = "en"
        self.project.save()
        row, = self.export("--episode", "1")
        self.assertIsNone(row["direction"])
        self.assertEqual(Path(row["path"]).name, "S01E01.en.ass")

    def test_existing_untracked_file_refuses_entire_run_then_force_allows(self):
        self.out.mkdir()
        path = self.out / "S01E02.zh-Hant.ass"
        path.write_bytes(b"original")
        rows = self.export(expected=1)
        self.assertTrue(all(row["status"] == "refused" for row in rows))
        self.assertIn("未收录", next(row["message"] for row in rows if row["path"] == str(path)))
        self.assertEqual(list(self.out.iterdir()), [path])
        self.assertEqual(path.read_bytes(), b"original")
        self.export("--overwrite-modified")
        self.assertNotEqual(path.read_bytes(), b"original")

    def test_legacy_manifest_and_partial_export_keep_other_episode_baseline(self):
        self.export()
        previous = read_json(self.manifest)
        legacy = {key: deepcopy(previous[key]) for key in ("project", "episodes")}
        for entry in legacy["episodes"].values():
            entry.pop("export_inputs_sha")
        write_json_atomic(self.manifest, legacy)
        path = self.out / "S01E01.zh-Hans.ass"
        path.write_bytes(path.read_bytes() + b"\r\n; manual")
        modified = _project_files(self.out)
        self.export("--episode", "E01", expected=1)
        self.assertEqual(_project_files(self.out), modified)
        self.export("--episode", "E01", "--overwrite-modified")
        result = read_json(self.manifest)
        self.assertEqual(result["episodes"]["S01E02"], legacy["episodes"]["S01E02"])
        self.assertEqual(result["episodes"]["S01E01"], previous["episodes"]["S01E01"])

    def test_fingerprint_ignores_unrelated_project_fields_but_catches_render_inputs(self):
        baseline = self.fingerprint()
        data = self.project.root / PROJECT_FILE
        original = read_json(data)
        modified = read_json(data)
        modified["settings"]["dialogue_align"] = {"habit": {"start": 221}, "learned": [10, 30]}
        modified["settings"]["ui"] = {"window": [640, 480]}
        modified["settings"]["release"] = {"other": True}
        modified["modified_at"] = "2026-12-06T00:00:00"
        write_json_atomic(data, modified)
        self.assertEqual(self.fingerprint(), baseline)

        for change in (
            lambda p: p["settings"].update(display={"hide_final_period": True}),
            lambda p: p["template"].update(direction_fonts={"simplified": {"map": {"A": "B"}, "fallback": ["C"]}}),
            lambda p: p.update(display_replacements=[{"source": "甲", "target": "乙"}]),
            lambda p: p["settings"].update(playres=[1280, 720]),
        ):
            with self.subTest(change=change):
                candidate = json.loads(json.dumps(original))
                change(candidate)
                write_json_atomic(data, candidate)
                self.assertNotEqual(self.fingerprint(), baseline)
        write_json_atomic(data, original)
        template = self.project.template_path()
        template.write_bytes(template.read_bytes() + b"\r\n; changed")
        self.assertNotEqual(self.fingerprint(), baseline)

    def test_status_newer_uses_fingerprint_but_keeps_raw_and_ass_diagnostics(self):
        self.export()
        self.project.data["settings"]["dialogue_align"] = {"habit": {"start": 252}}
        self.project.save()
        _, rows, summary = self.call("status", self.project.root, "--manifest", self.manifest)
        self.assertTrue(all(not row["newer"] and row["shared"] == [PROJECT_FILE] for row in rows))
        self.assertIn("1 份共用文件有变化", summary)
        self.assertIn("0 集需要重新导出", summary)
        self.episodes[0].data["settings"]["display"] = {"hide_final_period": True}
        self.episodes[0].save_meta()
        code, rows, summary = self.call("status", self.project.root, "--manifest", self.manifest)
        self.assertEqual(code, 1)
        self.assertIn("1 集需要重新导出", summary)
        self.assertEqual([row["newer"] for row in rows], [True, False])

    def test_refuses_source_collision_even_with_force(self):
        self.out.mkdir()
        source = self.out / "S01E01.zh-Hans.ass"
        ass, _ = self.episodes[0].build_export(zh_direction="simplified")
        ass.save(source)
        self.episodes[1].add_source(source, lang="zh-Hans", lane="translation")
        before = source.read_bytes()
        self.export("--episode", "1", "--overwrite-modified", expected=1)
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual(list(self.out.iterdir()), [source])

    def test_invalid_targets_fail_before_publication(self):
        self.out = self.project.root / "nested"
        self.export(expected=2)
        self.assertFalse(self.out.exists())
        self.out = self.root / "成品"
        for episode in self.episodes:
            episode.data["media"]["video"] = {"path": str(self.root / "同名.mkv")}
            episode.save_meta()
        rows = self.export(expected=2)
        self.assertTrue(any("同名" in row["message"] for row in rows))
        self.assertFalse(self.out.exists())

    def test_missing_embed_tool_aborts_before_publication(self):
        with patch.dict(os.environ, {"SUBKIT_ASSFONTS": str(self.root / "missing.exe")}):
            rows = self.export(expected=2, embed=True)
        self.assertIn("--no-embed-fonts", rows[0]["message"])
        self.assertFalse(self.out.exists())

    def test_font_embedding_and_failed_second_direction(self):
        font = self.root / "stub.ttf"
        _font(font, "Delivery Stub", "头发頭髮")
        stub = self.root / "assfonts_stub.py"
        stub.write_text(
            "from pathlib import Path\nimport shutil, sys\n"
            "args = sys.argv\n"
            "if args[1] == 'fail' and 'zh-Hant' in args[args.index('-i') + 1]:\n"
            "    print('stub failed', file=sys.stderr)\n    sys.exit(7)\n"
            "shutil.copyfile(args[2], Path(args[args.index('-o') + 1]) / 'stub.ttf')\n", encoding="utf-8")
        run = batch.proc.run
        execute = sys.executable
        mode = "ok"

        def run_stub(command, **kw):
            if "-i" in command and "-s" in command and command[0] == execute:
                return run([execute, str(stub), mode, str(font), *command[1:]], **kw)
            return run(command, **kw)

        with patch.dict(os.environ, {"SUBKIT_ASSFONTS": execute}), patch.object(batch.proc, "run", side_effect=run_stub):
            rows = self.export("--episode", "1", embed=True)
            self.assertEqual(len(rows), 2)
            for row in rows:
                doc = AssDocument.load(row["path"])
                self.assertEqual(doc.raw_section("[Fonts]")[0], "fontname: stub.ttf")
                self.assertEqual(row["sync"], "identical")

            before = _project_files(self.out)
            mode = "fail"
            errors = self.export("--episode", "1", embed=True, expected=2)
            self.assertIn("stub failed", errors[0]["message"])
            self.assertEqual(_project_files(self.out), before)

    def test_reopens_project_and_reports_section_difference(self):
        build = ReadOnlyEpisode.build_export
        projects = []

        def differing(ep, **options):
            if not any(ep.project is p for p in projects):
                projects.append(ep.project)
            ass, report = build(ep, **options)
            if len(projects) > 1:
                ass.set_info("Title", "重开后不同")
            return ass, report

        with patch.object(ReadOnlyEpisode, "build_export", differing):
            rows = self.export("--episode", "1", expected=2)
        self.assertEqual(len(projects), 2)
        self.assertIn("[script info]", rows[0]["sync"])
        self.assertFalse(self.out.exists())

    def test_structure_rejects_misplaced_comment(self):
        save = AssDocument.save

        def misplace(ass, path, **kwargs):
            save(ass, path, **kwargs)
            raw = Path(path).read_bytes()
            Path(path).write_bytes(raw.replace(b"[V4+ Styles]", b"[V4+ Styles]\r\n  Comment: misplaced", 1))

        with patch.object(AssDocument, "save", misplace):
            rows = self.export("--episode", "1", expected=2)
        self.assertEqual(rows[0]["misplaced_events"], 1)
        self.assertFalse(self.out.exists())

    def test_publication_rolls_back_on_manifest_replace_failure(self):
        self.export()
        previous = _project_files(self.out)
        ep = self.episodes[0]
        ep.document.members["m"].end += 1000
        ep.save()
        replace_file = os.replace

        def replace_unless_manifest(source, target):
            if Path(target) == self.manifest:
                raise OSError("stub manifest replace failure")
            replace_file(source, target)

        with patch.object(delivery.os, "replace", side_effect=replace_unless_manifest):
            self.export("--episode", "1", expected=2)
        self.assertEqual(_project_files(self.out), previous)


if __name__ == "__main__":
    unittest.main()
