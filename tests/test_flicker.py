"""Tests for the opt-in anti-flicker timing rule, without Qt."""

import copy
from fractions import Fraction
from random import Random
import unittest
from unittest.mock import patch

import numpy as np

from subkit import autotime
from subkit.audio import AudioFeatures
from subkit.core.batch import BatchOptions, adopt_suggestions
from subkit.core.export import ms_to_cs
from subkit.core.ops import Editor
from subkit.flicker import FALLBACK_FPS, flicker_limit_ms, fps_from_metadata, is_flicker_gap, shown_gap_ms
from subkit.kalign.dialogue import DialogueEdge, suggest_times
from subkit.model.document import Document, Group, Member, Run


LIMIT = 83.4


def _exported_gap(end, start):
    return (ms_to_cs(start) - ms_to_cs(end)) * 10


def _edge(start, end):
    return DialogueEdge("line", start, end, 0.9)


def _dialogue_cases():
    rng = Random(7342)
    for _ in range(500):
        times, edges, keyframes = [], [], []
        start = 0
        for _ in range(rng.randint(2, 10)):
            end = start + rng.randint(100, 1700)
            times.append((start, end))
            edges.append(None if rng.random() < 0.2 else
                         _edge(start + rng.randint(-200, 400), end + rng.randint(-400, 300)))
            keyframes.extend(end + rng.randint(-350, 350) for _ in range(2))
            start = end + rng.randint(-90, 250)
        yield edges, times, sorted(keyframes)


def _legacy_suggestions(edges, times, keyframes, previous):
    """Pre-flicker post-processing with the original default timing settings."""
    starts = [None if edge is None else max(0, edge.speech_start - 165) for edge in edges]
    result = []
    for i, edge in enumerate(edges):
        if edge is None:
            result.append(None)
            continue
        start, end = starts[i], edge.speech_end + 160
        next_start = None
        if i + 1 < len(times):
            next_start = times[i + 1][0] if starts[i + 1] is None else starts[i + 1]
        if next_start is not None and start < next_start < end:
            end = next_start - 40
        if next_start is None or end != next_start - 40:
            keyframe = min((kf for kf in keyframes if end - 300 <= kf <= end + 250),
                           key=lambda kf: (abs(kf - end), kf), default=end)
            if next_start is None or keyframe <= next_start - 40:
                end = keyframe
        if i and previous is not None:
            prior = result[i - 1] if previous == "suggested" else None
            start = max(start, (prior or times[i - 1])[1] + 40)
        result.append((start, end) if end > start else None)
    return result


def _document(*times):
    doc = Document("flicker")
    for i, (start, end) in enumerate(times):
        gid, mid = f"g{i}", f"m{i}"
        doc.groups.append(Group(gid, "dialogue", [mid]))
        doc.members[mid] = Member(mid, gid, "ja", "original", "dialogue", start, end,
                                  runs=[Run("line", ins=mid, b=4)])
    return doc


