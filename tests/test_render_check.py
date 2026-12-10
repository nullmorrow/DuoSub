"""Render checks exercised on release ASS from temporary, synthetic projects."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from subkit.ass import AssDocument, Event, Style
from subkit.core import fontcheck, render_check
from subkit.core.readonly import ReadOnlyEpisode
from subkit.core.merge import runs_of_event
from subkit.core.render_check import RenderCheckError, RenderCheckSettings, check_episode
from subkit.core.workspace import Project
from subkit.model.document import Annotation, Document, Group, Member, Run
from subkit.model.serialize import document_to_json
from subkit.proc import CancelledError
from tests.test_duosub_cli import _cli, _project_files


_TIMING = ("reading_speed", "short_duration", "flicker_gap")


class RenderCheckTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        template = AssDocument()
        template.styles = [Style.new("Default"), Style.new("ED.JP", BorderStyle=3),
                           Style.new("Wide", Fontsize=80), Style.new("Lane", Fontsize=80),
                           Style.new("Other", Fontname="Courier New")]
        self.project = Project.create(self.folder / "检查.DuoSub", "检查", template_text=template.serialize())
        self.episode = self.project.add_episode("S01E04", number=4)
        self.episode.document = Document(self.episode.id)

    def add(self, text, start=1000, end=1500, *, lane="translation", role="dialogue", kind="dialogue",
            style="Default", effect="", hidden=False, episode=None, group=None):
        episode = episode or self.episode
        doc = episode.document
        row = len(doc.members) + 1
        mid, gid = f"m_{row}", group or f"g_{row}"
        run = Run(text, ins=f"i_{row}", b=len(text))
        member = Member(mid, gid, "zh-Hant" if lane == "translation" else "ja", lane, role,
                        start, end, style=style, effect=effect, runs=[run])
        if group is None:
            doc.groups.append(Group(gid, kind=kind, members=[mid], flags=["hidden"] if hidden else []))
        else:
            next(existing for existing in doc.groups if existing.id == gid).members.append(mid)
        doc.members[mid] = member
        return member

    def test_timing_thresholds_round_export_times_and_skip_songs_hidden_and_drawings(self):
        self.add(r"{\i1}甲、乙 A2 かな{\i0}\N", 1004, 1494, role="alt")
        self.add("甲乙", 1534, 2034, role="top")
        self.add("この長い字幕", 1004, 1494, lane="original")
        self.add("歌詞打拍", 2050, 2200, kind="song")
        self.add("隱藏行", 2050, 2200, hidden=True)
        self.add(r"{\p1}m 0 0 l 9 0 9 9{\p0}", 3000, 3100)
        self.add("無顯示時間", 4000, 4004)
        self.add("特效畫面字", 5000, 5100, role="sign", kind="sign")
        issues = check_episode(self.episode, kinds=_TIMING)
        self.assertEqual([(issue.row, issue.kind) for issue in issues],
                         [(1, "reading_speed"), (1, "short_duration"), (2, "flicker_gap"), (3, "short_duration")])
        speed, short, flicker, _original = issues
        self.assertEqual(speed.detail["lanes"]["translation"]["characters"], 6)
        self.assertEqual(short.detail["lanes"]["translation"]["duration_ms"], 490)
        self.assertEqual(flicker.detail["gap_ms"], 40)
        self.assertEqual(flicker.detail["fps"], "24000/1001")
        self.assertEqual(flicker.detail["previous_group"], "g_1")
        self.assertTrue(all(issue.direction is None and issue.severity == "warn" for issue in issues))
        settings = RenderCheckSettings(cps_zh=30, cps_ja=5, min_duration_ms=480, flicker_gap_frames=0)
        self.assertEqual([(issue.row, issue.kind) for issue in check_episode(self.episode, kinds=_TIMING, settings=settings)],
                         [(3, "reading_speed")])

    def test_reading_speed_and_minimum_duration_are_strict(self):
        self.add("甲乙丙丁", 1000, 1500)
        settings = RenderCheckSettings(cps_zh=8)
        self.assertEqual(check_episode(self.episode, kinds=_TIMING, settings=settings), [])

    def test_flicker_uses_same_lane_and_keeps_overlapping_coverage(self):
        self.add("長句", 1000, 3000)
        self.add("短句", 1500, 1600)
        self.add("別欄", 1610, 1920, lane="original")
        self.add("仍有字幕", 1630, 2000)
        self.add("等四十毫秒", 3040, 3540)
        self.add("緊接著", 3540, 4000)
        self.add("再等三十毫秒", 4030, 4500)
        self.episode.data["media"]["video"] = {"path": "missing.mkv", "geometry": {"fps": "50"}}
        issues = check_episode(self.episode, kinds=["flicker_gap"])
        self.assertEqual([(issue.row, issue.detail["gap_ms"]) for issue in issues], [(7, 30)])
        self.assertEqual(issues[0].detail["limit_ms"], 40)

    def test_timing_groups_keep_both_lanes_and_use_smallest_gap(self):
        self.add("123456", 1000, 1400)
        self.add("1234567", 1000, 1410, lane="original", group="g_1")
        self.add("next", 1470, 2200)
        self.add("next", 1440, 2200, lane="original", group="g_3")
        speed, short, gap = check_episode(self.episode, kinds=_TIMING, settings=RenderCheckSettings(cps_ja=9))
        self.assertEqual([i.kind for i in (speed, short, gap)], list(_TIMING))
        self.assertEqual((speed.member, short.member, gap.member), ("m_1", "m_1", "m_3"))
        self.assertEqual(speed.detail["lanes"]["original"]["characters"], 7)
        self.assertEqual(short.detail["lanes"]["translation"]["duration_ms"], 400)
        self.assertEqual(short.detail["lanes"]["original"]["duration_ms"], 410)
        self.assertEqual(gap.detail["lanes"], {"translation": {"gap_ms": 70}, "original": {"gap_ms": 30}})
        self.assertIn("间隔 30 毫秒", gap.summary)

    def test_flicker_probes_metadata_without_show_frames(self):
        self.add("前句", 1000, 1500)
        self.add("後句", 1550, 2000)
        video = self.folder / "video.mp4"
        video.touch()
        self.episode.data["media"]["video"] = {"path": str(video), "geometry": {"width": 1920, "height": 1080}}
        payload = b'{"streams":[{"avg_frame_rate":"0/0","r_frame_rate":"60/1"}]}'
        with patch("subkit.core.render_check.KillableRun.run", return_value=CompletedProcess([], 0, payload, b"")) as invoke:
            self.assertEqual(check_episode(self.episode, kinds=["flicker_gap"]), [])
        command = invoke.call_args.args[0]
        self.assertEqual(command[0], "ffprobe")
        self.assertNotIn("-show_frames", command)
        self.assertIn("stream=avg_frame_rate,r_frame_rate", command)

    def test_bad_combo_one_per_style_with_first_export_row(self):
        self.add(r"{\k50}普通卡拉 OK", style="Default", kind="song", role="song")
        self.add("盒子但沒有 K 軸", style="ED.JP", start=0, end=800)
        self.add(r"{\K50}歌詞", style="ED.JP", kind="song", role="song", start=4000, end=4600)
        self.add(r"{\kf50\ko10}歌詞", style="ED.JP", kind="song", role="song", start=2000, end=2600)
        self.add(r"{\k50}隱藏歌詞", style="ED.JP", kind="song", role="song", hidden=True)
        issues = check_episode(self.episode, kinds=["bad_combo"])
        self.assertEqual(len(issues), 1)
        issue = issues[0]
        self.assertEqual((issue.row, issue.member, issue.direction, issue.start), (3, "m_3", None, 4000))
        self.assertEqual(issue.detail, {"style": "ED.JP", "line_count": 2})

    def test_font_report_uses_character_and_run_family_in_each_direction(self):
        self.add(r"{\fnArial}茍{\rOther}貍{\fnFakeFont}缺", kind="song", role="song")
        self.add("茍貍", style="Other")
        self.add("貍", style="Default", hidden=True)
        self.add("貍", style="Default")
        good = fontcheck.FontCheck(ran=True)
        bad = fontcheck.FontCheck(ran=True, missing={"FAKEFONT": []},
                                  gaps={"Arial": ("茍", [])},
                                  undrawable={"Courier New": ("貍", [])})
        with patch.object(fontcheck, "check_fonts", side_effect=[good, bad]) as probe:
            issues = check_episode(self.episode, kinds=["missing_glyph"])
        self.assertEqual(probe.call_count, 2)
        self.assertEqual([(issue.row, issue.group, issue.member, issue.direction, issue.severity) for issue in issues],
                         [(1, "g_1", "m_1", "simplified", "error"), (2, "g_2", None, "simplified", "error")])
        self.assertEqual(issues[0].detail, {"missing_font": {"FakeFont": "缺"},
                                           "gaps": {"Arial": "茍"},
                                           "undrawable": {"Courier New": "貍"}})
        self.assertEqual(issues[1].detail, {"style": "Other", "font": "Courier New",
                                           "chars": "貍", "line_count": 1, "rows": [2], "groups": ["g_2"]})

    def test_font_aggregation_limits_rows_and_displays_special_characters(self):
        special = "甲 " + chr(0xE4CA) + chr(0xF0001) + chr(0x100001) + chr(0x200B) + chr(0x034F)
        for row in range(52):
            self.add(special, 2000 - 10 * row, 3000)
        inline = self.add(special)
        inline.overrides["fn"] = "Arial"
        result = fontcheck.FontCheck(ran=True, gaps={"Arial": (special, [])},
                                     undrawable={"Arial": ("甲", [])})
        with patch.object(fontcheck, "check_fonts", return_value=result):
            issues = check_episode(self.episode, directions=["traditional"], kinds=["missing_glyph"])
        gaps, undrawable, member = issues
        self.assertEqual((gaps.member, gaps.row, gaps.start), (None, 1, 2000))
        self.assertEqual(gaps.detail["line_count"], 52)
        self.assertEqual(gaps.detail["rows"], list(range(1, 51)))
        self.assertEqual(gaps.detail["groups"], [f"g_{n}" for n in range(1, 51)])
        self.assertEqual(gaps.detail["chars"], special)
        self.assertEqual(undrawable.detail["chars"], "甲")
        self.assertIn("无法显示", undrawable.summary)
        self.assertEqual(member.member, inline.id)
        for code in ("0020", "E4CA", "F0001", "100001", "200B", "034F"):
            self.assertIn("U+" + code, gaps.summary)
            self.assertIn("U+" + code, member.summary)

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg with libass")
    def test_real_libass_reports_missing_glyphs_and_ignores_hidden_groups(self):
        self.add("normal text")
        self.add("missing " + chr(0x10FFFF), start=2000, end=2500)
        self.add("hidden " + chr(0x10FFFF), hidden=True)
        issues = check_episode(self.episode, kinds=["missing_glyph"])
        self.assertEqual([(issue.row, issue.direction) for issue in issues], [(2, "simplified"), (2, "traditional")])
        self.assertTrue(all(chr(0x10FFFF) in issue.detail["chars"] for issue in issues))

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg with libass")
    def test_real_libass_banner_and_scroll_use_unwrapped_export_extent(self):
        text = "W" * 16
        self.add(text, 1000, 7000, style="Wide", effect="Banner;12;0;270", kind="sign", role="sign")
        self.add(text, 1000, 7000, style="Wide", effect="Banner;4;0;270", kind="sign", role="sign")
        self.add(r"W\NW\NW\NW", 1000, 7000, style="Wide", effect="Scroll up;0;600;100", kind="song", role="song")
        self.add(r"W\NW\NW\NW", 1000, 7000, style="Wide", effect="Scroll down;0;600;4", kind="sign", role="sign")
        self.add(text, 1000, 7000, style="Wide", effect="Banner;0", kind="sign", role="sign")
        self.add(text, 1000, 7000, style="Wide", effect="Banner;12;0;270", hidden=True)
        self.add(r"{\fs80}" + "W" * 5, 1000, 1100, effect="Banner;12.9", kind="sign", role="sign")
        issues = check_episode(self.episode, directions=["simplified"], kinds=["scroll_unfinished"])
        self.assertEqual([issue.row for issue in issues], [1, 3, 7])
        self.assertEqual([issue.detail["delay_ms_per_px"] for issue in issues], [12, 100, 12])
        for issue in issues:
            self.assertGreater(issue.detail["extent_px"], issue.detail["distance_px"])
            self.assertGreater(issue.detail["approx_chars"], 0)

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg with libass")
    def test_scroll_exact_distance_passes_and_one_centisecond_less_fails(self):
        member = self.add("Wide", 1000, 1010, style="Wide", effect="Banner;20", kind="sign", role="sign")
        options = {"directions": ["traditional"], "kinds": ["scroll_unfinished"]}
        first, = check_episode(self.episode, **options)
        duration = first.detail["extent_px"] * 20
        self.assertEqual(duration % 10, 0)
        member.end = member.start + int(duration)
        self.assertEqual(check_episode(self.episode, **options), [])
        member.end -= 10
        short, = check_episode(self.episode, **options)
        self.assertEqual(short.detail["missing_px"], 0.5)

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg with libass")
    def test_scroll_uses_scaled_source_effect_and_unscaled_manual_effect(self):
        source_ass = self.project.template()
        source_ass.set_info("PlayResX", 640)
        source_ass.set_info("PlayResY", 360)
        source_ass.events = [Event(start=100, end=700, style="Wide", effect="Banner;12;0;90", text="W" * 16)]
        path = self.folder / "source.ass"
        source_ass.save(path)
        source = self.episode.add_source(path, lang="ja", lane="original")
        inherited = self.add("unused", 1000, 7000, style="Wide", effect="Banner;12;0;90", kind="sign", role="sign")
        inherited.runs = runs_of_event(source, 0)
        manual = self.add("W" * 16, 1000, 7000, style="Wide", effect="Banner;12;0;270", kind="sign", role="sign")
        issues = check_episode(self.episode, kinds=["scroll_unfinished"])
        self.assertEqual({issue.direction for issue in issues}, {"traditional", "simplified"})
        self.assertEqual([issue.member for issue in issues], [manual.id, manual.id])

    def geometry(self, *kinds, **options):
        return check_episode(self.episode, directions=["traditional"], kinds=kinds, **options)

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg with libass")
    def test_out_of_frame_checks_move_ends_and_skips_scroll_hidden_and_drawing(self):
        self.add(r"{\an7\pos(-30,100)}Wide")
        self.add(r"{\an7\move(300,100,1930,100)}Wide", kind="song", role="song")
        self.add(r"{\an7\move(-100,100,300,100)}Wide")
        self.add(r"{\an7\pos(400,100)}Wide")
        self.add(r"{\an7\pos(-300,100)}Wide", effect="Banner;5")
        self.add(r"{\an7\pos(-300,100)}Wide", hidden=True)
        self.add(r"{\an7\pos(-300,100)\p1}m 0 0 l 100 0 100 100{\p0}")
        self.add(r"{\an7\pos(300,1150)}Wide")
        issues = self.geometry("out_of_frame")
        self.assertEqual([(i.row, set(i.detail["positions"])) for i in issues],
                         [(1, {"start"}), (2, {"end"}), (3, {"start"}), (8, {"start"})])
        self.assertTrue(all(i.severity == "error" for i in issues))
        self.assertTrue((self.project.cache_dir / "render.sqlite3").is_file())

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg with libass")
    def test_out_of_frame_threshold_is_strict_at_two_pixels(self):
        self.add(r"{\an7\pos(-30,100)}Wide")
        measured, = self.geometry("out_of_frame")
        over = measured.detail["positions"]["start"]["outside_px"]
        for delta, count in ((over - 2, 0), (over - 3, 1)):
            with self.subTest(delta=delta):
                self.episode.document.members["m_1"].overrides.update(an=7, pos=[-30 + delta, 100])
                self.assertEqual(len(self.geometry("out_of_frame")), count)

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg with libass")
    def test_overlap_and_stack_separate_positioned_lines_and_alignment(self):
        self.add(r"{\an7\pos(300,100)}Wide", 1000, 1350)
        self.add(r"{\an7\pos(300,100)}Wide", 1230, 1500, kind="song", role="song")
        self.add(r"{\an7\pos(300,100)}Wide", 1390, 1750)  # 110 ms
        self.add(r"{\an7\pos(600,100)}Wide", 1000, 1400)
        self.add("Wide", 2000, 2350)
        self.add("Wide", 2200, 2500)
        self.add(r"{\an8}Wide", 2200, 2500)
        self.add("Wide", 2200, 2500, kind="song", role="song")
        self.add("Wide", 2200, 2500, effect="Scroll up;0;500;2")
        issues = self.geometry("overlap", "stack")
        self.assertEqual([(i.row, i.kind, i.detail["other_row"], i.detail["overlap_ms"]) for i in issues],
                         [(2, "overlap", 1, 120), (6, "stack", 5, 150)])
        self.assertEqual(self.geometry("overlap", "stack",
                                       settings=RenderCheckSettings(overlap_px=100)), [])
        self.assertEqual(self.geometry("overlap", "stack",
                                       settings=RenderCheckSettings(overlap_ms=151)), [])

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg with libass")
    def test_overlap_skips_related_layers_ruby_and_gloss(self):
        self.add(r"{\an7\pos(300,100)}Wide")
        self.add(r"{\an7\pos(300,100)}Wide", group="g_1")
        self.add(r"{\an7\pos(300,100)}Wide", style="Default.Ruby")
        self.add(r"{\an7\pos(300,100)}Wide", style="Default.Gloss")
        self.add(r"{\an7\pos(300,100)\p1}m 0 0 l 100 0 100 100{\p0}")
        self.add(r"{\an7\pos(300,100)}Wide", hidden=True)
        same = self.add(r"{\an7\pos(300,100)}Wide", 3000, 3500)
        ass, report = self.episode.build_export()
        # Exercise both imported ruby and owned gloss, plus a duplicate member
        # attributed to another group by a layered export.
        self.assertEqual(ass.events[2].style, "Default.Ruby")
        report.owners[3]["kind"] = "gloss"
        event, owner = next((event, owner) for event, owner in zip(ass.events, report.owners)
                            if owner["member"] == same.id)
        ass.events.append(event.copy(layer=event.layer + 1))
        report.owners.append({**owner, "group": "g_3"})
        with patch.object(ReadOnlyEpisode, "build_export", return_value=(ass, report)):
            self.assertEqual(self.geometry("overlap", "stack"), [])

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg with libass")
    def test_generated_ruby_with_matching_times_compares_against_another_group(self):
        base = self.add(r"{\an7\pos(300,200)}Wide", lane="original")
        self.add(r"{\an7\pos(300,100)}Wide")
        ass, report = self.episode.build_export()
        ass.events.append(ass.events[1].copy(style="Default.Ruby"))
        report.owners.append({"kind": "ruby", "member": base.id, "group": base.group})
        with patch.object(ReadOnlyEpisode, "build_export", return_value=(ass, report)):
            issue, = self.geometry("overlap")
        self.assertEqual((issue.row, issue.summary), (2, "与第 1 行的振假名互压"))

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg with libass")
    def test_overlap_reports_push_into_own_translation_and_left_behind_ruby(self):
        template = self.project.template()
        template.styles.extend([
            Style.new("Song", Fontname="Arial", Alignment=2, MarginV=18),
            Style.new("JP", Fontname="Arial", Alignment=2, MarginV=2),
            Style.new("JP.Ruby", Fontname="Arial", Fontsize=24),
            Style.new("CN", Fontname="Arial", Alignment=2, MarginV=73),
        ])
        self.project.template_path().write_text(template.serialize(), encoding="utf-8")
        # A short initial overlap still pushes the JP line for its full duration.
        self.add("Wide", 1000, 1460, style="Song", lane="original", kind="song", role="song")
        jp = self.add("Wide", 1350, 2500, style="JP", lane="original")
        cn = self.add("Wide", 1350, 2500, style="CN", group=jp.group)
        cn.layer = 1
        self.add("Wide", 1500, 2000, style="Song", lane="original", kind="song", role="song")
        for n in range(2):
            aid = f"ruby_{n}"
            self.episode.document.annotations[aid] = Annotation(
                aid, "ruby", jp.id, [{"ins": jp.runs[0].ins, "a": n * 2, "b": n * 2 + 2}],
                "Wi" if n == 0 else "de", "Ruby", status="confirmed",
            )
        issues = self.geometry("overlap", "stack")
        self.assertEqual([(i.row, i.member, i.kind, i.severity, i.summary) for i in issues], [
            (2, jp.id, "overlap", "error", "被第 1 行推开后与本行的译文互压"),
            (2, jp.id, "overlap", "error", "被第 1 行推开，和自己的振假名分开"),
            (3, "m_4", "overlap", "error", "与第 2 行的振假名互压"),
        ])
        covered, separated, later = issues
        self.assertEqual(covered.detail["other_member"], cn.id)
        self.assertEqual(covered.detail["pushed_by_row"], 1)
        self.assertLess(covered.detail["shift_px"], 0)
        self.assertEqual(separated.detail, {"pushed_by_row": 1, "shift_px": covered.detail["shift_px"],
                                            "annotation_kind": "ruby"})
        self.assertEqual((later.detail["other_member"], later.detail["overlap_ms"]), (jp.id, 500))
        self.assertEqual(self.geometry("stack"), [])
        # A push no larger than overlap_px leaves the furigana where it visibly belongs.
        shift = abs(covered.detail["shift_px"])
        summaries = [i.summary for i in self.geometry("overlap", settings=RenderCheckSettings(overlap_px=shift))]
        self.assertNotIn("被第 1 行推开，和自己的振假名分开", summaries)

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg with libass")
    def test_collision_measurement_failure_is_reported_and_pair_checks_share_the_layout(self):
        self.add("Wide")
        with patch.object(render_check, "build_collision_events", side_effect=RuntimeError("collision probe failed")) as build:
            self.assertEqual(self.geometry("out_of_frame"), [])
            build.assert_not_called()
            with self.assertRaisesRegex(RenderCheckError, "collision probe failed"):
                self.geometry("overlap", "stack")
            build.assert_called_once()

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg with libass")
    def test_wrap_uses_hard_break_widths_margins_and_no_wrap(self):
        self.add(r"{\fs80}WWW WWW WWW\NWWW WWW WWW", style="Wide")
        self.add(r"{\q2}WWW WWW WWW\NWWW WWW WWW", style="Wide")
        self.add(r"A\NB\NC")
        self.add(r"A\NB")
        self.add(r"A\NB\NC", kind="song", role="song")
        self.add(r"A\NB\NC", effect="Banner;4")
        ass, report = self.episode.build_export()
        for event in ass.events[:2]:
            event.margin_l = event.margin_r = 740
        with patch.object(ReadOnlyEpisode, "build_export", return_value=(ass, report)):
            issues = self.geometry("wrap")
            self.assertEqual([(i.row, i.detail["estimated_lines"]) for i in issues], [(1, 4), (3, 3)])
            self.assertEqual(issues[0].detail["available_width_px"], 440)
            ass.set_info("WrapStyle", 2)
            self.assertEqual(self.geometry("wrap"), [])

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg with libass")
    def test_wrap_counts_a_segment_without_spaces_as_one_line(self):
        # libass without libunibreak breaks only at spaces: long CJK text runs off screen instead.
        self.add(r"{\fs80}甲乙丙丁戊己庚辛壬癸甲乙丙丁\N甲乙丙丁戊己庚辛壬癸甲乙丙丁", style="Wide")
        self.add(r"{\fs80}甲乙丙丁戊己庚 辛壬癸甲乙丙丁\N甲乙丙丁戊己庚辛壬癸甲乙丙丁", style="Wide")
        ass, report = self.episode.build_export()
        for event in ass.events[:2]:
            event.margin_l = event.margin_r = 740
        with patch.object(ReadOnlyEpisode, "build_export", return_value=(ass, report)):
            issues = self.geometry("wrap")
        self.assertEqual([(i.row, i.detail["estimated_lines"]) for i in issues], [(2, 3)])

    def test_font_size_uses_dialogue_style_in_each_lane_and_static_runs(self):
        self.project.data["settings"].setdefault("merge", {})["styles"] = {"original/dialogue": "Lane"}
        self.add(r"{\fs101}large", role="alt")
        self.add(r"{\fs23}small", role="top")
        self.add(r"{\fs80}normal", lane="original", role="top")
        self.add(r"{\fs201}large{\rWide} normal", lane="original", role="top")
        self.add(r"{\rWide}normal", lane="original", role="top")
        self.add(r"{\fs150}sign", role="sign", kind="sign")
        self.add(r"{\fs150}song", kind="song")
        self.add(r"A{\fs200}", role="alt")
        self.add(r"{\fs24}exact")
        self.add(r"{\fs96}exact")
        self.add(r"{\fs80\fs+3}relative")
        self.add(r"{\fs120\fs0}reset")
        issues = self.geometry("font_size")
        self.assertEqual([(i.row, i.detail["font_size"]) for i in issues], [(1, 101), (2, 23), (4, 201), (11, 104)])
        self.assertTrue(all(i.severity == "warn" for i in issues))

    def test_read_only_with_live_episode_coordinate_and_character_migrations(self):
        member = self.add("短", 1000, 1260)
        member.overrides["pos"] = [50, 50]
        self.episode.save()
        self.episode.data["media"]["video"] = {"path": "unused.mp4", "geometry": {"width": 720, "height": 576}}
        characters = self.project.root / "dict" / "characters.json"
        characters.unlink()
        before = _project_files(self.project.root)
        doc_before = document_to_json(self.episode.document)
        issues = check_episode(self.episode, kinds=["short_duration"])
        self.assertEqual([(issue.group, issue.member) for issue in issues], [(member.group, member.id)])
        self.assertEqual(_project_files(self.project.root), before)
        self.assertEqual(document_to_json(self.episode.document), doc_before)

    def test_cancel_and_failed_font_probe_do_not_return_a_clean_result(self):
        self.add("測試")
        with self.assertRaises(CancelledError):
            check_episode(self.episode, cancel=lambda: True)
        seen = []
        def check_font(*_args, **_kwargs):
            seen.append("probe")
            return fontcheck.FontCheck(ran=True)

        with patch.object(fontcheck, "check_fonts", side_effect=check_font):
            with self.assertRaises(CancelledError):
                check_episode(self.episode, kinds=["missing_glyph"], cancel=lambda: bool(seen))
        self.assertEqual(seen, ["probe"])
        with patch.object(fontcheck, "check_fonts", return_value=fontcheck.FontCheck(error="cannot run")):
            with self.assertRaisesRegex(RenderCheckError, "cannot run"):
                check_episode(self.episode, kinds=["missing_glyph"])

    def test_check_cli_exit_codes_filters_and_read_only(self):
        self.add("短", 1000, 1200)
        self.add("短", 1000, 1200, lane="original", group="g_1")
        self.episode.save()
        earlier = self.project.add_episode("S01E02", number=2)
        earlier.document = Document(earlier.id)
        self.add("短", 2000, 2200, episode=earlier)
        earlier.save()
        self.project.add_episode("S01E03", number=3)
        before = _project_files(self.project.root)
        args = ("check", str(self.project.root), "--only", "short_duration")
        result = _cli(*args, module=False)
        self.assertEqual((result.returncode, result.stderr), (1, ""))
        *records, summary = result.stdout.splitlines()
        decoded = [json.loads(record) for record in records]
        self.assertEqual([(record["episode"], record["row"], record["group"]) for record in decoded],
                         [("S01E02", 1, "g_1"), ("S01E04", 1, "g_1")])
        self.assertEqual(set(decoded[0]), {"episode", "row", "group", "member", "kind", "direction", "severity",
                                           "start", "detail", "summary"})
        self.assertTrue(summary.startswith("# 2 集 · 2 个问题（short_duration 2）"), summary)
        self.assertRegex(summary, r"耗时 \d+\.\d+ 秒 · DuoSub .*source_sha [0-9a-f]{12}")
        result = _cli(*args, "--episode", "4", "--episode", "E04", "--direction", "traditional", "--human")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("S01E04 第 1 行", result.stdout)
        self.assertIn("（译文、原文）", result.stdout)
        self.assertIn("error 0，warn 1", result.stdout)
        self.assertNotIn("S01E02", result.stdout)
        for options in (("--min-duration", "200"), ("--only", "overlap,wrap")):
            result = _cli(*args, *options)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(result.stdout.startswith("# 2 集 · 0 个问题"))
        self.assertEqual(before, _project_files(self.project.root))

    def test_check_cli_input_errors(self):
        for options in (("--episode", "E99"), ("--only", "spelling"), ("--only", "wrap,"),
                        ("--cps-zh", "nan"), ("--min-duration", "0"), ("--direction", "sideways")):
            with self.subTest(options=options):
                result = _cli("check", str(self.project.root), *options)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("error:", result.stderr)

    def test_check_cli_cps_override(self):
        self.add("速度超過九字", 1000, 1500)
        self.episode.save()
        result = _cli("check", str(self.project.root), "--only", "reading_speed", "--cps-zh", "12")
        self.assertEqual(result.returncode, 0, result.stderr)
