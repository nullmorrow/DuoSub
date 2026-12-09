"""Changeset validation, undo and CLI persistence against temporary projects."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import replace
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from subkit import duosub_cli
from subkit.core import instance
from subkit.core.changeset import ChangesetError, StyleCatalog, apply_changes, load_changeset
from subkit.core.editor_text import editing_text
from subkit.core.ops import Editor
from subkit.core.workspace import DOCUMENT_FILE, EPISODE_FILE, Episode, Project
from subkit.model.document import Document, Group, Member, Run
from tests.test_duosub_cli import _cli, _project_files


class ChangesetTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        self.path = folder / "变更单.json"
        self.project = Project.create(folder / "试验.DuoSub", "试验")
        self.first = self.project.add_episode("S01E01")
        self.second = self.project.add_episode("S01E02", number=2)
        source_path = folder / "来源.ass"
        source_path.write_text(
            "[Script Info]\nPlayResX: 1920\nPlayResY: 1080\n[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            r"Dialogue: 0,0:00:01.00,0:00:02.00,JP,,0,0,0,Banner;12;0;270,{\i1}原文" "\n"
            r"Dialogue: 0,0:00:03.00,0:00:04.00,JP,,0,0,0,,{\pos(5,5)}画面字" "\n",
            encoding="utf-8",
        )
        source = self.first.add_source(source_path, lang="ja", lane="original")
        tag = r"{\i1}"
        jp = Member("jp", "pair", "ja", "original", "dialogue", 1005, 2000, style="JP",
                    runs=[Run(tag, "tag", src=source.id, e=0, b=len(tag)),
                          Run("原文", src=source.id, e=0, a=len(tag), b=len(tag) + 2)],
                    extra={"time_manual": True}, effect="Banner;12;0;270", overrides={"i": True, "b": True})
        cn = Member("cn", "pair", "zh-Hant", "translation", "dialogue", 1015, 1990, style="CN",
                    runs=[Run("譯文", ins="typed_cn", b=2)])
        positioned = r"{\pos(5,5)}"
        sp = Member("sp", "positioned", "ja", "original", "dialogue", 3000, 4000, style="JP",
                    runs=[Run(positioned, "tag", src=source.id, e=1, b=len(positioned)),
                          Run("画面字", src=source.id, e=1, a=len(positioned), b=len(positioned) + 3)])
        self.first.document = Document(self.first.id, members={m.id: m for m in (jp, cn, sp)},
                                       groups=[Group("pair", members=["jp", "cn"], state="confirmed"),
                                               Group("positioned", members=["sp"])])
        self.first.save()
        m = Member("other", "second", "zh-Hant", "translation", "dialogue", 1000, 2000,
                   style="CN", runs=[Run("第二集", ins="typed_other", b=3)])
        self.second.document = Document(self.second.id, members={m.id: m}, groups=[Group("second", members=[m.id])])
        self.second.save()

    @staticmethod
    def change(expect, values, *, id="变更甲", episode="E01", group="pair", **locators):
        return dict(id=id, episode=episode, group=group, expect=expect, set=values, **locators)

    def write_changeset(self, *changes, label="精修/方案*：一"):
        raw = json.dumps(dict(format="duosub-changeset", format_version=1, label=label, changes=changes),
                         ensure_ascii=False)
        self.path.write_text(raw, encoding="utf-8")
        return raw

    def invoke(self, *options):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(instance, "duosub_running", return_value=False), redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                result = duosub_cli.main(["apply", str(self.project.root), str(self.path), *options])
            except SystemExit as exc:
                result = exc.code
        return result, stdout.getvalue(), stderr.getvalue()

    def rows(self, code=0, *, write=False):
        rv, out, err = self.invoke(*(["--write"] if write else []))
        self.assertEqual(rv, code, out + err)
        self.assertEqual(err, "")
        *lines, summary = out.splitlines()
        self.assertTrue(summary.startswith("# "))
        return {row["field"]: row for row in map(json.loads, lines)}, summary

    def test_round_trip_all_group_and_member_fields(self):
        self.write_changeset(
            self.change({"effect": "Banner;12;0;270", "source_tags_off": False, "overrides": {"i": True, "b": True},
                         "text": "原文", "style": "JP", "role": "dialogue"},
                        {"effect": "Banner;4;0;270", "source_tags_off": True, "overrides": {"i": True, "an": 8},
                         "text": "新原文", "style": "JP.Top", "role": "top"}, member="jp", reason="精修"),
            self.change({"start": "1.01", "end": "0:00:02.00", "start_src": "manual", "end_src": "manual",
                         "state": "confirmed", "hidden": False, "kind": "dialogue"},
                        {"start": "0:01.10", "end": 2100, "time_target": "group", "hidden": True},
                        id="变更乙", episode=1, row=1),
            self.change({"position": "bottom"}, {"position": "top"}, id="变更丙",
                        episode="S01E02", group="second", row=1),
        )
        before = _project_files(self.project.root)
        rows, _ = self.rows()
        self.assertEqual(before, _project_files(self.project.root))
        self.assertEqual(len(rows), 15)
        self.assertTrue(all(row["status"] == "ok" for row in rows.values()))
        self.assertEqual(rows["effect"]["reason"], "精修")
        self.assertEqual(rows["start"]["current"], 1005)
        self.assertEqual(rows["time_target"]["new"], "group")
        rows, summary = self.rows(write=True)
        self.assertIn("已写入 2 集", summary)
        self.assertIn('"source_sha"', summary)
        for episode in (self.first, self.second):
            backups = list((episode.dir / "journal" / "backups").glob("*-变更单前-精修方案：一.json"))
            self.assertEqual(len(backups), 1, summary)
            self.assertEqual(backups[0].read_bytes(), before[(episode.dir / DOCUMENT_FILE)
                                                            .relative_to(self.project.root).as_posix()])
        doc = self.project.episode(self.first.id).document
        jp = doc.members["jp"]
        self.assertEqual(editing_text(jp), "新原文")
        self.assertEqual((jp.role, jp.style), ("top", "JP.Top"))
        self.assertEqual(jp.overrides, {"an": 8, "i": True})
        self.assertEqual(jp.effect, "Banner;4;0;270")
        self.assertTrue(jp.extra["source_tags_off"])
        self.assertEqual(doc.group_time(doc.group("pair")), (1100, 2100))
        self.assertEqual(jp.extra["time_src"], {"start": "tool", "end": "tool"})
        self.assertIn("hidden", doc.group("pair").flags)
        self.assertEqual(self.project.episode(self.second.id).document.members["other"].role, "top")
        for name, content in before.items():
            if "/sources/" in name:
                self.assertEqual((self.project.root / name).read_bytes(), content)

    def test_optional_confidence_accepts_only_known_strings(self):
        for value in ("high", "medium", "low"):
            with self.subTest(value=value):
                self.write_changeset(self.change({"hidden": False}, {"hidden": True}, confidence=value))
                self.assertEqual(load_changeset(self.path).changes[0].confidence, value)
        for value in (None, True, 1, [], "HIGH", "certain"):
            with self.subTest(value=value):
                self.write_changeset(self.change({"hidden": False}, {"hidden": True}, confidence=value))
                with self.assertRaisesRegex(ChangesetError, "confidence"):
                    load_changeset(self.path)

    def test_requires_validation_and_integer_ids(self):
        first = self.change({"hidden": False}, {"hidden": True}, id="甲")
        second = self.change({"start": 1005}, {"start": 1010}, id=2)
        for entries, message in (
            ((dict(first, requires=[2]), {key: value for key, value in second.items() if key != "id"}), None),
            ((dict(first, requires=[2]), second), None),
            ((dict(first, requires=["2"]), second), "找不到变更"),
            ((dict(first, requires=["甲"]), second), "不能依赖本条"),
            ((dict(first, requires=[2]), dict(second, requires=["甲"])), "依赖成环"),
            ((dict(first, requires=[2]), second, second), "变更 ID"),
            ((dict(first, requires="甲"), second), "ID 列表"),
            ((dict(first, requires=[True]), second), "ID 列表"),
            ((dict(first, requires=[None]), second), "ID 列表"),
        ):
            with self.subTest(entries=entries):
                self.write_changeset(*entries)
                if message is None:
                    changes = load_changeset(self.path).changes
                    self.assertEqual([(c.id, c.requires) for c in changes], [("甲", (2,)), (2, ())])
                else:
                    with self.assertRaisesRegex(ChangesetError, message) as caught:
                        load_changeset(self.path)
                    self.assertEqual(caught.exception.field, "requires")

    def dependent_changes(self, *, expected_role="dialogue"):
        doc = self.second.document
        doc.group("second").kind = "sign"
        member = doc.members["other"]
        member.role, member.style = "sign", "Default"
        member.extra["source_style"] = True
        self.second.save()
        # Input order is intentionally different from dependency order.
        return (
            self.change({"hidden": False}, {"hidden": True}, id="隐藏", episode="E02", group="second",
                        requires=["样式", "转对白"]),
            self.change({"role": expected_role, "style": "CN", "text": "第二集"},
                        {"role": "top", "style": "CN.Top", "text": "上方台词"}, id="样式",
                        episode="S01E02", group="second", member="other", requires=["转对白"]),
            self.change({"kind": "sign"}, {"kind": "dialogue"}, id="转对白", episode=2, group="second"),
        )

    def test_requires_waves_apply_and_undo_as_one_step(self):
        self.write_changeset(*self.dependent_changes())
        changeset = load_changeset(self.path)
        doc = self.second.document
        before = deepcopy(doc)
        editor = Editor(doc, self.second.sources)
        written = apply_changes(editor, changeset.changes, label=changeset.label,
                                styles=StyleCatalog({"CN", "CN.Top"}, {}))
        self.assertEqual(written["second", None, "kind"], "dialogue")
        self.assertEqual(written["second", "other", "style"], "CN.Top")
        self.assertEqual(written["second", None, "hidden"], True)
        self.assertEqual(doc.members["other"].role, "top")
        self.assertEqual(editing_text(doc.members["other"]), "上方台词")
        self.assertEqual(len(editor.history.done), 1)
        self.assertFalse(editor.history.done[0].keeps_text)
        after = deepcopy(doc)
        editor.history.undo()
        self.assertEqual(replace(doc, revision=before.revision), before)
        editor.history.redo()
        self.assertEqual(replace(doc, revision=after.revision), after)

    def test_later_wave_failure_rolls_back_and_prevents_any_cli_writes(self):
        self.write_changeset(self.change({"hidden": False}, {"hidden": True}),
                             *self.dependent_changes(expected_role="sign"))
        changeset = load_changeset(self.path)
        doc = self.second.document
        before = deepcopy(doc)
        editor = Editor(doc, self.second.sources)
        with self.assertRaisesRegex(ChangesetError, "样式 的 role"):
            apply_changes(editor, changeset.changes[1:], label=changeset.label,
                          styles=StyleCatalog({"CN", "CN.Top"}, {}))
        self.assertEqual(replace(doc, revision=before.revision), before)
        self.assertFalse(editor.history.done)
        self.assertFalse(editor.history.undone)

        files = _project_files(self.project.root)
        for options in ((), ("--write",)):
            code, out, err = self.invoke(*options)
            self.assertEqual(code, 1, out + err)
            records = {(r["id"], r["field"]): r for r in map(json.loads, out.splitlines()[:-1])}
            self.assertEqual(records["转对白", "kind"]["status"], "ok")
            self.assertEqual(records["样式", "role"]["status"], "mismatch")
            self.assertEqual(records["样式", "role"]["current"], "dialogue")
            self.assertEqual(records["隐藏", "hidden"]["status"], "error")
            self.assertIn("前一轮未通过", records["隐藏", "hidden"]["message"])
        self.assertEqual(_project_files(self.project.root), files)

    def test_later_wave_readback_failure_rolls_back(self):
        self.write_changeset(*self.dependent_changes())
        changeset = load_changeset(self.path)
        doc = self.second.document
        before = deepcopy(doc)
        editor = Editor(doc, self.second.sources)
        with patch.object(Editor, "set_member_styles"):
            with self.assertRaisesRegex(ChangesetError, "写入复核不符"):
                apply_changes(editor, changeset.changes, label=changeset.label,
                              styles=StyleCatalog({"CN", "CN.Top"}, {}))
            records, _ = self.rows(1)
        self.assertEqual(records["role"]["status"], "error")
        self.assertIn("写入复核不符", records["role"]["message"])
        self.assertEqual(replace(doc, revision=before.revision), before)
        self.assertFalse(editor.history.done)

    def test_cli_dry_run_uses_copy_and_writes_dependent_changes_only_on_request(self):
        self.write_changeset(*self.dependent_changes())
        before = deepcopy(self.second.document)
        files = _project_files(self.project.root)
        with patch.object(duosub_cli._ApplyEpisode, "open", return_value=self.second):
            records, _ = self.rows()
        self.assertEqual((records["kind"]["current"], records["role"]["current"], records["style"]["current"]),
                         ("sign", "dialogue", "CN"))
        self.assertEqual(self.second.document, before)
        self.assertEqual(_project_files(self.project.root), files)

        records, _ = self.rows(write=True)
        self.assertEqual((records["kind"]["new"], records["role"]["new"], records["style"]["new"]),
                         ("dialogue", "top", "CN.Top"))
        saved = self.project.episode(self.second.id).document
        self.assertEqual(saved.members["other"].style, "CN.Top")
        self.assertIn("hidden", saved.group("second").flags)

    def test_style_keeps_source_flag_only_for_styles_also_in_the_source(self):
        doc = self.first.document
        doc.members["jp"].extra["source_style"] = True
        editor = Editor(doc, self.first.sources)
        sid, = self.first.sources
        before = deepcopy(doc.members["jp"])
        self.write_changeset(self.change({"style": "JP"}, {"style": "JP.Top"}, member="jp"))
        changes = load_changeset(self.path).changes
        for source_styles, keep in (({"JP"}, False), ({"JP", "JP.Top"}, True)):
            with self.subTest(source_styles=source_styles):
                # A name defined in a different source does not count for this member.
                styles = StyleCatalog({"JP", "JP.Top"}, {sid: source_styles, "other": {"JP.Top"}})
                written = apply_changes(editor, changes, label="样式", styles=styles)
                self.assertEqual(written["pair", "jp", "style"], "JP.Top")
                self.assertEqual("source_style" in doc.members["jp"].extra, keep)
                self.assertEqual(doc.members["jp"].rev, before.rev + 1)
                editor.history.undo()
                self.assertEqual(doc.members["jp"], before)

        with self.assertRaisesRegex(ChangesetError, "导出样式中找不到"):
            apply_changes(editor, changes, label="样式")
        self.assertEqual(doc.members["jp"], before)
        self.write_changeset(self.change({"role": "dialogue"}, {"role": "top"}, member="jp"))
        apply_changes(editor, load_changeset(self.path).changes, label="角色")
        self.assertTrue(doc.members["jp"].extra["source_style"])

    def test_cli_template_style_drops_source_flag_on_save(self):
        self.first.document.members["jp"].extra["source_style"] = True
        self.first.save()
        self.write_changeset(self.change({"style": "JP"}, {"style": "JP.Top"}, member="jp"))
        rows, _ = self.rows(write=True)
        self.assertEqual(rows["style"]["new"], "JP.Top")
        member = self.project.episode(self.first.id).document.members["jp"]
        self.assertEqual(member.style, "JP.Top")
        self.assertNotIn("source_style", member.extra)

    def test_kind_round_trip(self):
        for old, new in (("dialogue", "sign"), ("sign", "dialogue")):
            with self.subTest(new=new):
                self.write_changeset(self.change({"kind": old}, {"kind": new}, row=1))
                self.rows()
                self.assertEqual(self.rows(write=True)[0]["kind"]["new"], new)
                self.assertEqual(self.project.episode(self.first.id).document.group("pair").kind, new)

    def test_same_field_on_two_members_of_one_group(self):
        # CN and JP of one group change text and overrides independently; a real duplicate is still an error.
        self.write_changeset(
            self.change({"text": "原文", "overrides": {"i": True, "b": True}},
                        {"text": "新原文", "overrides": {"i": True}}, member="jp"),
            self.change({"text": "譯文", "overrides": {}}, {"text": "新譯文", "overrides": {"an": 8}},
                        id="变更乙", member="cn"),
        )
        rv, out, err = self.invoke("--write")
        self.assertEqual(rv, 0, out + err)
        records = [json.loads(line) for line in out.splitlines()[:-1]]
        self.assertEqual({(r["member"], r["field"]): r["new"] for r in records},
                         {("jp", "text"): "新原文", ("jp", "overrides"): {"i": True},
                          ("cn", "text"): "新譯文", ("cn", "overrides"): {"an": 8}})
        doc = self.project.episode(self.first.id).document
        self.assertEqual((editing_text(doc.members["jp"]), editing_text(doc.members["cn"])), ("新原文", "新譯文"))
        self.assertEqual((doc.members["jp"].overrides, doc.members["cn"].overrides), ({"i": True}, {"an": 8}))

        self.write_changeset(self.change({"text": "新原文"}, {"text": "甲"}, member="jp"),
                             self.change({"text": "新原文"}, {"text": "乙"}, id="变更乙", member="jp"))
        rv, out, _ = self.invoke()
        self.assertEqual(rv, 1)
        self.assertIn("同一成员的字段重复", out)

    def test_expect_mismatch_and_half_up_boundaries(self):
        self.write_changeset(self.change({"start": 1004, "end": "2.00"}, {"start": 1100}))
        before = _project_files(self.project.root)
        for write in (False, True):
            rows, _ = self.rows(1, write=write)
            self.assertEqual(rows["start"]["status"], "mismatch")
            self.assertEqual(rows["end"]["status"], "ok")
        self.assertEqual(_project_files(self.project.root), before)

    def test_each_locator_and_style_error_blocks_entire_changeset(self):
        valid = self.change({"hidden": False}, {"hidden": True}, group="second", episode="E02")
        wrong = [
            (self.change({"hidden": False}, {"hidden": True}, row=2), "行号和组 ID 对不上"),
            (self.change({"text": ""}, {"text": "改"}, member="absent"), "找不到成员"),
            (self.change({"text": ""}, {"text": "改"}, member="sp"), "成员不属于该组"),
            (self.change({"hidden": False}, {"hidden": True}, group="absent"), "找不到组"),
            (self.change({"hidden": False}, {"hidden": True}, episode="E09"), "找不到集"),
            (self.change({"style": "JP"}, {"style": "不存在"}, member="jp"), "导出样式中找不到"),
        ]
        before = _project_files(self.project.root)
        for change, detail in wrong:
            with self.subTest(detail=detail):
                self.write_changeset(valid, change)
                for write in (False, True):
                    result, out, err = self.invoke(*(["--write"] if write else []))
                    self.assertEqual(result, 1, out + err)
                    self.assertIn(detail, out)
                self.assertEqual(before, _project_files(self.project.root))

    def test_malformed_changesets_name_id_and_field(self):
        scenarios = [
            (self.change({"hidden": False}, {"imaginary": True}), "set.imaginary"),
            (self.change({"start": 1005}, {"hidden": True}), "set.hidden"),
            (self.change({"start": False}, {"start": 1200}), "expect.start"),
            (self.change({"time_target": "group", "start": 1005}, {"start": 1200}), "expect.time_target"),
            (self.change({}, {"time_target": "original"}), "set.time_target"),
            (self.change({"state": "confirmed"}, {"state": "auto"}), "set.state"),
            (self.change({"text": "原文"}, {"text": "改"}), "expect.text"),
            (self.change({"hidden": False}, {"hidden": True}, member="jp"), "expect.hidden"),
            (self.change({"overrides": {}}, {"overrides": []}, member="jp"), "set.overrides"),
        ]
        before = _project_files(self.project.root)
        for change, field in scenarios:
            with self.subTest(field=field):
                self.write_changeset(change)
                result, out, err = self.invoke("--write")
                self.assertEqual(result, 2, out + err)
                self.assertIn(f"变更甲 的 {field}", err)
        raw = self.write_changeset(self.change({"hidden": False}, {"hidden": True}))
        self.path.write_text(raw.replace('"hidden": true', '"hidden": false, "hidden": true'), encoding="utf-8")
        result, out, err = self.invoke("--write")
        self.assertEqual(result, 2, out + err)
        self.assertIn("变更甲 的 set.hidden：字段重复", err)
        self.assertEqual(before, _project_files(self.project.root))

    def test_duplicate_field_detected_across_episode_aliases(self):
        self.write_changeset(self.change({"hidden": False}, {"hidden": True}),
                             self.change({"hidden": False}, {"hidden": True}, id="重复", episode="S01E01"))
        before = _project_files(self.project.root)
        rv, out, err = self.invoke("--write")
        self.assertEqual(rv, 1, out + err)
        self.assertIn("同一组的字段重复", out)
        self.assertEqual(before, _project_files(self.project.root))

    def test_lane_target_uses_group_expectation_and_changes_only_selected_lane(self):
        self.write_changeset(self.change({"start": 1005, "end": 2000},
                                        {"start": 1030, "end": 1950, "time_target": "translation"}))
        self.rows()
        self.rows(write=True)
        doc = self.project.episode(self.first.id).document
        self.assertEqual(doc.group_time(doc.group("pair")), (1005, 2000))
        self.assertEqual((doc.members["cn"].start, doc.members["cn"].end), (1030, 1950))
        self.assertEqual(doc.members["cn"].extra["time_src"], {"start": "tool", "end": "tool"})
        self.assertEqual(doc.members["jp"].extra, {"time_manual": True})

    def test_single_undo_step_covers_several_changes_and_retains_exact_member_state(self):
        doc = self.first.document
        before = deepcopy(doc.members), deepcopy(doc.groups)
        editor = Editor(doc, self.first.sources)
        self.write_changeset(self.change({"hidden": False, "position": "bottom"},
                                        {"hidden": True, "position": "top"}),
                             self.change({"text": "原文"}, {"text": "改字"}, id="改字", member="jp"))
        changeset = load_changeset(self.path)
        apply_changes(editor, changeset.changes, label=changeset.label)
        self.assertEqual([tx.label for tx in editor.history.done], [changeset.label])
        self.assertFalse(editor.history.done[0].keeps_text)
        after = deepcopy(doc.members), deepcopy(doc.groups)
        editor.history.undo()
        self.assertEqual((doc.members, doc.groups), before)
        editor.history.redo()
        self.assertEqual((doc.members, doc.groups), after)

    def test_editor_styles_independently_preserve_the_other_attribute(self):
        editor = Editor(self.first.document, self.first.sources)
        before = deepcopy(editor.doc.members)
        editor.set_member_styles({"jp": (None, "JP.Top"), "cn": ("alt", None)}, "指定样式")
        jp, cn = editor.doc.members["jp"], editor.doc.members["cn"]
        self.assertEqual((jp.role, jp.style, jp.rev), ("dialogue", "JP.Top", before["jp"].rev + 1))
        self.assertEqual((cn.role, cn.style, cn.rev), ("alt", "CN", before["cn"].rev + 1))
        self.assertEqual([tx.label for tx in editor.history.done], ["指定样式"])
        editor.history.undo()
        self.assertEqual(editor.doc.members, before)

    def test_effect_reset_restores_source_and_clears_ownership(self):
        edit = Editor(self.first.document, self.first.sources)
        edit.set_effects({"jp": "Banner;4;0;270"})
        self.first.save()
        self.write_changeset(self.change({"effect": "Banner;4;0;270"}, {"effect": None}, member="jp"))
        self.assertIsNone(self.rows()[0]["effect"]["new"])
        self.assertEqual(self.rows(write=True)[0]["effect"]["new"], "Banner;12;0;270")
        member = self.project.episode(self.first.id).document.members["jp"]
        self.assertEqual(member.effect, "Banner;12;0;270")
        self.assertNotIn("effect_own", member.extra)

    def test_position_source_skip_and_unlisted_end_move_fail_dry_run(self):
        before = _project_files(self.project.root)
        self.write_changeset(self.change({"position": "bottom"}, {"position": "top"}, group="positioned"))
        self.assertIn("原字幕自带位置", self.rows(1)[0]["position"]["message"])
        self.write_changeset(self.change({"start": 1005}, {"start": 2200}))
        self.assertIn("未指定的 end", self.rows(1)[0]["start"]["message"])
        self.assertEqual(before, _project_files(self.project.root))

    def test_verification_failure_rolls_back_editor_and_earlier_episode(self):
        before = deepcopy(self.second.document.groups)
        self.write_changeset(self.change({"hidden": False}, {"hidden": True}),
                             self.change({"position": "bottom", "hidden": False}, {"position": "top", "hidden": True},
                                         id="后失败", episode="E02", group="second"))
        changeset = load_changeset(self.path)
        editor = Editor(self.second.document, self.second.sources)
        set_vertical = Editor.set_vertical

        def skip_second(editor, gids, where, **kwargs):
            if editor.doc.episode == "S01E02":
                from subkit.core.position import VerticalResult
                return VerticalResult()
            return set_vertical(editor, gids, where, **kwargs)

        saved = [(p, p.read_bytes()) for ep in (self.first, self.second)
                 for p in (ep.dir / DOCUMENT_FILE, ep.dir / EPISODE_FILE)]
        with patch.object(Editor, "set_vertical", skip_second):
            with self.assertRaisesRegex(ChangesetError, "写入复核不符"):
                apply_changes(editor, changeset.changes[1:], label=changeset.label)
            rows, summary = self.rows(2, write=True)
        self.assertEqual(rows["position"]["status"], "error")
        self.assertIn("已撤回", summary)
        self.assertEqual(editor.doc.groups, before)
        self.assertFalse(editor.history.done)
        for path, content in saved:
            self.assertEqual(path.read_bytes(), content)

    def test_save_failure_after_document_replacement_restores_both_files(self):
        self.write_changeset(self.change({"hidden": False}, {"hidden": True}),
                             self.change({"hidden": False}, {"hidden": True},
                                         id="后保存", episode="E02", group="second"))
        files = [(p, p.read_bytes()) for episode in (self.first, self.second)
                 for p in (episode.dir / DOCUMENT_FILE, episode.dir / EPISODE_FILE)]
        save = Episode.save

        def fail_after_save(episode):
            save(episode)
            if episode.id == "S01E02":
                raise OSError("模拟保存中断")

        with patch.object(Episode, "save", fail_after_save):
            _, summary = self.rows(2, write=True)
        self.assertIn("模拟保存中断", summary)
        for path, content in files:
            self.assertEqual(path.read_bytes(), content)

    def test_project_guard_refuses_write_but_allows_read_only_cli_without_qt(self):
        self.write_changeset(self.change({"hidden": False}, {"hidden": True}))
        before = _project_files(self.project.root)
        root = self.project.root
        errors = (instance.ProjectBusy(root, "试验", {"kind": "duosub"}),
                  instance.ProjectUnknown("无法确认《试验》有没有在 DuoSub 里打开：查不到 DuoSub 是否在运行。"))
        for refusal in errors:
            with self.subTest(refusal=refusal), patch.object(instance, "require_project_closed", side_effect=refusal):
                code, output, error = self.invoke("--write")
                self.assertEqual(code, 2, output + error)
                self.assertEqual(error.splitlines()[-1].split("error: ", 1)[-1], str(refusal))
                self.assertEqual(self.invoke()[0], 0)
        result = _cli("apply", str(self.project.root), str(self.path), "--human", module=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("试跑通过", result.stdout)
        self.assertEqual(before, _project_files(self.project.root))

    def test_disk_recheck_preserves_later_external_edit(self):
        self.write_changeset(self.change({"hidden": False}, {"hidden": True}))
        document_path = self.first.dir / DOCUMENT_FILE
        original = document_path.read_bytes()
        later = original + b"\n "
        apply = duosub_cli.apply_changes

        def concurrent_edit(*args, **kwargs):
            result = apply(*args, **kwargs)
            document_path.write_bytes(later)
            return result

        with patch.object(duosub_cli, "apply_changes", concurrent_edit):
            _, summary = self.rows(2, write=True)
        self.assertIn("核对后集文件已变化", summary)
        self.assertEqual(document_path.read_bytes(), later)

    def test_backup_label_sanitizes_before_truncating(self):
        label = "A" * 39 + r'<>:"/\|?*' + "限后"
        self.write_changeset(self.change({"hidden": False}, {"hidden": True}), label=label)
        self.rows(write=True)
        names = [p.name for p in (self.first.dir / "journal" / "backups").iterdir()]
        self.assertEqual(len(names), 1)
        self.assertTrue(names[0].endswith("-变更单前-" + "A" * 39 + "限.json"), names)


class InstanceTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows named pipe")
    def test_real_qt_local_server_is_detected_without_connecting(self):
        from PySide6.QtNetwork import QLocalServer
        from PySide6.QtWidgets import QApplication
        from subkit_app.single_instance import server_name

        app = QApplication.instance() or QApplication([])
        with patch.object(instance.getpass, "getuser", return_value="test-" + uuid4().hex):
            self.assertIs(instance.duosub_running(), False)
            server = QLocalServer()
            server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
            self.assertTrue(server.listen(server_name()), server.errorString())
            try:
                self.assertIs(instance.duosub_running(), True)
                app.processEvents()
                self.assertFalse(server.hasPendingConnections())
            finally:
                server.close()
            self.assertIs(instance.duosub_running(), False)

    def test_unsupported_platform_has_unknown_state(self):
        with patch.object(instance.sys, "platform", "linux"):
            self.assertIsNone(instance.duosub_running())


if __name__ == "__main__":
    unittest.main()