class FlickerHelpers(unittest.TestCase):
    def test_gap_rounding_matches_export_in_both_directions(self):
        offsets = (-0.51, -0.5, -0.49, 0, 0.49, 0.5, 0.51)
        for whole in range(-20, 121):
            for offset in offsets:
                end = 3600_000 + whole + offset
                for start in (-4.5, 3600_000 + 40.5, end, end + 84, end + 88.5):
                    self.assertEqual(shown_gap_ms(end, start), _exported_gap(end, start))

    def test_frame_limits_and_strict_boundaries(self):
        for fps, expected in ((23.976, 83.416750), (FALLBACK_FPS, 83.416667),
                              (24, 83.333333), ("25", 80.0),
                              (Fraction(30000, 1001), 66.733333), (29.97, 66.733400)):
            with self.subTest(fps=fps):
                self.assertAlmostEqual(flicker_limit_ms(fps), expected, places=6)
        for invalid in (None, "", "invalid", "0/0", -24, 0, float("nan"), float("inf")):
            with self.subTest(fps=invalid):
                self.assertEqual(flicker_limit_ms(invalid), flicker_limit_ms(FALLBACK_FPS))
        self.assertEqual(flicker_limit_ms(25, frames=3), 120.0)
        self.assertTrue(is_flicker_gap(1005, 1089, LIMIT))  # 84 ms displays as 80 ms.
        self.assertTrue(is_flicker_gap(1000, 1070, 80))
        self.assertFalse(is_flicker_gap(1000, 1080, 80))
        self.assertFalse(is_flicker_gap(1000, 1090, LIMIT))
        self.assertFalse(is_flicker_gap(1000, 1004, LIMIT))
        self.assertFalse(is_flicker_gap(1000, 995, LIMIT))
        self.assertFalse(is_flicker_gap(1000, 1040, None))

    def test_frame_rate_metadata_order_and_validation(self):
        for metadata, expected in (
            ({"avg_frame_rate": "24000/1001", "r_frame_rate": "24", "fps": 25}, FALLBACK_FPS),
            ({"avg_frame_rate": "0/0", "r_frame_rate": "25/1", "fps": 30}, Fraction(25)),
            ({"avg_frame_rate": "-1", "r_frame_rate": "N/A", "fps": 29.97}, Fraction(2997, 100)),
            ({"fps": Fraction(30000, 1001)}, Fraction(30000, 1001)),
            ({"avg_frame_rate": None, "r_frame_rate": 0, "fps": ""}, None),
            ({}, None),
        ):
            with self.subTest(metadata=metadata):
                self.assertEqual(fps_from_metadata(metadata), expected)


class DialogueFlicker(unittest.TestCase):
    def test_omitted_and_none_match_frozen_default_rules(self):
        for case, (edges, times, keyframes) in enumerate(_dialogue_cases()):
            for previous in ("current", "suggested", None):
                with self.subTest(case=case, previous=previous):
                    expected = _legacy_suggestions(edges, times, keyframes, previous)
                    self.assertEqual(suggest_times(edges, times, keyframes, previous=previous), expected)
                    self.assertEqual(suggest_times(edges, times, keyframes, previous=previous,
                                                   flicker_limit_ms=None), expected)

    def test_random_keyframes_and_edges_leave_no_flicker_to_reference_edges(self):
        for case, (edges, times, keyframes) in enumerate(_dialogue_cases()):
            for previous in ("current", "suggested"):
                with self.subTest(case=case, previous=previous):
                    suggestions = suggest_times(edges, times, keyframes, previous=previous,
                                                flicker_limit_ms=LIMIT)
                    for i, row in enumerate(suggestions):
                        if row is None:
                            continue
                        if i:
                            prior = suggestions[i - 1] if previous == "suggested" else None
                            self.assertFalse(0 < _exported_gap((prior or times[i - 1])[1], row[0]) < LIMIT,
                                             (i, row, prior, times[i - 1]))
                        if i + 1 < len(times):
                            # Chaining uses the next onset before the forward pass clamps starts.
                            edge = edges[i + 1]
                            following = times[i + 1][0] if edge is None else max(0, edge.speech_start - 165)
                            self.assertFalse(0 < _exported_gap(row[1], following) < LIMIT, (i, row, following))

    def test_chain_and_previous_clamp_touch(self):
        edges = [_edge(500, 1050), _edge(1165, 1600)]
        times = [(300, 990), (1000, 1850)]
        self.assertEqual(suggest_times(edges, times, [], previous="suggested"),
                         [(335, 960), (1000, 1760)])
        self.assertEqual(suggest_times(edges, times, [], previous="suggested", flicker_limit_ms=LIMIT),
                         [(335, 1000), (1000, 1760)])
        self.assertEqual(suggest_times([None, edges[1]], times, [], flicker_limit_ms=LIMIT),
                         [None, (990, 1760)])

    def test_keyframe_snaps_then_closes_only_a_short_gap(self):
        edges = [_edge(500, 700), None]
        times = [(300, 900), (1000, 1600)]
        self.assertEqual(suggest_times(edges, times, [950]), [(335, 950), None])
        self.assertEqual(suggest_times(edges, times, [950], flicker_limit_ms=LIMIT), [(335, 1000), None])
        self.assertEqual(suggest_times(edges, times, [920], flicker_limit_ms=80), [(335, 920), None])
        self.assertEqual(suggest_times(edges, times, [910], flicker_limit_ms=LIMIT), [(335, 910), None])

    def test_collapsed_span_still_abstains_with_flicker_limit(self):
        # Closing only widens a valid suggestion; it must not revive one the previous-row clamp collapsed
        # (巌窟王 E05 row 257 became a 33 ms line when closing ran first).
        edges = [None, _edge(1000, 1020)]
        times = [(0, 1000), (1010, 1300)]
        self.assertEqual(suggest_times(edges, times, [], lead_out_ms=0), [None, None])
        self.assertEqual(suggest_times(edges, times, [], lead_out_ms=0, flicker_limit_ms=LIMIT), [None, None])


