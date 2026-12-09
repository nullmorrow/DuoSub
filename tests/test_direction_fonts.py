"""Direction-specific ASS export and guarded project settings."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from subkit.ass import AssDocument, Event
from subkit.core import direction_fonts, fontcheck, instance
from subkit.core.render_check import check_episode
from subkit.core.workspace import PROJECT_FILE, Project
from subkit.duosub_cli import main
from subkit.model.document import Document, Group, Member, Run
from subkit.model.serialize import document_to_json, read_json
from subkit.templates import FONT_SETS, PALETTES, build_styles, scheme_dict
from tests.test_duosub_cli import _cli


OLD = FONT_SETS[0].cn_hant
STYLES = build_styles(FONT_SETS[0], PALETTES[0], translation_lang="zh-Hant")


def _font(path, family, characters):
    from fontTools.fontBuilder import FontBuilder
    from fontTools.pens.ttGlyphPen import TTGlyphPen

    glyphs = {}
    cmap = {ord(char): f"uni{ord(char):04X}" for char in characters}
    order = [".notdef", *dict.fromkeys(cmap.values())]
    for name in order:
        pen = TTGlyphPen(None)
        pen.moveTo((50, 0))
        pen.lineTo((450, 0))
        pen.lineTo((400, 600))
        pen.closePath()
        glyphs[name] = pen.glyph()
    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder(order)
    builder.setupCharacterMap(cmap)
    builder.setupGlyf(glyphs)
    builder.setupHorizontalMetrics({name: (500, 50) for name in order})
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({"familyName": family, "styleName": "Regular", "uniqueFontIdentifier": family,
                            "fullName": f"{family} Regular", "psName": f"{family}-Regular"})
    builder.setupOS2()
    builder.setupPost()
    builder.save(path)


def _call(*args):
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(["fonts", *map(str, args)])
        except SystemExit as exc:
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


class DirectionFontExportTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        library = self.root / "fonts.json"
        library.write_text("[]", encoding="utf-8")
        for context in (patch.object(fontcheck, "DEFAULT_FONT_LIBRARY", library),
                        patch.object(fontcheck, "installed_font_files", return_value={})):
            context.start()
            self.addCleanup(context.stop)
        self.library = library
        self.ass = AssDocument.parse(STYLES)
        self.setting = {"map": {f" {OLD.lower()} ": "Compact"}, "fallback": ["First", "Second"]}

    def event(self, text, style="CN", kind="Dialogue"):
        self.ass.events.append(Event(start=100, end=200, style=style, text=text, kind=kind))

    def fonts(self):
        try:
            from fontTools import fontBuilder
        except ImportError:
            self.skipTest("缺少 fontTools")
        fonts = {"Compact": "Ax?？", "First": "界?", "Second": "界語?"}
        for name, chars in fonts.items():
            _font(self.root / (name + ".ttf"), name, chars)
        self.library.write_text(json.dumps([{"path": name + ".ttf", "families": [name]} for name in fonts]),
                                encoding="utf-8")

    def test_styles_tags_and_comment_preserve_unregistered_fonts(self):
        self.event(r"{note\fn  Noto Sans CJK TC Black  \i1}A{\fnUser Font}B", "JP")
        self.event(r"{\fnNoto Sans CJK TC Black}A", kind="Comment")
        result = direction_fonts.apply_font_swap(self.ass, self.setting, self.root)
        self.assertEqual(self.ass.style("CN").fontname, "Compact")
        self.assertEqual(self.ass.style("JP").fontname, FONT_SETS[0].jp)
        self.assertEqual(self.ass.events[0].text, r"{note\fnCompact\i1}A{\fnUser Font}B")
        self.assertEqual(self.ass.events[1].text, r"{\fnCompact}A")
        self.assertEqual(result["tags"], 2)
        self.assertIn("找不到字体文件", result["missing_fonts"]["Compact"])

    def test_character_order_uncovered_characters_and_restoring_font(self):
        self.fonts()
        self.event(r"A界語茍貍?？\N\n\h{\fnCompact}界{\fn0}界")
        result = direction_fonts.apply_font_swap(self.ass, self.setting, self.root)
        first, second = r"{\fnFirst}界{\fnCompact}", r"{\fnSecond}語{\fnCompact}"
        self.assertEqual(self.ass.events[0].text, "A"+first+second+r"茍貍?？\N\n\h{\fnCompact}界{\fn0}"+first)
        self.assertEqual(result["fallback_count"], 3)
        self.assertEqual(result["fallback_chars"], {"First": "界", "Second": "語"})
        self.assertEqual(result["missing_glyphs"], {0: {"Compact": "茍貍"}})

    def test_named_reset_font_reset_transform_and_drawing(self):
        self.fonts()
        self.event(r"界{\rCN\fnUser Font}界{\fn0}界{\fnUser Font\fn}界"
                   r"{\p1}m 0 0{\rCN} l 1 1{\p0}界{\r}界{\t(0,100,\fnNoto Sans CJK TC Black)}界", "JP")
        result = direction_fonts.apply_font_swap(self.ass, self.setting, self.root)
        first = r"{\fnFirst}界{\fnCompact}"
        self.assertEqual(self.ass.events[0].text,
                         r"界{\rCN\fnUser Font}界{\fn0}"+first+r"{\fnUser Font\fn}"+first
                         +r"{\p1}m 0 0{\rCN} l 1 1{\p0}"+first+r"{\r}界{\t(0,100,\fnCompact)}"+first)
        self.assertEqual(result["fallback_count"], 4)

    def test_ttc_matches_family_fullname_and_postscript_and_uses_configured_directory(self):
        self.fonts()
        from fontTools.ttLib import TTCollection, TTFont

        with TTFont(self.root / "First.ttf") as first, TTFont(self.root / "Compact.ttf") as compact:
            with TTCollection() as collection:
                collection.fonts = [first, compact]
                collection.save(self.root / "faces.ttc")
        (self.root / "First.ttf").unlink()
        (self.root / "Compact.ttf").unlink()
        (self.root / "Second.ttf").unlink()
        self.library.write_text("[]", encoding="utf-8")
        (self.root / "subproj.toml").write_text('[tools]\nfonts_dirs = ["."]\n', encoding="utf-8")
        self.event("A界", "CN")
        result = direction_fonts.apply_font_swap(
            self.ass, {"map": {OLD: "Compact-Regular"}, "fallback": ["First Regular"]}, self.root)
        self.assertEqual(self.ass.events[0].text, r"A{\fnFirst Regular}界{\fnCompact-Regular}")
        self.assertEqual(result["missing_fonts"], {})

    def test_no_fonttools_swaps_without_wrapping(self):
        self.event("茍")
        with patch.dict("sys.modules", {"fontTools.ttLib": None}):
            result = direction_fonts.apply_font_swap(self.ass, self.setting, self.root)
        self.assertEqual(self.ass.style("CN").fontname, "Compact")
        self.assertEqual(self.ass.events[0].text, "茍")
        self.assertIn("fontTools", result["missing_fonts"]["Compact"])

    def test_episode_export_owners_member_override_and_render_gap(self):
        self.fonts()
        project = Project.create(self.root / "Test.DuoSub", "Test", template_text=STYLES)
        episode = project.add_episode("S01E01", number=1)
        a = Member("m1", "g", "zh-Hant", "translation", "dialogue", 1000, 2000, style="CN",
                   runs=[Run("A界茍貍")], overrides={"fn": OLD})
        b = Member("m2", "g", "ja", "original", "dialogue", 1000, 2000, style="JP", runs=[Run("界")],
                   overrides={"fn": "User Font"})
        episode.document = Document(episode=episode.id, groups=[Group("g", members=["m1", "m2"])],
                                    members={m.id: m for m in (a, b)})
        old_document = document_to_json(episode.document)
        baseline, old_report = episode.build_export(zh_direction="simplified")
        with patch.object(fontcheck, "check_fonts", return_value=fontcheck.FontCheck(ran=True)):
            self.assertEqual(check_episode(episode, kinds=("missing_glyph",)), [])
        template = project.data["template"]
        for config in ({}, {"simplified": {"map": {}, "fallback": ["First"]}}):
            template["direction_fonts"] = config
            self.assertEqual(episode.build_export(zh_direction="simplified")[0].serialize(), baseline.serialize())
        template["direction_fonts"] = {"simplified": self.setting}
        before_traditional = episode.build_export(zh_direction="traditional")[0].serialize()
        swapped, report = episode.build_export(zh_direction="simplified")
        self.assertEqual(report.owners, old_report.owners)
        self.assertEqual(len(swapped.events), len(report.owners))
        events = {owner["member"]: event.text for owner, event in zip(report.owners, swapped.events, strict=True)}
        self.assertEqual(events["m1"], r"{\fnCompact}A{\fnFirst}界{\fnCompact}茍貍")
        self.assertEqual(events["m2"], r"{\fnUser Font}界")
        self.assertEqual(report.font_swap["tags"], 1)
        with patch.object(fontcheck, "check_fonts", return_value=fontcheck.FontCheck(ran=True)):
            issues = check_episode(episode, kinds=("missing_glyph",))
        self.assertEqual([(i.direction, i.group, i.member, i.severity, i.detail) for i in issues],
                         [("simplified", "g", "m1", "error", {"gaps": {"Compact": "茍貍"}}),
                          ("simplified", "g", "m1", "warn", {"fallback": {"Compact": {"界": "First"}},
                                                             "rows": {"界": [1]}})])
        self.assertEqual(issues[1].summary, "Compact 缺「界」，已用 First 补字")
        template["direction_fonts"]["simplified"] = {"map": self.setting["map"]}
        with patch.object(fontcheck, "check_fonts", return_value=fontcheck.FontCheck(ran=True)):
            missing, = check_episode(episode, kinds=("missing_glyph",))
        self.assertEqual((missing.severity, missing.detail), ("error", {"gaps": {"Compact": "界茍貍"}}))
        self.assertEqual(episode.build_export(zh_direction="traditional")[0].serialize(), before_traditional)
        self.assertEqual(document_to_json(episode.document), old_document)

    def test_style_fallbacks_aggregate_separately_from_uncovered_glyphs(self):
        self.fonts()
        project = Project.create(self.root / "Test.DuoSub", "Test", template_text=STYLES)
        project.data["template"]["direction_fonts"] = {"traditional": self.setting}
        episode = project.add_episode("S01E01", number=1)
        episode.document = Document(episode.id)
        for index, text in enumerate(("界茍", "界語貍"), start=1):
            gid, mid = f"g{index}", f"m{index}"
            episode.document.groups.append(Group(gid, members=[mid]))
            episode.document.members[mid] = Member(mid, gid, "zh-Hant", "translation", "dialogue",
                                                   1000 * index, 1500 * index, style="CN", runs=[Run(text)])
        with patch.object(fontcheck, "check_fonts", return_value=fontcheck.FontCheck(ran=True)):
            issues = check_episode(episode, kinds=("missing_glyph",))
        self.assertEqual([(i.direction, i.row, i.member, i.severity) for i in issues],
                         [("traditional", 1, None, "error"), ("traditional", 1, None, "warn")])
        self.assertEqual(issues[0].detail, {"style": "CN", "font": "Compact", "chars": "茍貍", "line_count": 2,
                                            "rows": [1, 2], "groups": ["g1", "g2"]})
        self.assertEqual(issues[1].detail, {"fallback": {"Compact": {"界": "First", "語": "Second"}},
                                            "rows": {"界": [1, 2], "語": [2]}})
        # A style-level issue names the rows of each character, not just the first row.
        self.assertIn("Compact 缺「界」，已用 First 补字（第 1、2 行）", issues[1].summary)
        self.assertIn("Compact 缺「語」，已用 Second 补字（第 2 行）", issues[1].summary)
        self.assertTrue(issues[0].summary.endswith("共 2 行（第 1、2 行）"), issues[0].summary)

    def test_missing_template_metadata_uses_default_export_styles(self):
        project = Project.create(self.root / "Test.DuoSub", "Test")
        episode = project.add_episode("S01E01", number=1)
        member = Member("m", "g", "zh-Hant", "translation", "dialogue", 1000, 2000, style="CN", runs=[Run("A")])
        episode.document = Document(episode.id, groups=[Group("g", members=["m"])], members={"m": member})
        expected, _ = episode.build_export()
        project.data.pop("template")
        ass, report = episode.build_export()
        self.assertEqual(ass.serialize(), expected.serialize())
        self.assertEqual(report.font_swap, {})
        self.assertNotIn("template", project.data)

    def test_direction_defaults_and_template_version_preserve_setting(self):
        project = Project.create(self.root / "Test.DuoSub", "Test", template_text=STYLES)
        episode = project.add_episode("S01E01", number=1)
        member = Member("m", "g", "zh-Hant", "translation", "dialogue", 1000, 2000, style="CN", runs=[Run("A")])
        episode.document = Document(episode=episode.id, groups=[Group("g", members=["m"])], members={"m": member})
        settings = {"traditional": {"map": {OLD: "Trad"}}}
        project.data["template"]["direction_fonts"] = settings
        project.replace_template(STYLES, scheme_dict(FONT_SETS[0], PALETTES[0]))
        self.assertEqual(read_json(project.root / PROJECT_FILE)["template"]["direction_fonts"], settings)
        self.assertEqual(episode.build_export()[0].style("CN").fontname, "Trad")
        self.assertEqual(episode.build_export(zh_direction="simplified")[0].style("CN").fontname, OLD)
        project.data["settings"]["display"] = {"zh_script": "simplified"}
        self.assertEqual(episode.build_export()[0].style("CN").fontname, OLD)


class DirectionFontCliTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name) / "字体.DuoSub"
        Project.create(self.root, "字体", template_scheme=scheme_dict(FONT_SETS[0], PALETTES[0]))
        self.path = self.root / PROJECT_FILE
        self.original = self.path.read_bytes()
        self.change = (self.root, "--direction", "simplified", "--map", "原=新", "--fallback", "甲,乙")

    def result(self, *args):
        code, out, errors = _call(*args)
        self.assertEqual(code, 0, errors)
        record, summary = out.splitlines()
        self.assertTrue(summary.startswith("# "))
        return json.loads(record)

    def test_show_suggestion_and_dry_run_leave_project_bytes_untouched(self):
        process = _cli("fonts", str(self.root), module=False)
        self.assertEqual(process.returncode, 0, process.stderr)
        record_line, summary = process.stdout.splitlines()
        self.assertTrue(summary.startswith("# "))
        record = json.loads(record_line)
        self.assertEqual(record["suggestion"], {"simplified": {"map": {OLD: FONT_SETS[0].cn_hans}}})
        self.assertEqual(record["direction_fonts"], {})
        trial = self.result(*self.change)
        self.assertEqual(trial["status"], "dry_run")
        self.assertEqual(trial["proposed"], {"simplified": {"map": {"原": "新"}, "fallback": ["甲", "乙"]}})
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertFalse((self.root / "journal").exists())

    def test_write_reads_back_and_backs_up_exact_bytes_then_can_clear(self):
        with patch.object(instance, "duosub_running", return_value=False):
            first = self.result(*self.change, "--write")
            self.assertEqual(Path(first["backup"]).read_bytes(), self.original)
            self.assertEqual(Path(first["backup"]).parent, self.root / "journal" / "backups")
            self.assertEqual(self.result(self.root)["direction_fonts"], first["proposed"])
            self.assertEqual(self.result(*self.change, "--write")["status"], "unchanged")
            second = self.result(self.root, "--direction", "traditional", "--map", "A=B", "--write")
            modified = self.path.read_bytes()
            third = self.result(self.root, "--direction", "simplified", "--clear", "--write")
        self.assertFalse((self.root / "cache" / "duosub.lock").exists())
        self.assertNotEqual(first["backup"], second["backup"])
        self.assertEqual(Path(third["backup"]).read_bytes(), modified)
        self.assertEqual(third["proposed"], {"traditional": {"map": {"A": "B"}, "fallback": []}})

    def test_concurrent_project_change_after_backup_is_preserved(self):
        require_closed = instance.require_project_closed

        def before_write(root, *, episodes):
            self.assertEqual(episodes, ())
            if (self.root / "journal" / "backups").exists():
                self.path.write_bytes(self.original + b" ")
            return require_closed(root, episodes=episodes)

        with patch.object(instance, "require_project_closed", side_effect=before_write), \
                patch.object(instance, "duosub_running", return_value=False):
            code, _, errors = _call(*self.change, "--write")
        self.assertEqual(code, 2)
        self.assertIn("备份后工程设置已变化", errors)
        self.assertEqual(self.path.read_bytes(), self.original + b" ")
        backup, = (self.root / "journal" / "backups").iterdir()
        self.assertEqual(backup.read_bytes(), self.original)

    def test_guard_and_invalid_cli_options_do_not_write(self):
        failures = (instance.ProjectBusy(self.root, "字体", {"kind": "duosub"}),
                    instance.ProjectUnknown("无法确认《字体》有没有在 DuoSub 里打开：查不到 DuoSub 是否在运行。"))
        for failure in failures:
            with self.subTest(failure=failure), patch.object(instance, "require_project_closed", side_effect=failure):
                code, _, errors = _call(*self.change, "--write")
                self.assertEqual(code, 2)
                self.assertEqual(errors.splitlines()[-1].split("error: ", 1)[-1], str(failure))
        for args in (("--map", "A=B"), ("--direction", "traditional", "--map", "A=B", "--map", "a=C"),
                     ("--direction", "traditional", "--map", r"A=B\fnC"),
                     ("--direction", "traditional", "--map", "noequals"),
                     ("--direction", "traditional", "--clear", "--fallback", "A")):
            self.assertEqual(_call(self.root, *args)[0], 2)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertFalse((self.root / "journal").exists())
