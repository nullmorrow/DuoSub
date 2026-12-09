"""Rule suggestions against saved, temporary projects and the live changeset editor."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from subkit.core.changeset import (
    apply_changes, apply_changes_with_report, check_changes, episode_styles, load_changeset, member_time_sources,
)
from subkit.core.ops import Editor
from subkit.core.readonly import ReadOnlyEpisode, ReadOnlyProject
from subkit.core.render_check import check_episode
from subkit.core.suggest import suggest
from subkit.core.workspace import Project
from subkit.model.document import Document, Group, Member, Run
from tests.test_duosub_cli import _project_files


class SuggestTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.project = Project.create(self.folder / "规则.DuoSub", "规则")
        self.episode = self.add_episode(1)

    def add_episode(self, number, *, season="S01"):
        eid = f"{season}E{number:02d}"
        episode = self.project.add_episode(eid, number=number, season=season)
        episode.document = Document(eid)
        return episode

    @staticmethod
    def member(gid, role, times, *, lane="translation", text="台詞", style=None, overrides=None, extra=None):
        stem = "CN" if lane == "translation" else "JP"
        if style is None:
            style = stem + {"top": ".Top", "alt": ".Alt"}.get(role, "")
        mid = f"{gid}-{lane}"
        return Member(mid, gid, "zh-Hant" if lane == "translation" else "ja", lane, role, *times, style=style,
                      runs=[Run(text, ins=f"typed-{mid}", b=len(text))],
                      overrides=overrides or {}, extra=extra or {})

    def group(self, gid, times, *, role="dialogue", kind="dialogue", episode=None, hidden=False,
              members=None, **member_fields):
        doc = (episode or self.episode).document
        members = members if members is not None else [self.member(gid, role, times, **member_fields)]
        g = Group(gid, kind=kind, members=[m.id for m in members], flags=["hidden"] if hidden else [])
        doc.groups.append(g)
        doc.members.update({m.id: m for m in members})
        return members[0]

    def add_source_runs(self, episode, lines, *, lane="translation"):
        """Attach one real ASS source event per (member, source time, tag block, keep tag run)."""
        path = self.folder / f"{episode.id}-{lane}.ass"

        def ts(ms):
            return f"0:{ms // 60000:02d}:{ms // 1000 % 60:02d}.{ms % 1000 // 10:02d}"

        rows = ["[Script Info]", "PlayResX: 1920", "PlayResY: 1080", "[Events]",
                "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"]
        for m, (start, end), tags, _ in lines:
            rows.append(f"Dialogue: 0,{ts(start)},{ts(end)},Source,,0,0,0,,{tags}{m.runs[-1].text}")
        path.write_text("\n".join(rows), encoding="utf-8")
        source = episode.add_source(path, lang="zh-Hant" if lane == "translation" else "ja", lane=lane)
        for index, (m, _, tags, keep) in enumerate(lines):
            text = m.runs[-1].text
            m.runs = [Run(tags, "tag", src=source.id, e=index, b=len(tags))] if keep else []
            m.runs.append(Run(text, src=source.id, e=index, a=len(tags), b=len(tags) + len(text)))

    def run_rule(self, *rules, episodes=None, selected=None):
        for episode in episodes or [self.episode]:
            episode.save()
        before = _project_files(self.project.root)
        project = ReadOnlyProject.open(self.project.root)
        result = suggest(project, selected or [self.episode.id], rules=rules)
        self.assertEqual(_project_files(self.project.root), before)
        return result

    def apply(self, result, episode=None):
        episode = episode or self.episode
        path = self.folder / "建议.json"
        path.write_text(json.dumps(dict(format="duosub-changeset", format_version=1,
                                        label="规则测试", changes=result.changes),
                                   ensure_ascii=False), encoding="utf-8")
        changeset = load_changeset(path)
        project = ReadOnlyProject.open(self.project.root)
        snapshot = ReadOnlyEpisode.open(project, episode.dir)
        changes = [c for c in changeset.changes if c.episode == snapshot.id]
        styles = episode_styles(snapshot)
        role_styles = snapshot.settings().get("merge", {}).get("styles")
        scratch = Editor(deepcopy(snapshot.document), snapshot.sources)
        if any(c.requires for c in changes):
            rows, written = apply_changes_with_report(scratch, changes, label=changeset.label, episode=snapshot.id,
                                                      styles=styles, role_styles=role_styles)
            self.assertTrue(written, rows)
        else:
            rows = check_changes(scratch.doc, changes, episode=snapshot.id, styles=styles)
        self.assertTrue(rows)
        self.assertTrue(all(row["status"] == "ok" for row in rows), rows)
        live = Editor(episode.document, episode.sources)
        apply_changes(live, changes, label=changeset.label, styles=styles, role_styles=role_styles)
        self.assertEqual(len(live.history.done), 1)
        return live.doc

    def strong(self, gid, *, episode=None, times=(1000, 3000), pos=None, extra=None):
        cn = self.member(gid, "sign", times, style="Source", extra={"source_style": True},
                         overrides={"fn": "原字体", "b": True, "move": [1, 2, 3, 4], "an": 8, "i": True})
        jp = self.member(gid, "top", times, lane="original", text="台詞です", extra=extra,
                         overrides={"an": 2, "pos": pos or [950, 248], "i": True})
        self.group(gid, times, episode=episode, members=[jp, cn])
        return cn, jp

    def test_top_strong_and_weak_apply_in_one_undo_step(self):
        times = (1000, 3000)
        self.group("ordinary", times)
        self.group("sample-cn", times, role="top", overrides={"an": 2, "pos": [960, 168]})
        self.group("sample-jp", times, role="top", lane="original", overrides={"an": 2, "pos": [960, 238]})
        strong, jp = self.strong("pair")
        weak = self.group("small", times, role="sign", kind="sign", text="預計於當地時間2：13抵達",
                          style="Source", extra={"source_style": True}, overrides={"fn": "原字体", "an": 8})
        self.add_source_runs(self.episode, [(strong, times, r"{\a6\fs20}", True),
                                            (weak, times, r"{\an8\fs22}", True)])
        result = self.run_rule("top")
        self.assertEqual([(c["id"], c["confidence"]) for c in result.changes],
                         [(f"top-S01E01-{row}-{suffix}", confidence) for row, suffix, confidence in
                          [(4, "cn", "high"), (4, "jp", "high"), (5, "kind", "low"), (5, "cn", "low")]])
        self.assertEqual(result.changes[-1]["requires"], ["top-S01E01-5-kind"])
        self.assertEqual(result.changes[-1]["expect"]["role"], "dialogue")
        self.assertEqual(result.changes[-1]["expect"]["style"], "CN")
        self.assertTrue(result.changes[-1]["expect"]["overrides"]["source_position_off"])
        doc = self.apply(result)
        for member in (strong, weak):
            current = doc.members[member.id]
            self.assertEqual((current.role, current.style), ("top", "CN.Top"))
            self.assertNotIn("source_style", current.extra)
            self.assertTrue(current.extra["source_tags_off"])
            self.assertEqual(current.overrides,
                             {"an": 2, "pos": [960, 168], **({"i": True} if member is strong else
                                                            {"source_position_off": True})})
        self.assertEqual(doc.group("small").kind, "dialogue")
        self.assertEqual(doc.members[jp.id].overrides, {"an": 2, "pos": [960, 238], "i": True})

    def test_top_translation_note_filter_and_whole_source_event(self):
        times = (1000, 3000)
        self.group("ordinary", times)
        lines = []
        for index, text in enumerate(("Moccoletti：甜点", "Moccoletti: 甜点", "註這是一條", "注這是一條",
                                      "譯註這是一條", "译注这是一条", "法語「藍玫瑰」", "拉丁语「例」", "抵達2：13",
                                      "抵達2:13", "只寫了2：", "：13抵達", "缺少字號", "不是頂中", "時間無重疊",
                                      "拉丁文，意為「各待其時」", "「基督山」之意")):
            span = (3000, 4000) if index == 14 else times
            tags = {12: r"{\an8\fscx90}", 13: r"{\an7\fs22}"}.get(index, r"{\a6\fs22}")
            m = self.group(f"sign-{index}", span, role="sign", kind="sign", style="Source",
                           text=text, extra={"source_style": True})
            lines.append((m, span, tags, False))
        self.add_source_runs(self.episode, lines)
        result = self.run_rule("top")
        self.assertEqual([c["row"] for c in result.changes], [10, 10, 11, 11])
        self.assertNotIn("source_tags_off", result.changes[1]["set"])
        self.assertIn(r"\a6\fs22", result.changes[1]["reason"])
        self.assertEqual(result.changes[1]["set"]["overrides"], {"source_position_off": True})
        self.apply(result)

    def test_top_skips_converted_manual_and_hidden_groups(self):
        for gid, extra in (("member-conversion", {"before_convert": {}}),
                           ("member-manual", {"pos_src": "manual"}),
                           ("group-conversion", {}),
                           ("hidden", {})):
            self.strong(gid, extra=extra)
        self.episode.document.groups[2].extra["before_sign_convert"] = {}
        self.episode.document.groups[3].flags.append("hidden")
        self.assertEqual(self.run_rule("top").changes, [])

    def test_top_season_modes_use_unselected_episodes_and_exclude_candidates(self):
        second = self.add_episode(2)
        third = self.add_episode(3)
        other_season = self.add_episode(1, season="S02")
        self.group("first", (1000, 3000), role="top", overrides={"an": 2, "pos": [960, 168]})
        self.group("first-jp", (1000, 3000), role="top", lane="original", overrides={"an": 2, "pos": [960, 238]})
        self.group("later", (1000, 3000), role="top", episode=third, overrides={"an": 8, "pos": [800, 180]})
        for ep in (self.episode, second, third):
            self.strong(f"pair-{ep.id}", episode=ep, pos=[111, 222])
            self.group(f"hidden-{ep.id}", (1000, 3000), role="top", episode=ep, hidden=True,
                       overrides={"an": 8, "pos": [800, 180]})
        for i in range(2):
            self.group(f"elsewhere-{i}", (1000, 3000), role="top", episode=other_season,
                       overrides={"an": 8, "pos": [800, 180]})
        second.data["settings"] = {"merge": {"styles": {"translation/top": "CN.Alt"}}}
        result = self.run_rule("top", episodes=[self.episode, second, third, other_season],
                               selected=[second.id, self.episode.id, second.id])
        self.assertEqual([c["episode"] for c in result.changes], [self.episode.id] * 2 + [second.id] * 2)
        self.assertEqual([c["set"]["overrides"]["pos"] for c in result.changes], [[960, 168], [960, 238]] * 2)
        self.assertEqual(result.changes[2]["set"]["style"], "CN.Alt")
        self.apply(result, second)

    def test_alt_no_neighbour_with_hidden_top_and_empty_rows(self):
        times = (1000, 2000)
        m = self.group("alt", times, role="alt")
        self.group("hidden", times, hidden=True)
        self.group("top", times, role="top")
        self.group("empty", times, text=" 　")
        self.group("touching", (2000, 3000))
        self.group("short-gap", (3260, 4260))
        self.group("alt-late", (4300, 5300), role="alt")
        result = self.run_rule("alt")
        self.assertEqual(result.notes, [])
        change, later = result.changes
        self.assertEqual(change["set"], {"position": "bottom"})
        self.assertEqual(later["set"], {"position": "bottom"})
        self.assertEqual(change["confidence"], "high")
        self.assertNotIn("requires", change)
        self.apply(result)
        self.assertEqual((m.role, m.style, m.start, m.end), ("dialogue", "CN", *times))

    def test_alt_keeps_contained_over_limit_and_manual_position(self):
        self.group("inside", (1200, 1800))
        self.group("surrounding", (1000, 2000), role="alt")
        self.group("over", (3000, 4401))
        self.group("crossing", (3900, 5600), role="alt")
        self.group("manual", (6000, 7800), role="alt", extra={"pos_src": "manual"})
        result = self.run_rule("alt")
        self.assertEqual(result.changes, [])
        self.assertEqual([(n["row"], n["decision"], n["reason"]) for n in result.notes],
                         [(2, "keep", "与第 1 行同时说话（时间完全包在一起）"),
                          (4, "keep", "与第 3 行重叠 501 毫秒"), (5, "keep", "手选的底部第二人")])

    def test_manual_confirmation_of_existing_alt_survives_save_and_suggestion(self):
        member = self.group("alt", (1000, 2400), role="alt")
        self.assertEqual([change["set"] for change in self.run_rule("alt").changes], [{"position": "bottom"}])

        def exports():
            result = {}
            for direction in ("simplified", "traditional"):
                path = self.folder / f"{direction}.ass"
                self.episode.export(path, zh_direction=direction)
                result[direction] = path.read_bytes()
            return result

        before = exports()
        editor = Editor(self.episode.document, self.episode.sources)
        editor.set_vertical([member.group], "alt", manual=True)
        self.assertEqual(editor.history.done[-1].label, "底部第二人")
        result = self.run_rule("alt")
        self.assertEqual(result.changes, [])
        self.assertEqual([note["reason"] for note in result.notes], ["手选的底部第二人"])
        project = ReadOnlyProject.open(self.project.root)
        snapshot = ReadOnlyEpisode.open(project, self.episode.dir)
        self.assertEqual(snapshot.document.members[member.id].extra["pos_src"], "manual")
        self.assertEqual(exports(), before)

    def test_alt_neighbour_retime_uses_exact_milliseconds_and_tool_source(self):
        neighbour = self.group("neighbour", (1000, 2245), extra={"time_src": {"start": "manual", "end": "tool"},
                                                                "time_manual": True})
        alt = self.group("alt", (2053, 3250), role="alt", extra={"time_src": {"start": "adopted"}})
        result = self.run_rule("alt")
        time, position = result.changes
        self.assertEqual(time["id"], "alt-S01E01-1-time")
        self.assertEqual(time["set"], {"end": 2053})
        self.assertEqual((time["expect"]["end"], time["expect"]["end_src"]), (2245, "tool"))
        self.assertEqual(position["requires"], [time["id"]])
        self.assertEqual(position["confidence"], "medium")
        self.assertIn("-192 毫秒", position["reason"])
        self.apply(result)
        self.assertEqual((neighbour.start, neighbour.end), (1000, 2053))
        self.assertEqual(member_time_sources(neighbour), {"start": "manual", "end": "tool"})
        self.assertEqual((alt.role, alt.start), ("dialogue", 2053))

    def test_alt_own_retime_and_position_share_one_entry(self):
        self.group("neighbour", (1000, 2150), extra={"time_src": {"end": "manual"}})
        alt = self.group("alt", (2000, 3400), role="alt")
        result = self.run_rule("alt")
        change, = result.changes
        self.assertEqual(change["id"], "alt-S01E01-2-pos")
        self.assertEqual(change["set"], {"start": 2150, "position": "bottom"})
        self.assertEqual((change["expect"]["position"], change["expect"]["start"], change["expect"]["start_src"]),
                         ("alt", 2000, None))
        self.assertNotIn("requires", change)
        self.apply(result)
        self.assertEqual((alt.role, alt.start, member_time_sources(alt)["start"]), ("dialogue", 2150, "tool"))

    def test_alt_two_neighbours_combine_own_edge_and_required_time_entry(self):
        right = self.group("right", (3380, 4700))
        alt = self.group("alt", (2000, 3500), role="alt", extra={"time_src": {"end": "manual"}})
        left = self.group("left", (900, 2160), extra={"time_src": {"end": "adopted"}})
        result = self.run_rule("alt")
        time, position = result.changes
        self.assertEqual((time["row"], time["set"]), (1, {"start": 3500}))
        self.assertEqual((position["row"], position["set"]), (2, {"position": "bottom", "start": 2160}))
        self.assertEqual(position["requires"], [time["id"]])
        self.apply(result)
        self.assertEqual((left.end, alt.start, alt.end, right.start), (2160, 2160, 3500, 3500))

    def flicker_issues(self):
        return check_episode(self.episode, directions=("traditional",), kinds=("flicker_gap",))

    def test_flicker_applies_both_end_and_start_with_tool_source(self):
        none = self.group("none", (1000, 2003))
        self.group("first-next", (2047, 3000))
        adopted = self.group("adopted", (4000, 5000), extra={"time_src": {"end": "adopted"}})
        self.group("second-next", (5040, 6000), extra={"time_src": {"start": "manual"}})
        manual = self.group("manual", (7000, 8000), extra={"time_src": {"end": "manual"}})
        later = self.group("later", (8040, 9000), extra={"time_src": {"start": "adopted"}})
        before = self.flicker_issues()
        self.assertEqual([(i.row, i.detail["gap_ms"], i.detail["fps"]) for i in before],
                         [(2, 50, "24000/1001"), (4, 40, "24000/1001"), (6, 40, "24000/1001")])

        result = self.run_rule("flicker")
        self.assertEqual(result.notes, [])
        self.assertEqual([(c["id"], c["expect"], c["set"], c["confidence"]) for c in result.changes], [
            ("flicker-S01E01-1-end", {"end": 2003, "end_src": None}, {"end": 2047}, "high"),
            ("flicker-S01E01-3-end", {"end": 5000, "end_src": "adopted"}, {"end": 5040}, "high"),
            ("flicker-S01E01-6-start", {"start": 8040, "start_src": "adopted"}, {"start": 8000}, "high"),
        ])
        self.assertIn("间隔 50 毫秒", result.changes[0]["reason"])
        self.assertIn("结束延长 44 毫秒", result.changes[0]["reason"])
        self.assertIn("开始提前 40 毫秒", result.changes[2]["reason"])
        doc = self.apply(result)
        for m, edge, value in ((none, "end", 2047), (adopted, "end", 5040), (later, "start", 8000)):
            changed = doc.members[m.id]
            self.assertEqual((getattr(changed, edge), member_time_sources(changed)[edge]), (value, "tool"))
        self.assertEqual(member_time_sources(doc.members[manual.id])["end"], "manual")
        self.assertEqual(self.flicker_issues(), [])

    def test_flicker_protects_legacy_and_manual_edges_in_any_lane(self):
        p = self.member("legacy", "dialogue", (1000, 1990), lane="original", extra={"time_manual": True})
        self.group("legacy", (1000, 2000), members=[self.member("legacy", "dialogue", (1000, 2000)), p])
        self.group("manual", (2040, 3000), extra={"time_src": {"start": "manual"}})
        self.group("legacy-only", (4000, 5000), extra={"time_manual": True})
        self.group("can-move", (5060, 6000))
        result = self.run_rule("flicker")
        note, = result.notes
        self.assertEqual((note["row"], note["reason"], note["previous_row"], note["gap_ms"]),
                         (2, "两边都是手调", 1, 40))
        change, = result.changes
        self.assertEqual((change["row"], change["set"]), (4, {"start": 5000}))
        self.apply(result)
        self.assertEqual([(i.row, i.detail["gap_ms"]) for i in self.flicker_issues()], [(2, 40)])

    def test_flicker_two_lanes_join_in_one_group_change(self):
        for gid, times in (("before", (1000, 2000)), ("after", (2040, 3000))):
            self.group(gid, times, members=[self.member(gid, "dialogue", times, lane=lane)
                                            for lane in ("original", "translation")])
        issue, = self.flicker_issues()
        self.assertEqual(set(issue.detail["lanes"]), {"original", "translation"})
        result = self.run_rule("flicker")
        change, = result.changes
        self.assertEqual(change["set"], {"end": 2040})
        self.assertEqual(result.notes, [])
        self.apply(result)
        self.assertEqual(self.flicker_issues(), [])

    def test_flicker_different_lane_targets_need_review(self):
        self.group("before", (1000, 2000), members=[
            self.member("before", "dialogue", (1000, 2000), lane=lane) for lane in ("translation", "original")
        ])
        self.group("after", (2040, 3000), members=[self.member("after", "dialogue", (2040, 3000)),
                                                  self.member("after", "top", (2050, 3000), lane="original")])
        result = self.run_rule("flicker")
        self.assertEqual(result.changes, [])
        self.assertEqual([n["reason"] for n in result.notes], ["两栏时间不同，请手动处理"])

    def test_flicker_targets_one_lane_when_group_edge_is_split(self):
        cn = self.member("before", "dialogue", (1000, 2000))
        jp = self.member("before", "dialogue", (1000, 2200), lane="original")
        comment = self.member("comment", "comment", (1000, 3000), extra={"time_manual": True})
        comment.group = "before"
        self.group("before", (1000, 2200), members=[cn, jp, comment])
        self.group("after", (2040, 3000))
        result = self.run_rule("flicker")
        change, = result.changes
        self.assertEqual(change["set"], {"end": 2040, "time_target": "translation"})
        self.assertEqual(result.notes, [])
        doc = self.apply(result)
        self.assertEqual((doc.members[cn.id].end, member_time_sources(doc.members[cn.id])["end"]), (2040, "tool"))
        self.assertEqual((doc.members[jp.id].end, doc.members[comment.id].end), (2200, 3000))
        self.assertEqual(self.flicker_issues(), [])

    def test_flicker_refuses_new_overlap_or_short_gap_in_unflagged_lane(self):
        for index, start in enumerate((2000, 2110)):
            base = 4000 * index
            gid, times = f"before-{index}", (base + 1000, base + 2000)
            self.group(gid, times, members=[self.member(gid, "dialogue", times, lane=lane)
                                            for lane in ("translation", "original")])
            self.group(f"after-{index}", (base + 2040, base + 3000))
            self.group(f"other-lane-{index}", (base + start, base + 3100), lane="original")
        result = self.run_rule("flicker")
        self.assertEqual(result.changes, [])
        self.assertEqual([(n["row"], n["reason"]) for n in result.notes],
                         [(2, "接上后会和别的行重叠或留下短空隙"), (5, "接上后会和别的行重叠或留下短空隙")])

    def test_flicker_25_fps_excludes_boundary_and_touch(self):
        self.episode.data["media"]["video"] = {"path": "missing.mkv", "geometry": {"fps": "25/1"}}
        self.group("start", (1000, 2000))
        self.group("exact-limit", (2080, 3000))
        self.group("touch", (3000, 4000))
        self.group("within-limit", (4070, 5000))
        self.group("past-limit", (5090, 6000))
        issue, = self.flicker_issues()
        self.assertEqual((issue.row, issue.detail["limit_ms"]), (4, 80))
        result = self.run_rule("flicker")
        self.assertEqual([(c["row"], c["set"]) for c in result.changes], [(3, {"end": 4070})])
        self.assertEqual(result.notes, [])
        self.apply(result)
        self.assertEqual(self.flicker_issues(), [])

    def test_flicker_competing_values_for_same_edge_become_notes(self):
        times = (1000, 2000)
        self.group("before", times, members=[self.member("before", "dialogue", times, lane=lane)
                                              for lane in ("translation", "original")])
        self.group("after-trans", (2040, 3000))
        self.group("after-orig", (2050, 3000), lane="original")
        result = self.run_rule("flicker")
        self.assertEqual(result.changes, [])
        self.assertEqual([(n["row"], n["reason"], n["conflict_edge"], n["conflict_values"]) for n in result.notes],
                         [(2, "与其他建议改同一端", "end", [2040, 2050]),
                          (3, "与其他建议改同一端", "end", [2040, 2050])])

    def test_flicker_alt_conflict_keeps_alt_change(self):
        self.group("before", (1000, 2000))
        self.group("alt", (1900, 3000), role="alt", lane="original", extra={"time_src": {"start": "manual"}})
        self.group("after", (2040, 3000), role="top")
        result = self.run_rule("alt", "flicker")
        self.assertEqual([(c["id"], c["set"]) for c in result.changes],
                         [("alt-S01E01-1-time", {"end": 1900}), ("alt-S01E01-2-pos", {"position": "bottom"})])
        note, = result.notes
        self.assertEqual((note["row"], note["reason"], note["conflict_change"]),
                         (3, "与其他建议改同一端", "alt-S01E01-1-time"))
        self.apply(result)

    def test_flicker_checks_contact_after_alt_moves_other_side_of_pair(self):
        self.group("before", (1000, 2000))
        self.group("other-lane", (1800, 2100), lane="original", extra={"time_src": {"end": "manual"}})
        self.group("after", (2040, 3400), members=[
            self.member("after", "alt", (2040, 3400), lane=lane) for lane in ("translation", "original")
        ])
        single, = self.run_rule("flicker").changes
        self.assertEqual(single["set"], {"end": 2040})
        result = self.run_rule("alt", "flicker")
        change, = result.changes
        self.assertEqual(change["set"], {"start": 2100, "position": "bottom"})
        note, = result.notes
        self.assertEqual(note["reason"], "接上后会和别的行重叠或留下短空隙")
        self.apply(result)

    def test_punct_scope_counts_affected_sign_members_and_caps_rows(self):
        times = (1000, 2000)
        for index in range(12):
            self.group(f"sign-{index}", times, kind="sign", role="sign", text="画面文字。")
        self.group("unaffected", times, kind="sign", role="sign", text="画面文字")
        self.group("hidden", times, kind="sign", role="sign", text="隐藏。", hidden=True)
        self.group("original", times, kind="sign", role="sign", text="原文。", lane="original")
        self.group("dialogue", times, text="对白。")
        punctuation = {"period": True, "scope_chars": ["dialogue"], "scope_fonts": ["other"]}
        self.episode.data["settings"] = {"display": {"punctuation": {"translation": punctuation}}}

        result = self.run_rule("punct_scope")
        self.assertEqual(result.changes, [])
        note, = result.notes
        self.assertEqual((note["kind"], note["rule"], note["episode"], note["group"], note["row"], note["count"]),
                         ("info", "punct_scope", self.episode.id, "sign-0", 1, 12))
        self.assertEqual(note["rows"], list(range(1, 11)))
        self.assertEqual(note["settings"], ["settings.display.punctuation.translation.scope_chars"])

        punctuation["scope_chars"].append("other")
        self.assertEqual(self.run_rule("punct_scope").notes, [])

    def test_punct_scope_font_only_change(self):
        self.group("sign", (1000, 2000), kind="sign", role="sign", text="疑问？")
        punctuation = {"fonts": {"question": "另一款字体"}, "scope_chars": ["other"], "scope_fonts": ["dialogue"]}
        self.episode.data["settings"] = {"display": {"punctuation": {"translation": punctuation}}}
        note, = self.run_rule("punct_scope").notes
        self.assertEqual(note["rows"], [1])
        self.assertEqual(note["settings"], ["settings.display.punctuation.translation.scope_fonts"])
        punctuation["scope_fonts"].append("other")
        self.assertEqual(self.run_rule("punct_scope").notes, [])

    def test_variant_checks_both_export_directions_and_visible_translation_only(self):
        times = (1000, 2000)
        simplified = self.group("rare", times, text="茍貍茍")
        traditional = self.group("unconverted", times, kind="sign", role="sign", text="们们")
        self.group("converted", times, text="们")
        self.group("plain", times, text="普通文本 ABC")
        self.group("hidden", times, text="茍", hidden=True)
        self.group("original", times, lane="original", text="貍")
        self.episode.data["settings"] = {"display": {"zh_scope": {"sign": False}}}

        result = self.run_rule("variant")
        self.assertEqual(result.changes, [])
        self.assertEqual([(note["kind"], note["rule"], note["member"], note["row"], note["direction"], note["chars"])
                          for note in result.notes],
                         [("info", "variant", simplified.id, 1, "simplified", ["茍", "貍"]),
                          ("info", "variant", traditional.id, 2, "traditional", ["们"])])

    def test_default_rules_share_one_ordered_changeset(self):
        self.group("alt", (500, 1000), role="alt")
        cn, _ = self.strong("pair")
        self.episode.save()
        project = ReadOnlyProject.open(self.project.root)
        result = suggest(project, [self.episode.id])
        self.assertEqual([c["id"] for c in result.changes], ["alt-S01E01-1-pos", "top-S01E01-2-cn"])
        doc = self.apply(result)
        self.assertEqual(doc.members[cn.id].overrides, {"i": True})
        self.assertNotIn("source_style", doc.members[cn.id].extra)

    def test_alt_japanese_split_score_wins_before_duration(self):
        first = self.group("first", (1000, 2150), lane="original", text="いつから")
        second = self.group("second", (2000, 4000), role="alt", lane="original", text="そうだった")
        self.add_source_runs(self.episode, [(first, (1000, 2030), "", False),
                                            (second, (1750, 3800), "", False)], lane="original")
        result = self.run_rule("alt")
        self.assertEqual(result.changes[0]["set"], {"end": 2000})
        self.assertEqual([c["confidence"] for c in result.changes], ["high", "high"])
        self.assertIn("与日文原轴一致", result.changes[1]["reason"])
        self.apply(result)

    def test_alt_movement_and_overlap_limits_are_inclusive(self):
        for i, (overlap, split) in enumerate(((250, False), (251, False), (500, True))):
            base = i * 10000
            first = self.group(f"before-{i}", (base + 1000, base + 2000 + overlap), lane="original")
            second = self.group(f"alt-{i}", (base + 2000, base + 4000), role="alt", lane="original",
                                extra={"time_src": {"start": "manual"}})
            if split:
                self.add_source_runs(self.episode, [(first, (base + 1000, base + 2060), "", False),
                                                    (second, (base + 2020, base + 4000), "", False)], lane="original")
        result = self.run_rule("alt")
        self.assertEqual([(c["row"], c["set"]) for c in result.changes],
                         [(1, {"end": 2000}), (2, {"position": "bottom"}),
                          (5, {"end": 22000}), (6, {"position": "bottom"})])
        self.assertEqual([n["row"] for n in result.notes], [4])
        self.assertEqual(result.changes[-1]["confidence"], "high")
        self.apply(result)

    def test_alt_duration_800_ms_or_at_least_90_percent_and_500_ms(self):
        for i, (start, alt_start) in enumerate(((1000, 1800), (1000, 1799), (1400, 1940),
                                                 (1400, 1939), (1450, 1950), (1450, 1949))):
            base = i * 10000
            self.group(f"before-{i}", (base + start, base + 2000))
            self.group(f"alt-{i}", (base + alt_start, base + 3300), role="alt",
                       extra={"time_src": {"start": "manual"}})
        result = self.run_rule("alt")
        self.assertEqual([c["row"] for c in result.changes], [1, 2, 5, 6, 9, 10])
        self.assertEqual([n["row"] for n in result.notes], [4, 8, 12])
        self.apply(result)

    def test_alt_reading_rate_uses_first_translation_or_original_and_reference_punctuation(self):
        for i, (lane, count) in enumerate((("translation", 9), ("translation", 10), ("original", 13), ("original", 14))):
            base = i * 10000
            self.group(f"before-{i}", (base + 1000, base + 2200), lane=lane, text="字" * count + "、…！ ")
            self.group(f"alt-{i}", (base + 2000, base + 3500), role="alt",
                       extra={"time_src": {"start": "manual"}})
        result = self.run_rule("alt")
        self.assertEqual([c["row"] for c in result.changes], [1, 2, 5, 6])
        self.assertEqual([(n["row"], n["options"][0]["cps"][0]) for n in result.notes], [(4, 10), (8, 14)])
        self.assertIn("提前结束后为 1000", result.notes[0]["reason"])
        self.apply(result)

    def test_alt_respects_edge_sources_and_legacy_timing(self):
        for i, extra in enumerate(({"time_src": {"end": "manual"}}, {"time_src": {"end": "adopted"}},
                                   {"time_manual": True}, {"time_src": {"end": "tool"}, "time_manual": True})):
            base = i * 10000
            self.group(f"before-{i}", (base + 1000, base + 2150), extra=extra)
            self.group(f"alt-{i}", (base + 2000, base + 3600), role="alt",
                       extra={"time_src": {"start": "adopted"}})
        result = self.run_rule("alt")
        self.assertEqual([n["row"] for n in result.notes], [2, 4, 6])
        self.assertEqual([c["row"] for c in result.changes], [7, 8])
        self.apply(result)

    def test_alt_retime_requires_group_time_to_equal_speech_time(self):
        before = self.member("before", "dialogue", (1000, 2150))
        sign = self.member("before", "sign", (900, 2150), lane="original")
        self.group("before", (900, 2150), members=[before, sign])
        self.group("alt", (2000, 3600), role="alt", extra={"time_src": {"start": "adopted"}})
        result = self.run_rule("alt")
        self.assertEqual(result.changes, [])
        self.assertEqual(result.notes[0]["row"], 2)

    def test_alt_protects_interior_member_edges_and_per_member_duration(self):
        for i, (start, extra) in enumerate(((1300, {"time_src": {"end": "manual"}}), (2000, {}))):
            base = i * 10000
            cn = self.member(f"before-{i}", "dialogue", (base + 1000, base + 2150))
            jp = self.member(f"before-{i}", "dialogue", (base + start, base + 2100), lane="original", extra=extra)
            self.group(f"before-{i}", (cn.start, cn.end), members=[cn, jp])
            self.group(f"alt-{i}", (base + 2000, base + 3600), role="alt",
                       extra={"time_src": {"start": "manual"}})
        result = self.run_rule("alt")
        self.assertEqual(result.changes, [])
        self.assertEqual([n["row"] for n in result.notes], [2, 4])

    def test_alt_shared_edge_has_a_single_owner_and_dependency(self):
        first = self.group("first", (1000, 2150), role="alt")
        second = self.group("second", (2000, 3600), role="alt")
        result = self.run_rule("alt")
        first_change, second_change = result.changes
        self.assertEqual(first_change["requires"], ["alt-S01E01-2-pos"])
        self.assertEqual(second_change["set"], {"position": "bottom", "start": 2150})
        self.apply(result)
        self.assertEqual((first.role, first.end, second.role, second.start), ("dialogue", 2150, "dialogue", 2150))

    def test_alt_conflicting_retime_reports_earlier_candidate(self):
        self.group("before", (1000, 2200))
        for i, start in enumerate((2000, 2050)):
            gid = f"alt-{i}"
            times = (start, 3500 + 100 * i)
            alt = self.member(gid, "alt", times, extra={"time_src": {"start": "manual"}})
            top = self.member(gid, "top", times, lane="original")
            self.group(gid, times, members=[alt, top])
        result = self.run_rule("alt")
        self.assertEqual([c["id"] for c in result.changes], ["alt-S01E01-1-time", "alt-S01E01-2-pos"])
        self.assertEqual(result.changes[0]["set"], {"end": 2000})
        note, = result.notes
        self.assertEqual((note["row"], note["conflict_row"], note["reason"]), (3, 2, "与第 2 行的建议冲突"))
        self.apply(result)

    def test_alt_position_respects_source_positioned_members(self):
        m = self.group("positioned", (1000, 2000), role="alt")
        self.add_source_runs(self.episode, [(m, (1000, 2000), r"{\pos(960,200)}", False)])
        result = self.run_rule("alt")
        self.assertEqual(result.changes, [])
        self.assertIn("原字幕定位", result.notes[0]["reason"])


if __name__ == "__main__":
    unittest.main()