class EnergyFlicker(unittest.TestCase):
    def test_clamp_closes_only_suggested_edges_even_after_existing_overlap(self):
        neighbours = {"previous": (400, 1000), "following": (2000, 2800)}
        for current in ((1000, 2000), (950, 2050)):
            for suggestion, expected in (((1040, 1950), (1000, 2000)),
                                         ((1040, None), (1000, None)),
                                         ((None, 1950), (None, 2000)),
                                         ((1090, 1910), (1090, 1910)),
                                         ((1000, 2000), (1000, 2000))):
                with self.subTest(current=current, suggestion=suggestion):
                    self.assertEqual(autotime.clamp_suggested_times(suggestion, current, **neighbours),
                                     suggestion)
                    self.assertEqual(autotime.clamp_suggested_times(suggestion, current,
                                                                   flicker_limit_ms=LIMIT, **neighbours),
                                     expected)
        self.assertIsNone(autotime.clamp_suggested_times((2000, 2000), (1000, 2000),
                                                        flicker_limit_ms=LIMIT, **neighbours))

    def test_real_energy_curve_converges_to_touching_edges(self):
        activity = np.zeros(320, np.float32)
        activity[104:195] = 0.8
        options = {"previous": (400, 1000), "following": (2000, 2800),
                   "lead_in_ms": 0, "lead_out_ms": 0}
        current = (1010, 1990)
        for limit, expected in ((None, (1040, 1950)), (LIMIT, (1000, 2000))):
            suggestion = autotime.suggest_group_times(activity, *current, flicker_limit_ms=limit, **options)
            self.assertEqual(suggestion, expected)
            self.assertEqual(autotime.suggest_group_times(activity, *suggestion, flicker_limit_ms=limit, **options),
                             suggestion)


