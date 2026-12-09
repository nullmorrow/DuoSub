
"""Detector, ASS boundary semantics and windowed FFmpeg integration."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from fractions import Fraction
from io import StringIO
import json
from pathlib import Path
from shutil import which
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

from subkit import duosub_cli
from subkit.ass import Event
from subkit.core.changeset import load_changeset
from subkit.core.hardsub import (
    DEFAULT_BAND, FULL, HEIGHT, WIDTH, DetectionSettings, FrameWindow, GroupTiming,
    TextEvent, _box_overlaps, analysis_windows, decode_window, detect_events, frame_to_ass_cs,
    learn_band, pair_edges,
)
from subkit.core.layout_index import InkGeometry, Rect
from subkit.core.workspace import Project
from subkit.model.document import Document, Group, Member, Run
from subkit.proc import CancelledError, KillableRun, run, tool
from tools.eval.hardsub_calibrate import _samples, _summary


def _text(frame, *, x=203, y=234, blocks=10, height=9, step=8):
    for index in range(blocks):
        left = x + index * step
        frame[y - 1:y + height + 1, left - 1:left + 4] = 18
        frame[y:y + height, left:left + 3] = 245


def _window(*states, background=32):
    frames = np.full((len(states), HEIGHT, WIDTH), background, dtype=np.uint8)
    for frame, state in zip(frames, states, strict=True):
        if state is not None:
            _text(frame, **state)
    return FrameWindow(frames, tuple(Fraction(index, 25) for index in range(len(frames))))


def _held(*states):
    return _window(*(state for state in states for _ in range(6)))


def _event(kind, ms):
    pts = Fraction(ms, 1000)
    return TextEvent(kind, 1, pts - Fraction(1, 25), pts, 0, 10, 1, 0, False, "high", ())


class DetectorTest(unittest.TestCase):
    def test_appear_change_disappear(self):
        window = _held(None, {}, {"x": 207}, None)
        events = detect_events(window)
        self.assertEqual([(e.kind, e.frame, e.confidence) for e in events],
                         [("appear", 6, "high"), ("change", 12, "medium"), ("disappear", 18, "high")])
        self.assertEqual(events[1].previous_pts, Fraction(11, 25))
        self.assertEqual(events[1].pts, Fraction(12, 25))
        self.assertEqual(events[2].ass_cs, 72)
        self.assertEqual(events[0].difference, 1)
        self.assertGreater(events[0].after, events[0].before)
        self.assertTrue(all(e.reasons for e in events))

    def test_gradual_fade_visible_and_full(self):
        counts = (*([0] * 6), 3, 7, *([11] * 6), 7, 3, *([0] * 6))
        window = _window(*({"x": 240 - n * 4, "blocks": n, "height": 6} for n in counts))
        visible = detect_events(window, settings=DetectionSettings(text_threshold=3))
        full = detect_events(window, settings=DetectionSettings(text_threshold=3, fade="full"))
        self.assertEqual([(e.kind, e.frame) for e in visible], [("appear", 7), ("disappear", 15)])
        self.assertEqual([(e.kind, e.frame) for e in full], [("appear", 8), ("disappear", 14)])
        for event in visible + full:
            self.assertEqual(event.confidence, "low")
            self.assertIn("淡入淡出", event.reasons)

    def test_outlined_text_survives_scene_cut(self):
        window = _window(*({"blocks": 12, "x": 195} for _ in range(12)))
        window.frames[6:] = 160
        for frame in window.frames[6:]:
            _text(frame, blocks=12, x=195)
            frame[250:252, :] = 250
            frame[252:254, :] = 20
        self.assertEqual(detect_events(window), [])

    def test_appearance_survives_changing_background(self):
        window = _held(None, {"x": 203})
        for i, frame in enumerate(window.frames[6:]):
            frame[:] = 110 + i * 8
            _text(frame)
        event, = detect_events(window)
        self.assertEqual((event.kind, event.frame, event.confidence), ("appear", 6, "medium"))
        self.assertTrue(event.scene_cut)
        self.assertGreater(event.frame_change, 25)
        self.assertIn("同帧镜头切换", event.reasons)

    def test_full_width_bright_ornaments_are_not_text(self):
        window = _held(None, None, None)
        for frame in window.frames[6:12]:
            frame[228:244, :] = 18
            frame[235:238, :] = 245
            _text(frame, x=3, blocks=59)
        self.assertEqual(detect_events(window), [])

    def test_centred_two_line_block_accepts_a_left_aligned_shorter_line(self):
        window = _window(*([None] * 12))
        for frame in window.frames[6:]:
            _text(frame, x=123, y=211, blocks=29)
            _text(frame, x=123, y=232, blocks=15)
        event, = detect_events(window, (0, 0.74, 1, 0.96))
        self.assertEqual((event.kind, event.frame), ("appear", 6))

    def test_strong_gradient_without_dark_outline_is_not_text(self):
        window = _window(*([None] * 12), background=148)
        for frame in window.frames[6:]:
            for x in range(203, 283, 8):
                frame[234:243, x:x + 3] = 245
        self.assertEqual(detect_events(window), [])

    def test_short_flicker_and_unstable_text_do_not_form_a_state(self):
        text = {"x": 203}
        changed = {"x": 207}
        window = _window(None, text, None, *([text, changed] * 5), None)
        self.assertEqual(detect_events(window), [])
        event, = detect_events(window, settings=DetectionSettings(min_persistence=1))[:1]
        self.assertEqual((event.kind, event.frame), ("appear", 1))
        self.assertEqual(detect_events(_window(text, *([None] * 6))), [])
        self.assertEqual(detect_events(_window(*([text] * 6), None, *([text] * 6))), [])
        self.assertEqual(detect_events(_window(*([text] * 6), changed, *([text] * 6))), [])

    def test_bright_background_is_low_confidence(self):
        window = _window(*([None] * 6), *([{"x": 203}] * 6), background=192)
        event, = detect_events(window)
        self.assertEqual(event.confidence, "low")
        self.assertIn("背景太亮", event.reasons)

    def test_full_frame_and_normalized_rectangle(self):
        window = _held(None, {"x": 204, "y": 80, "height": 20})
        self.assertEqual(detect_events(window), [])
        self.assertEqual(detect_events(window, FULL)[0].frame, 6)
        self.assertEqual(detect_events(window, (0.38, 0.25, 0.62, 0.4))[0].frame, 6)
        self.assertEqual(detect_events(window, (0, 0, 0.4, 0.5)), [])
        with self.assertRaises(ValueError):
            detect_events(window, (0.5, 0.5, 0.4, 1))

    def test_learn_band_and_fallback(self):
        windows = [_held(None, {"y": 202, "x": x}) for x in (190, 203, 220)]
        region = learn_band(windows)
        self.assertLessEqual(region[1] * HEIGHT, 202)
        self.assertGreaterEqual(region[3] * HEIGHT, 211)
        self.assertLess(region[3], 0.9)
        self.assertEqual(detect_events(windows[0], region)[0].frame, 6)
        self.assertEqual(learn_band([_window(None, None)]), DEFAULT_BAND)
        self.assertEqual(learn_band([]), DEFAULT_BAND)


class FrameTimeTest(unittest.TestCase):
    def test_cfr_rates_and_nonzero_offset(self):
        for duration in (Fraction(1001, 24000), Fraction(1, 25)):
            for offset in (Fraction(0), Fraction(763, 1000)):
                for frame in (1, 7, 24, 240):
                    previous = offset + (frame - 1) * duration
                    current = offset + frame * duration
                    with self.subTest(duration=duration, offset=offset, frame=frame):
                        cs = frame_to_ass_cs(previous, current)
                        start_or_end = Fraction(cs, 100)
                        self.assertLess(previous, start_or_end)
                        self.assertLessEqual(start_or_end, current)
                        self.assertGreater(start_or_end + Fraction(1, 100), current)
        self.assertEqual(frame_to_ass_cs(None, Fraction(763, 1000)), 76)

    def test_vfr_exact_centisecond_and_error(self):
        pts = tuple(Fraction(value, 1000) for value in (1109, 1140, 1267, 1307))
        self.assertEqual([frame_to_ass_cs(a, b) for a, b in zip(pts, pts[1:])], [114, 126, 130])
        for previous, current in ((1300, 1307), (1307, 1307)):
            with self.assertRaisesRegex(ValueError, "百分秒"):
                frame_to_ass_cs(Fraction(previous, 1000), Fraction(current, 1000))

    def test_near_boundary_uses_exact_rational(self):
        self.assertEqual(frame_to_ass_cs(Fraction(1), Fraction(10499999, 10000000)), 104)


class FakeRunner:
    def __init__(self, stderr, count):
        self.stderr = stderr
        self.count = count
        self.calls = []

    def run(self, command, **options):
        self.calls.append((command, options))
        pixels = b"".join(bytes([index]) * (HEIGHT * WIDTH) for index in range(self.count))
        return CompletedProcess(command, 0, pixels, self.stderr)


def _showinfo(*pts, denominator=90000):
    prefix = "[Parsed_showinfo_3 @ 1234] "
    lines = [prefix + f"config in time_base: 1/{denominator}, frame_rate: 25/1"]
    lines.extend(prefix + f"n: {index} pts: {value} pts_time:0.99" for index, value in enumerate(pts))
    return "\n".join(lines).encode("ascii")


class DecodeTest(unittest.TestCase):
    def test_single_decode_with_real_pts_for_exact_window(self):
        runner = FakeRunner(_showinfo(89999, 90000, 90301, 94499, 94500), 5)
        window = decode_window(Path("video.mkv"), 1000, 1050, runner=runner, ffmpeg="custom-ffmpeg")
        self.assertEqual(window.pts, tuple(Fraction(value, 90000) for value in (90000, 90301, 94499)))
        self.assertEqual(window.frames.shape, (3, HEIGHT, WIDTH))
        (command, options), = runner.calls
        self.assertEqual(command[0], "custom-ffmpeg")
        self.assertIn("passthrough", command)
        self.assertTrue(options["check"])

    def test_duplicate_source_pts_keeps_last_picture_at_same_instant(self):
        runner = FakeRunner(_showinfo(111007, 111049, 111049, 111132, denominator=1000), 4)
        window = decode_window(Path("video.mkv"), 111000, 111132, runner=runner)
        self.assertEqual(window.pts, (Fraction(111007, 1000), Fraction(111049, 1000)))
        self.assertEqual(window.frames[:, 0, 0].tolist(), [0, 2])
        self.assertEqual(frame_to_ass_cs(*window.pts), 11104)

    def test_count_missing_pts_and_decreasing_pts_are_errors(self):
        for stderr, count in ((_showinfo(1), 2), (_showinfo("NOPTS"), 1), (_showinfo(100, 1), 2)):
            with self.subTest(stderr=stderr, count=count), self.assertRaises(ValueError):
                decode_window(Path("video.mkv"), 0, 50, runner=FakeRunner(stderr, count))

    def test_pre_cancelled_runner(self):
        runner = KillableRun()
        runner.cancel()
        with self.assertRaises(CancelledError):
            decode_window(Path("video.mkv"), 0, 50, runner=runner)

    @unittest.skipUnless(which(tool("ffmpeg")), "需要 FFmpeg")
    def test_ffmpeg_vfr_nonzero_container_start_and_window_end(self):
        with TemporaryDirectory(prefix="duosub-hardsub-") as folder:
            path = Path(folder) / "test.mkv"
            run([
                "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
                "-i", "testsrc2=size=96x54:rate=25:duration=0.24",
                "-vf", "drawbox=x=10:y=40:w=25:h=8:color=white:t=2,setpts=50+if(lt(N\\,3)\\,N\\,2*N-2)",
                "-copyts", "-fps_mode", "passthrough", "-c:v", "ffv1", str(path),
            ], check=True, capture_output=True, timeout=20)
            full = decode_window(path, 0, 321)
            window = decode_window(path, 40, 240)
            self.assertEqual(full.pts, tuple(Fraction(ms, 1000) for ms in (0, 40, 80, 160, 240, 320)))
            self.assertEqual(window.pts, full.pts[1:4])
            np.testing.assert_array_equal(window.frames, full.frames[1:4])


class PairingTest(unittest.TestCase):
    def test_nearest_compatible_change_and_limit(self):
        group = GroupTiming("g", 1000, 3000)
        events = [_event("disappear", 1000), _event("appear", 1120), _event("change", 1230),
                  _event("disappear", 4001)]
        matches = pair_edges([group], events)
        self.assertIs(matches["g", "start"].event, events[1])
        self.assertIsNone(matches["g", "end"].event)
        self.assertEqual(matches["g", "end"].reason, "没找到")
        change = _event("change", 4000)
        self.assertIs(pair_edges([group], [change])["g", "end"].event, change)
        self.assertIs(pair_edges([group], [events[2]])["g", "start"].event, events[2])

    def test_stronger_match_wins_within_radius(self):
        group = GroupTiming("g", 1000, 3000)
        weak = replace(_event("appear", 1000), confidence="low")
        medium = replace(_event("change", 1230), confidence="medium")
        high = _event("appear", 2001)
        self.assertIs(pair_edges([group], [weak, medium, high])["g", "start"].event, medium)
        self.assertIs(pair_edges([group], [weak, high])["g", "start"].event, weak)

    def test_two_lines_share_only_outer_edges(self):
        groups = [GroupTiming("a", 1000, 1810), GroupTiming("b", 1820, 2780)]
        events = [_event("appear", 1080), _event("disappear", 2890)]
        matches = pair_edges(groups, events)
        self.assertIs(matches["a", "start"].event, events[0])
        self.assertIs(matches["b", "end"].event, events[1])
        self.assertIsNone(matches["a", "end"].event)
        self.assertIsNone(matches["b", "start"].event)
        self.assertEqual(matches["a", "end"].reason, "同一硬字幕内的切分点")
        self.assertEqual(matches["b", "start"].reason, matches["a", "end"].reason)

    def test_gap_in_decoded_coverage_and_change_do_not_hide_inner_edges(self):
        groups = [GroupTiming("a", 1000, 1780), GroupTiming("b", 1820, 2780)]
        events = [_event("appear", 1080), _event("disappear", 2800)]
        coverage = [(Fraction(0), Fraction(3, 2)), (Fraction(2), Fraction(3))]
        matches = pair_edges(groups, events, coverage=coverage)
        self.assertIs(matches["b", "start"].event, events[0])
        change = _event("change", 1800)
        matches = pair_edges(groups, [*events, change])
        self.assertIs(matches["a", "end"].event, change)
        self.assertIs(matches["b", "start"].event, change)

    def test_weak_background_change_does_not_break_a_spanning_hardsub(self):
        groups = [GroupTiming("a", 1000, 1810), GroupTiming("b", 1820, 2780)]
        weak = replace(_event("change", 1800), confidence="low", scene_cut=True)
        events = [_event("appear", 1080), weak, _event("disappear", 2890)]
        matches = pair_edges(groups, events)
        self.assertIsNone(matches["a", "end"].event)
        self.assertIsNone(matches["b", "start"].event)

    def test_analysis_windows_are_bounded_and_share_nearby_edges(self):
        self.assertEqual(analysis_windows([GroupTiming("a", 1000, 3000),
                                           GroupTiming("b", 3100, 3500),
                                           GroupTiming("long", 20500, 70000)]),
                         [(0, 5500), (18500, 22500), (68000, 72000)])


class CalibrationTest(unittest.TestCase):
    def test_summary_and_sample_strata(self):
        records = [
            {"kind": "appear", "confidence": "high", "delta_frames": n, "reason": ""}
            for n in (-3, 1, 5)
        ] + [{"kind": None, "delta_frames": None, "reason": reason}
             for reason in ("没找到", "同一硬字幕内的切分点")]
        summary = _summary(records, {})
        self.assertEqual((summary["found"], summary["not_found"], summary["inside_hardsub"]), (3, 1, 1))
        row, = summary["distribution"]
        self.assertEqual((row["median"], row["within_1"], row["within_3"]), (1, 1 / 3, 2 / 3))
        strata = [range(0, 6), range(6, 12), range(12, 18)]
        sample = list(_samples(strata, 5, 42))
        self.assertEqual(sample, list(_samples(strata, 5, 42)))
        self.assertEqual({value // 6 for value in sample[:3]}, {0, 1, 2})


class SignsCLITest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(prefix="duosub-signs-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.project = Project.create(self.root / "画面字.DuoSub", "画面字")
        self.episode = self.project.add_episode("S01E01")
        self.video = self.root / "synthetic.mkv"
        self.video.touch()
        self.episode.data["media"] = {"video": {"path": str(self.video)}}
        self.out = self.root / "变更单.json"
        self.images = self.root / "小图"
        self.window = _held(None, {}, {}, None)
        self.decoder = self.enterContext(patch("subkit.core.hardsub.decode_window", side_effect=self.decode))
        self.enterContext(patch("subkit.core.workspace.Episode.effective_playres", return_value=(1920, 1080)))

    def decode(self, video, start, end, **options):
        self.assertEqual(video, self.video)
        picks = [i for i, pts in enumerate(self.window.pts) if start <= pts * 1000 < end]
        return FrameWindow(self.window.frames[picks], tuple(self.window.pts[i] for i in picks))

    def save(self, *lines):
        groups, members = [], {}
        for row, (gid, start, end, kind, options) in enumerate(lines, 1):
            mid = f"m{row}"
            options = options.copy()
            flags = options.pop("flags", [])
            text = options.pop("text", "人工字幕文字")
            groups.append(Group(gid, kind=kind, members=[mid], flags=flags))
            members[mid] = Member(mid, gid, "zh-Hant", "translation", kind, start, end,
                                  style="CN", runs=[Run(text, ins=f"i{row}", b=len(text))], extra=options)
        self.episode.document = Document(self.episode.id, groups=groups, members=members)
        self.episode.save()

    def invoke(self, *args):
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                code = duosub_cli.main([*map(str, args)])
            except SystemExit as exc:
                code = exc.code
        return code, stdout.getvalue().splitlines(), stderr.getvalue()

    def signs(self, *args, expected=1):
        code, lines, err = self.invoke("signs", self.project.root, "--episode", "E01", *args)
        self.assertEqual(code, expected, err or lines)
        if expected == 2:
            self.assertEqual(lines, [])
            return err
        self.assertEqual(err, "")
        self.assertTrue(lines[-1].startswith("# 建议 "), lines)
        return [json.loads(line) for line in lines[:-1]], lines[-1]

    def test_centi_boundaries_round_trip_and_no_project_write(self):
        self.save(("g", 160, 640, "sign", {"time_src": {"start": "tool", "end": "autotime"}}))
        before = {path.relative_to(self.project.root): path.read_bytes()
                  for path in self.project.root.rglob("*") if path.is_file()}
        with patch("subkit.core.instance.require_project_closed", side_effect=AssertionError("signs 不应拿工程锁")):
            rows, summary = self.signs("--group", "g", "--out", self.out, "--images", self.images)
        change, = rows
        self.assertEqual(change["expect"], {"start": 160, "start_src": "tool", "end": 640, "end_src": "autotime"})
        self.assertEqual(change["set"], {"start": 240, "end": 720})
        self.assertEqual(change["confidence"], "high")
        self.assertIn("片中文字在 0:00.24 出现，我们早 2 帧", change["reason"])
        self.assertIn(f"建议 1 条 · 提示 0 条 · 已写入 {self.out}", summary)
        self.assertFalse(self.images.exists())
        self.assertEqual(load_changeset(self.out).changes[0].values, change["set"])
        code, lines, err = self.invoke("apply", self.project.root, self.out)
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(lines[-1].startswith("# 试跑通过"))
        self.assertEqual({path.relative_to(self.project.root): path.read_bytes()
                          for path in self.project.root.rglob("*") if path.is_file()}, before)

    def test_same_frame_edges_are_skipped_and_missing_text_is_counted(self):
        # 0:00.21 and 0:00.69 already switch on the decoded frames at 0.24 and 0.72.
        self.save(("g", 210, 690, "sign", {}))
        rows, summary = self.signs("--group", "g", "--out", self.out, expected=0)
        self.assertEqual(rows, [])
        self.assertTrue(summary.startswith("# 建议 0 条 · 提示 0 条 · DuoSub "), summary)
        self.assertFalse(self.out.exists())

        self.save(("g", 160, 640, "sign", {}), ("far", 3000, 3500, "sign", {}))
        rows, summary = self.signs("--all")
        self.assertEqual([row["group"] for row in rows], ["g"])
        self.assertIn("# 建议 1 条 · 提示 0 条 · 2 个时间端附近没找到片中文字 · DuoSub ", summary)

    def test_shared_events_only_suggest_to_closest_group(self):
        self.save(("near", 200, 680, "sign", {}), ("far", 160, 640, "sign", {}),
                  ("hidden", 239, 719, "sign", {"flags": ["hidden"]}))
        rows, _ = self.signs("--all")
        self.assertEqual([row["group"] for row in rows], ["near", "far", "far"])
        self.assertEqual(rows[0]["set"], {"start": 240, "end": 720})
        self.assertEqual({row["reason"] for row in rows[1:]}, {"与第 1 行共用同一条片中文字"})

    def test_shared_event_winner_already_aligned(self):
        self.save(("exact", 242, 718, "sign", {}), ("far", 160, 640, "sign", {}))
        rows, _ = self.signs("--group", "far", "--group", "exact", "--out", self.out, expected=0)
        self.assertEqual({row["group"] for row in rows}, {"far"})
        self.assertEqual({row["kind"] for row in rows}, {"info"})
        self.assertFalse(self.out.exists())

    def test_inside_one_hardsub_reports_only_inner_edges(self):
        self.save(("first", 200, 440, "sign", {}), ("last", 480, 680, "sign", {}))
        rows, _ = self.signs("--all")
        self.assertEqual([row["set"] for row in rows[:2]], [{"start": 240}, {"end": 720}])
        self.assertEqual([(row["group"], row["edge"], row["reason"]) for row in rows[2:]],
                         [("first", "end", "同一硬字幕内的切分点"), ("last", "start", "同一硬字幕内的切分点")])

    def test_all_protects_hand_set_edges_and_explicit_selection_allows_review(self):
        self.save(("g", 160, 640, "sign", {"time_src": {"start": "manual", "end": "adopted"}}))
        rows, _ = self.signs("--all", "--out", self.out, expected=0)
        self.assertEqual(rows, [])
        self.assertFalse(self.out.exists())
        rows, _ = self.signs("--group", "g")
        self.assertEqual(rows[0]["set"], {"start": 240, "end": 720})
        self.save(("g", 160, 640, "sign", {"time_src": {"start": "manual"}}))
        rows, _ = self.signs("--all")
        self.assertEqual(rows[0]["set"], {"end": 720})

    def test_hidden_and_invalid_requests_do_not_decode(self):
        self.save(("hidden", 160, 640, "sign", {"flags": ["hidden"]}),
                  ("dialogue", 160, 640, "dialogue", {}))
        self.assertEqual(self.signs("--group", "hidden", expected=0)[0], [])
        self.assertIn("找不到字幕组", self.signs("--group", "missing", expected=2))
        self.assertIn("不是画面字组", self.signs("--group", "dialogue", expected=2))
        self.assertIn("归一化矩形", self.signs("--all", "--region", "0,0,0.001,1", expected=2))
        self.assertIn("请选择一种", self.signs("--all", "--group", "hidden", expected=2))
        self.assertIn("输出路径须在工程外",
                      self.signs("--all", "--images", self.project.root / "img", expected=2))
        self.out.write_text("现有文件", encoding="utf-8")
        self.assertIn("输出文件已存在", self.signs("--all", "--out", self.out, expected=2))
        self.assertEqual(self.out.read_text(encoding="utf-8"), "现有文件")
        self.decoder.assert_not_called()

    def test_low_confidence_crops_and_downgraded_high(self):
        from PySide6.QtGui import QImage

        self.save(("g", 160, 640, "sign", {}))
        self.window = _window(*([None] * 6), *([{}] * 12), *([None] * 6), background=192)
        rows, _ = self.signs("--group", "g")
        self.assertEqual(rows[0]["confidence"], "low")
        self.assertNotIn("images", rows[0])
        rows, _ = self.signs("--group", "g", "--images", self.images, "--out", self.out)
        paths = rows[0]["images"]
        self.assertEqual(set(paths), {"start", "end"})
        self.assertEqual(load_changeset(self.out).changes[0].images, paths)
        for pair in paths.values():
            self.assertEqual(set(pair), {"before", "after"})
            for path in pair.values():
                image = QImage(path)
                self.assertFalse(image.isNull())
                self.assertEqual(image.width(), WIDTH * 2)
                self.assertLess(image.height(), HEIGHT * 2)
        self.assertEqual(len(list(self.images.iterdir())), 4)

        self.save(("g", 100, 1300, "sign", {}))
        self.window = _held(None, {}, {}, None)
        rows, _ = self.signs("--group", "g", "--images", self.images)
        self.assertEqual(rows[0]["confidence"], "medium")
        self.assertIn("超过 0.5 秒", rows[0]["reason"])
        self.assertNotIn("images", rows[0])

    @unittest.skipUnless(which(tool("ffmpeg")), "需要 FFmpeg/libass 测量几何")
    def test_overlap_uses_visible_rendered_non_sign_geometry_and_analysis_span(self):
        self.save(("sign", 242, 718, "sign", {}),
                  ("bottom", 100, 360, "dialogue", {"text": r"{\an2\pos(960,975)}Text"}),
                  ("top", 100, 360, "dialogue", {"text": r"{\an8\pos(960,30)}Text"}),
                  ("later", 720, 880, "dialogue", {"text": r"{\an2\pos(960,975)}Text"}),
                  ("hidden", 100, 360, "dialogue", {"flags": ["hidden"]}))
        rows, _ = self.signs("--all", "--region", "full", expected=0)
        overlap, = rows
        self.assertEqual(overlap["kind"], "hardsub_overlap")
        self.assertEqual((overlap["episode"], overlap["group"], overlap["row"]), ("S01E01", "bottom", 2))
        self.assertEqual((overlap["start"], overlap["end"]), (240, 360))
        self.assertLess(overlap["box"][1], overlap["band"][1])
        self.assertLess(overlap["band"][0], overlap["box"][3])
        self.assertFalse((self.project.root / "cache" / "render.sqlite3").exists())


class MovingOverlapTest(unittest.TestCase):
    def test_timed_move_intersects_during_the_analysed_span(self):
        event = Event(start=0, end=100, text=r"{\move(10,10,10,110,200,700)}x")
        geometry = InkGeometry(2, True, 1920, Rect(0, 0, 20, 10), Rect(0, 100, 20, 110))
        items = list(_box_overlaps(event, geometry, Fraction(0), Fraction(1), 75, 85))
        (start, end, box), = items
        self.assertAlmostEqual(start, 0.525)
        self.assertAlmostEqual(end, 0.625)
        self.assertLess(box.y0, 85)
        self.assertGreater(box.y1, 75)
        self.assertEqual(list(_box_overlaps(event, geometry, Fraction(2, 3), Fraction(1), 75, 85)), [])


if __name__ == "__main__":
    unittest.main()