class AdoptFlicker(unittest.TestCase):
    def test_prefers_requested_end_or_uses_requested_start(self):
        for next_start, changes, expected in (
            (1100, [("g0", None, 1060)], [(100, 1100), (1100, 2000)]),
            (1100, [("g1", 1030, None)], [(100, 1000), (1000, 2000)]),
            (1100, [("g0", None, 1050), ("g1", 1090, None)], [(100, 1090), (1090, 2000)]),
            (1050, [("g0", 200, None), ("g1", None, 2100)], [(200, 1000), (1050, 2100)]),
        ):
            with self.subTest(changes=changes):
                doc = _document((100, 1000), (next_start, 2000))
                # Opposite edges carry user timing and must stay exactly as recorded.
                for member in doc.members.values():
                    member.extra.update(time_manual=True, time_src={"start": "manual", "end": "manual"})
                before = copy.deepcopy(doc.members)
                editor = Editor(doc, {})
                editor.set_group_times(changes, label="test", source="tool",
                                       avoid_new_overlap=True, flicker_limit_ms=LIMIT)
                self.assertEqual([doc.group_time(g) for g in doc.groups], expected)
                for member in doc.members.values():
                    for edge in ("start", "end"):
                        changed = getattr(member, edge) != getattr(before[member.id], edge)
                        self.assertEqual(member.extra["time_src"][edge], "tool" if changed else "manual")
                self.assertEqual(len(editor.history.done), 1)
                after = copy.deepcopy(doc.members)
                editor.history.undo()
                self.assertEqual(doc.members, before)
                editor.history.redo()
                self.assertEqual(doc.members, after)

    def test_overlap_trimming_keeps_legacy_padding_without_limit(self):
        for guard, limit, expected_end in ((True, None, 1060), (True, LIMIT, 1100),
                                          (False, LIMIT, 1170)):
            with self.subTest(guard=guard, limit=limit):
                doc = _document((100, 1000), (1100, 2000))
                Editor(doc, {}).set_group_times([("g0", None, 1170)], label="test",
                                                avoid_new_overlap=guard, flicker_limit_ms=limit)
                self.assertEqual(doc.group_time(doc.groups[0]), (100, expected_end))
                self.assertEqual(doc.group_time(doc.groups[1]), (1100, 2000))

    def test_preexisting_overlap_can_close_a_new_gap_and_uses_visible_order(self):
        doc = _document((100, 1200), (500, 900), (1100, 2000))
        doc.groups[1].flags.append("hidden")
        doc.groups[2].kind = "song"
        doc.groups.reverse()
        Editor(doc, {}).set_group_times([("g0", None, 1060)], label="test",
                                        avoid_new_overlap=True, flicker_limit_ms=LIMIT)
        self.assertEqual(doc.group_time(doc.group("g0")), (100, 1100))
        self.assertEqual(doc.group_time(doc.group("g1")), (500, 900))
        self.assertEqual(doc.group_time(doc.group("g2")), (1100, 2000))

    def test_crossing_an_unrequested_member_end_discards_the_start_and_rechecks_neighbours(self):
        doc = _document((100, 1000), (1100, 2300))
        doc.groups[1].members.append("short")
        doc.members["short"] = Member("short", "g1", "zh", "translation", "dialogue", 1100, 2000)
        doc.members["short"].extra.update(time_manual=True, time_src={"end": "manual"})
        second_group = copy.deepcopy(doc.members_of(doc.groups[1]))
        editor = Editor(doc, {})
        editor.set_group_times([("g0", None, 2060), ("g1", 2100, None)], label="test",
                               avoid_new_overlap=True, flicker_limit_ms=LIMIT)
        self.assertEqual(doc.group_time(doc.groups[0]), (100, 1100))
        self.assertEqual(doc.members_of(doc.groups[1]), second_group)

    def test_crossing_an_unrequested_start_leaves_no_undo_step(self):
        doc = _document((1000, 1200))
        before = copy.deepcopy(doc.members)
        editor = Editor(doc, {})
        editor.set_group_times([("g0", None, 900)], label="test",
                               avoid_new_overlap=True, flicker_limit_ms=LIMIT)
        self.assertEqual(doc.members, before)
        self.assertFalse(editor.history.done)

    def test_season_adoption_passes_fallback_frame_rate_limit(self):
        doc = _document((100, 1000))
        curve = np.zeros(150, np.float32)
        features = AudioFeatures(curve, curve, np.zeros((150, 128)), curve, snap_activity=curve)
        with patch("subkit.core.batch.suggest_group_times", return_value=None) as suggest:
            self.assertEqual(adopt_suggestions(Editor(doc, {}), features, BatchOptions()), 0)
        suggest.assert_called_once()
        self.assertEqual(suggest.call_args.kwargs["flicker_limit_ms"], flicker_limit_ms(FALLBACK_FPS))
