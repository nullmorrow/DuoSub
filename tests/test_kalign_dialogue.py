"""Model-free dialogue fixtures and parity against the evaluated algorithms."""

from __future__ import annotations

import ast
import copy
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from subkit import autotime
from subkit.kalign import dialogue as d, tokens, viterbi
from subkit.kalign.song import ModelEmission
from subkit.model.document import Annotation, Document, Group, Member, Run
from subkit.reading.engine import Morph


def reference(filename, names, **globals_):
    """Load actual pure functions without the eval scripts' media dependencies."""
    path = ROOT / "tools/eval" / filename
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    tree.body = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    scope = dict(np=np, tokens=tokens, viterbi=viterbi, WINDOW_MS=1000, SHIFT={"mms": -10, "kana": -50}, **globals_)
    exec(compile(tree, str(path), "exec"), scope)
    return SimpleNamespace(**{name: scope[name] for name in names})


def line(kana="あい", start=200, end=640, mid="jp"):
    return d.DialogueLine("g", mid, start, end, kana, "sig")


def edge(start=1000, end=1500, conf=.9, mid="jp"):
    return d.DialogueEdge(mid, start, end, conf)


def emission(name="kana", *, frames=100, blank=0, frame_ms=20., peaks=((10, 1), (30, 2))):
    vocab = {"a" if name == "mms" else "あ": 1, "i" if name == "mms" else "い": 2}
    if blank:
        vocab = {key: val - 1 for key, val in vocab.items()}
    star = 3 if name == "mms" else None
    probs = np.full((frames, 4 if star is not None else 3), .005)
    probs[:, blank] = .97
    for at, token in peaks:
        probs[at] = .005
        probs[at, token] = .97
    if star is not None:
        probs[0, :] = probs[-1, :] = .005
        probs[0, star] = probs[-1, star] = .97
    probs /= probs.sum(axis=1, keepdims=True)
    return ModelEmission(name, np.log(probs).astype(np.float32), frame_ms, vocab, blank, star)


class SpokenReadings(unittest.TestCase):
    def setUp(self):
        self.particles = patch.object(tokens, "particle_positions_many", return_value=[set()]).start()
        self.addCleanup(patch.stopall)

    def document(self, text):
        member = Member("jp", "g", "ja", "original", "dialogue", 100, 200,
                        runs=[Run(text, ins="ins", a=0, b=len(text))])
        return Document("ep", groups=[Group("g", members=["jp"])], members={"jp": member}), member

    def ruby(self, doc, start, end, text, *, status="manual"):
        aid = "ruby" + str(start)
        base = doc.members["jp"].runs[0].text[start:end]
        doc.annotations[aid] = Annotation(aid, "ruby", "jp", [{"ins": "ins", "a": start, "b": end}],
                                          base, text, status=status, parts=[[0, len(base), text]])
        return doc.annotations[aid]

    def test_ruby_kana_katakana_latin_and_punctuation(self):
        doc, member = self.document("「私」は カッコいい、ABC！")
        self.ruby(doc, 1, 2, "ワタクシ")
        self.particles.return_value = [{3}]
        before = copy.deepcopy(asdict(doc))
        kana, signature = d.spoken_kana(doc, member, Mock())
        self.assertEqual(kana, "わたくしわかっこいいabc")
        self.assertEqual(len(signature), 64)
        self.particles.assert_called_once_with(["「私」は カッコいい、ABC！"])
        self.assertEqual(asdict(doc), before)

    def test_fullwidth_digit_before_ruby_becomes_a_target(self):
        text = "ごっ…　５億！？"
        doc, member = self.document(text)
        start = text.index("億")
        self.ruby(doc, start, start + 1, "おく")
        self.assertEqual(d.spoken_kana(doc, member)[0], "ごっごおく")

    def test_plain_particles_use_visible_offsets_after_leading_punctuation(self):
        doc, member = self.document("「は」へ はな")
        self.particles.return_value = [{1, 3}]
        self.assertEqual(d.spoken_kana(doc, member)[0], "わえはな")

    def test_explicit_ruby_particles_are_never_rewritten(self):
        doc, member = self.document("はへ")
        self.ruby(doc, 0, 1, "は")
        self.ruby(doc, 1, 2, "へ")
        self.particles.return_value = [{0, 1}]
        self.assertEqual(d.spoken_kana(doc, member)[0], "はへ")

    def test_no_reading_compound_and_okurigana_fallback(self):
        doc, member = self.document("今日へ行く。")
        analyzer = Mock()
        analyzer.tokenize.return_value = [Morph("今日", 0, 2, "キョウ", ("名詞",), "今日"),
                                          Morph("へ", 2, 3, "へ", ("助詞",), "へ"),
                                          Morph("行く", 3, 5, "イク", ("動詞",), "行く"),
                                          Morph("。", 5, 6, "。", ("補助記号",), "。")]
        self.particles.return_value = [{2}]
        self.assertEqual(d.spoken_kana(doc, member, analyzer)[0], "きょうえいく")
        analyzer.tokenize.assert_called_once_with("今日へ行く。")

    def test_hidden_ruby_uses_fallback_but_visible_ruby_does_not(self):
        doc, member = self.document("私")
        ruby = self.ruby(doc, 0, 1, "わたくし", status="hidden")
        analyzer = Mock()
        analyzer.tokenize.return_value = [Morph("私", 0, 1, "わたし", ("名詞",), "私")]
        self.assertEqual(d.spoken_kana(doc, member, analyzer)[0], "わたし")
        ruby.status = "manual"
        self.assertEqual(d.spoken_kana(doc, member, analyzer)[0], "わたくし")
        self.assertEqual(analyzer.tokenize.call_count, 1)

    def test_mixed_ruby_and_unannotated_spans_preserve_readings(self):
        doc, member = self.document("君は今日へ")
        self.ruby(doc, 0, 1, "あなた")
        analyzer = Mock()
        analyzer.tokenize.return_value = [Morph("は", 0, 1, "は", ("助詞",), "は"),
                                          Morph("今日", 1, 3, "きょう", ("名詞",), "今日"),
                                          Morph("へ", 3, 4, "へ", ("助詞",), "へ")]
        self.particles.return_value = [{1, 4}]
        self.assertEqual(d.spoken_kana(doc, member, analyzer)[0], "あなたわきょうえ")
        analyzer.tokenize.assert_called_once_with("は今日へ")

    def test_ruby_with_attached_long_vowel_and_small_kana_is_retained(self):
        doc, member = self.document("兄ーちゃん")
        self.ruby(doc, 0, 1, "にい")
        self.assertEqual(d.spoken_kana(doc, member)[0], "にいーちゃん")

    def test_signature_changes_on_text_and_reading_but_not_timing(self):
        doc, member = self.document("私！")
        ruby = self.ruby(doc, 0, 1, "わたし")
        first = d.spoken_kana(doc, member)[1]
        member.start += 10
        self.assertEqual(d.spoken_kana(doc, member)[1], first)
        member.runs[0].text = "私？"
        second = d.spoken_kana(doc, member)[1]
        self.assertNotEqual(first, second)
        ruby.text = "わたくし"
        ruby.parts[0][2] = "わたくし"
        self.assertNotEqual(second, d.spoken_kana(doc, member)[1])

    def test_empty_symbols_and_digits_do_not_load_reading_engine(self):
        for text, expected in (("", ""), (" ！？", ""), (" ！？123", "ひゃくにじゅうさん")):
            doc, member = self.document(text)
            analyzer = Mock()
            self.assertEqual(d.spoken_kana(doc, member, analyzer)[0], expected)
            analyzer.tokenize.assert_not_called()

    def test_default_analyzer_is_lazy_and_borrowed(self):
        from subkit.reading.engine import Analyzer
        doc, member = self.document("猫")
        analyzer = Mock()
        analyzer.tokenize.return_value = [Morph("猫", 0, 1, "ねこ", ("名詞",), "猫")]
        with patch.object(Analyzer, "get", return_value=analyzer) as get:
            self.assertEqual(d.spoken_kana(doc, member)[0], "ねこ")
        get.assert_called_once_with()


class DialogueNumerics(unittest.TestCase):
    def test_json_roundtrips_and_flags_do_not_share_storage(self):
        value = line("かなABC")
        self.assertEqual(d.DialogueLine.from_json(value.to_json()), value)
        value = d.DialogueEdge("jp", 101, 999, .87, ["disagree", "one_model"])
        self.assertEqual(d.DialogueEdge.from_json(value.to_json()), value)
        self.assertEqual(json.loads(value.to_json())["flags"], value.flags)
        a, b = edge(), edge()
        a.flags.append("no_text")
        self.assertEqual(b.flags, [])

    def test_real_ctc_first_last_frames_model_shifts_and_confidence(self):
        for name, start in (("mms", 190), ("kana", 150)):
            model = emission(name)
            result = d.align_dialogue([line()], [model], [])[0]
            self.assertEqual((result.speech_start, result.speech_end), (start, 620))
            self.assertAlmostEqual(result.conf, np.exp(model.log_probs[10:31][:, [1, 2]]).max(axis=1).mean())
            self.assertEqual(result.flags, ["one_model"])

    def test_two_models_fuse_without_one_model_flag(self):
        result = d.align_dialogue([line()], [emission("mms"), emission()], [])[0]
        self.assertEqual((result.speech_start, result.speech_end, result.flags), (170, 620, []))

    def test_dialogue_timing_fusion_rule(self):
        self.assertEqual(d.FUSION_RULE, 5)

    def test_right_window_edge_retries_before_vote_and_refinement(self):
        current = line(start=1200, end=1600)
        wide = replace(current, end=2100)
        models = [emission("mms", frames=200, peaks=((124, 1), (139, 2))),
                  emission(frames=200, peaks=((125, 1), (152, 2)))]
        rms = np.zeros(400)
        rms[270:285] = -40
        activity = np.zeros(400, np.float32)
        activity[220:308] = .8
        aligner = d.DialogueAligner(models, rms, activity)
        narrow = [d._align_line(current, model, rms, -20., 0, 1000) for model in models]
        self.assertEqual([value.speech_end for value in narrow], [2700, 2700])
        a, b = [d._align_line(wide, model, rms, -20., 0, 1000) for model in models]
        voted = d.vote_disagreement(a, b, d.fuse(a, b), (None, None),
                                    start_plausible=(False, True))
        refined = aligner._refine_end(voted)
        self.assertEqual((refined.speech_start, refined.speech_end, refined.flags),
                         (2450, 3080, ["disagree", "voted"]))
        with patch.object(d, "_align_line_detail", wraps=d._align_line_detail) as align, \
                patch.object(autotime, "hint_speech_edges", wraps=autotime.hint_speech_edges) as hint:
            result = aligner.align([current])[0]
        self.assertEqual(result, replace(refined, flags=["disagree", "voted", "widened"]))
        self.assertEqual([call.args[0] for call in align.call_args_list],
                         [current, current, wide, wide])
        hint.assert_called_once_with(activity, 1200, 1600)

    def test_left_window_edge_retries_without_activity(self):
        current = line(start=1600, end=2000)
        wide = replace(current, start=1100)
        models = [emission("mms", frames=200, peaks=((20, 1), (36, 2))),
                  emission(frames=200, peaks=((21, 1), (37, 2)))]
        expected = d.fuse(*(d._align_line(wide, model, [], -np.inf, 0, 1000) for model in models))
        self.assertEqual((expected.speech_start, expected.speech_end), (380, 750))
        with patch.object(d, "_align_line_detail", wraps=d._align_line_detail) as align:
            result = d.align_dialogue([current], models, [])[0]
        self.assertEqual(result, replace(expected, flags=["widened"]))
        self.assertEqual([call.args[0] for call in align.call_args_list],
                         [current, current, wide, wide])

    def test_one_model_at_window_edge_keeps_original_result(self):
        current = line(start=1200, end=1600)
        models = [emission("mms", frames=200, peaks=((124, 1), (139, 2))),
                  emission(frames=200, peaks=((60, 1), (80, 2)))]
        a, b = [d._align_line(current, model, [], -np.inf, 0, 1000) for model in models]
        self.assertEqual((a.speech_end, b.speech_end), (2520, 1620))
        with patch.object(d, "_align_line_detail", wraps=d._align_line_detail) as align:
            result = d.align_dialogue([current], models, [])[0]
        self.assertEqual(result, d.fuse(a, b))
        self.assertEqual([call.args[0] for call in align.call_args_list], [current, current])

    def test_widened_window_requires_both_models_to_return_an_edge(self):
        current = line(start=1200, end=1600)
        wide = replace(current, start=700, end=2100)
        a, b = edge(350, 2450), edge(340, 2601)
        with patch.object(d, "_align_line_detail",
                          side_effect=[(a, 2400), (b, 2450), (edge(100, 2750), 2700), None]) as align:
            result = d.align_dialogue([current], [emission("mms"), emission()], [])[0]
        self.assertEqual(result, d.fuse(a, b))
        self.assertEqual([call.args[0] for call in align.call_args_list],
                         [current, current, wide, wide])

    def test_widened_window_with_same_boundaries_adds_no_flag_but_uses_its_tokens(self):
        current = line(start=1200, end=1600)
        a, b = edge(2200, 2580, .4), edge(2240, 2590, .5)
        wide_a = replace(a, conf=.8)
        activity = np.zeros(400, np.float32)
        activity[220:250] = .8
        with patch.object(d, "_align_line_detail",
                          side_effect=[(a, 2400), (b, 2410), (wide_a, 2530), (b, 2540)]) as align:
            result = d.align_dialogue([current], [emission("mms"), emission()], [], activity=activity)[0]
        self.assertEqual(result, d.fuse(wide_a, b))
        self.assertEqual(align.call_count, 4)

    def test_widened_window_below_confidence_floor_keeps_initial_pair_and_tokens(self):
        current = line(start=1200, end=1600)
        a, b = edge(2200, 2580, .4), edge(2240, 2590, .5)
        wide_a, wide_b = edge(2250, 2690), edge(2280, 2700, .0009)
        activity = np.zeros(400, np.float32)
        activity[220:250] = .8
        with patch.object(d, "_align_line_detail",
                          side_effect=[(a, 2400), (b, 2410), (wide_a, 2630), (wide_b, 2640)]) as align:
            result = d.align_dialogue([current], [emission("mms"), emission()], [], activity=activity)[0]
        self.assertEqual(result, replace(d.fuse(a, b), speech_end=2500))
        self.assertEqual(align.call_count, 4)

    def test_confidence_floor_keeps_equality_and_skips_vote_and_widening(self):
        current = line(start=1200, end=1600)
        accepted, rejected = edge(350, 1020, .001), edge(100, 740, .0009)
        activity = np.zeros(300, np.float32)
        activity[35:85] = .8
        models = [emission("mms"), emission()]
        with patch.object(d, "_align_line_detail", side_effect=[(accepted, 900), (rejected, 600)]) as align, \
                patch.object(d, "vote_disagreement") as vote:
            result = d.align_dialogue([current], models, [], activity=activity)[0]
        self.assertEqual(result, replace(accepted, flags=["one_model"]))
        self.assertEqual(align.call_count, 2)
        vote.assert_not_called()
        with patch.object(d, "_align_line_detail", return_value=(rejected, 600)):
            self.assertEqual(d.align_dialogue([current], models, [], activity=activity), [None])

    def test_clip_offset_shift_override_and_noninteger_frame_rounding(self):
        model = emission(frame_ms=20.25)
        model.shift_ms = -12.25
        result = d.align_dialogue([line(start=1200, end=1800)], [model], [], clip_ms=1000)[0]
        self.assertEqual((result.speech_start, result.speech_end), (1190, 1628))

    def test_pseudo_star_nonzero_blank_and_input_unchanged(self):
        model = emission(blank=2, peaks=((10, 0), (30, 1)))
        before = model.log_probs.copy()
        real = viterbi.align
        def align(lp, beats, windows, blank):
            self.assertEqual(blank, 2)
            np.testing.assert_allclose(lp[:, -1], before[:, :2].max(axis=1) - 1)
            self.assertEqual(beats, [[3], [0, 1], [3]])
            self.assertEqual(windows, [(0, 99)] * 3)
            return real(lp, beats, windows, blank=blank)
        with patch.object(viterbi, "align", side_effect=align):
            result = d.align_dialogue([line(end=2000)], [model], [])[0]
        self.assertEqual(result.speech_start, 150)
        np.testing.assert_array_equal(model.log_probs, before)

    def test_mms_own_star_window_truncation_and_inclusive_end(self):
        model = emission("mms", frames=200)
        def align(lp, beats, windows, blank):
            self.assertEqual(lp.shape, (51, 4))  # [int(205/20), int(1205/20)]
            self.assertEqual(beats, [[3], [1, 2], [3]])
            self.assertEqual(windows, [(0, 50)] * 3)
            return np.array([0, 1, 49]), np.array([0, 2, 50]), 0.
        with patch.object(viterbi, "align", side_effect=align):
            result = d.align_dialogue([line(start=705, end=705)], [model], [], window_ms=500)[0]
        self.assertEqual((result.speech_start, result.speech_end), (210, 260))

    def test_rms_150ms_strict_threshold_and_first_qualifying_run(self):
        rms = np.zeros(300)
        rms[64:78] = -40  # 140 ms does not qualify
        rms[80:96] = -20  # exactly percentile80 - 20 does not qualify
        rms[100:115] = -40
        rms[120:140] = -40
        result = d.align_dialogue([line()], [emission()], rms)[0]
        self.assertEqual(result.speech_end, 1000)

    def test_rms_800ms_search_boundary_and_clip_offset(self):
        for begin, expected in ((127, 1270), (128, 620)):
            rms = np.zeros(300)
            rms[begin:begin + 15] = -40
            result = d.align_dialogue([line(start=1200, end=1640)], [emission()], rms, 1000)[0]
            self.assertEqual(result.speech_end, 1000 + expected)

    def test_silence_does_not_end_before_fractional_last_token(self):
        model = emission(frame_ms=20.25)
        rms = np.zeros(300)
        rms[62:77] = -40
        result = d.align_dialogue([line()], [model], rms)[0]
        self.assertEqual(result.speech_end, 628)

    def test_empty_targets_short_windows_and_impossible_paths_abstain(self):
        models = [emission("mms"), emission()]
        self.assertEqual(d.align_dialogue([line("！？漢字"), line("")], models, []), [None, None])
        self.assertEqual(d.align_dialogue([line(start=9000, end=10000)], models, []), [None])
        self.assertEqual(d.align_dialogue([line()], [emission(frames=5, peaks=())], []), [None])
        with patch.object(viterbi, "align", side_effect=ValueError("no valid path")):
            self.assertEqual(d.align_dialogue([line()], models, []), [None])
        self.assertEqual(d.align_dialogue([line()], [], []), [None])

    def test_latin_targets_only_reach_mms(self):
        result = d.align_dialogue([line("AI")], [emission("mms"), emission()], [])[0]
        self.assertEqual((result.speech_start, result.flags), (190, ["one_model"]))

    def test_fusion_boundaries_floor_mean_tie_and_nonmutation(self):
        a, b = edge(101, 999, .4), edge(302, 1200, .8)
        result = d.fuse(a, b)
        self.assertEqual((result.speech_start, result.speech_end, result.conf, result.flags), (302, 1200, .8, ["disagree"]))
        b.speech_start, b.speech_end = 301, 1199
        result = d.fuse(a, b)
        self.assertEqual((result.speech_start, result.speech_end, result.conf, result.flags), (201, 1099, .8, []))
        b.speech_start, b.conf = 302, .4
        self.assertEqual(d.fuse(a, b).speech_start, 101)
        self.assertEqual(d.fuse(None, a).flags, ["one_model"])
        self.assertEqual(d.fuse(a, None).flags, ["one_model"])
        self.assertEqual((a.flags, b.flags), ([], []))
        self.assertIsNone(d.fuse(None, None))

    def test_start_inside_speech_uses_strict_depth_and_open_edges(self):
        for value, runs, expected in (
            (294929, [(294270, 295020)], True),
            (294307, [(294270, 295020)], False),
            (294520, [(294270, 295020)], False),
            (294521, [(294270, 295020)], True),
            (295020, [(294270, 295020)], False),
            (419054, [(None, 419140)], True),
            (419140, [(None, 419140)], False),
            (419992, [(419830, 420220)], False),
            (420081, [(419830, None)], True),
            (419830, [(419830, None)], False),
            (419054, [(None, None)], True),
            (294929, [], False),
        ):
            with self.subTest(value=value, runs=runs):
                self.assertIs(d.start_inside_speech(value, runs), expected)
        self.assertTrue(d.start_inside_speech(294520, [(294270, 295020)], depth_ms=249))

    def test_vocal_vote_disqualifies_only_the_implausible_start(self):
        a, b = edge(294307, 297520, .077), edge(294929, 297501, .159)
        fused = d.fuse(a, b)
        observed = (295110, 297540)
        flags = ["disagree", "voted"]
        distance_vote = d.DialogueEdge("jp", 294929, 297520, .159, flags)
        self.assertEqual(d.vote_disagreement(a, b, fused, observed), distance_vote)
        for plausible in ((False, False), (True, True)):
            with self.subTest(plausible=plausible):
                self.assertEqual(d.vote_disagreement(a, b, fused, observed, start_plausible=plausible),
                                 distance_vote)
        self.assertEqual(d.vote_disagreement(a, b, fused, observed, start_plausible=(True, False)),
                         d.DialogueEdge("jp", 294307, 297520, .159, flags))
        a.conf = .2
        self.assertEqual(d.vote_disagreement(a, b, d.fuse(a, b), (None, None),
                                            start_plausible=(False, True)),
                         d.DialogueEdge("jp", 294929, 297501, .2, flags))

    def test_vocal_vote_combines_boundaries_and_preserves_fused_metadata(self):
        a, b = edge(1000, 2600, .4), edge(1370, 1950, .8)
        a.flags.append("fixture")
        fused = d.fuse(a, b)
        before = copy.deepcopy((a, b, fused))
        self.assertEqual(d.vote_disagreement(a, b, fused, (930, 1890)),
                         d.DialogueEdge("jp", 1000, 1950, .8, ["fixture", "disagree", "voted"]))
        self.assertEqual((a, b, fused), before)

    def test_vocal_vote_undecided_side_follows_the_other_side(self):
        a, b = edge(1000, 1240, .4), edge(200, 760, .8)
        fused = d.fuse(a, b)
        for observed in ((1020, None), (None, 1250), (1550, 1250)):
            with self.subTest(observed=observed):
                self.assertEqual(d.vote_disagreement(a, b, fused, observed),
                                 d.DialogueEdge("jp", 1000, 1240, .8, ["disagree", "voted"]))

    def test_vocal_vote_tolerance_is_inclusive_and_no_vote_keeps_fused(self):
        a, b = edge(1000, 2000, .4), edge(1500, 2500, .8)
        fused = d.fuse(a, b)
        expected = d.DialogueEdge("jp", 1000, 2000, .8, ["disagree", "voted"])
        self.assertEqual(d.vote_disagreement(a, b, fused, (1200, None)), expected)
        self.assertEqual(d.vote_disagreement(a, b, fused, (1201, 2201), tol_ms=201), expected)
        for observed in ((None, None), (1201, 2201), (1500, 2500)):
            with self.subTest(observed=observed):
                self.assertIs(d.vote_disagreement(a, b, fused, observed), fused)
        self.assertEqual(fused.flags, ["disagree"])

    def test_vocal_vote_distance_ties_use_confidence_then_first_model(self):
        for a_conf, b_conf, start, flags in (
            (.4, .8, 1300, ["disagree", "voted"]),
            (.8, .4, 1000, ["disagree"]),
            (.8, .8, 1000, ["disagree"]),
        ):
            with self.subTest(a_conf=a_conf, b_conf=b_conf):
                a, b = edge(1000, 2000, a_conf), edge(1300, 2400, b_conf)
                self.assertEqual(d.vote_disagreement(a, b, d.fuse(a, b), (1150, 2000)),
                                 d.DialogueEdge("jp", start, 2000, .8, flags))

    def test_vocal_vote_rejects_equal_or_reversed_boundaries(self):
        a = edge(1600, 2000, .4)
        for end in (1500, 1600):
            with self.subTest(end=end):
                b = edge(1000, end, .8)
                fused = d.fuse(a, b)
                self.assertIs(d.vote_disagreement(a, b, fused, (1600, end)), fused)
                self.assertEqual(fused.flags, ["disagree"])

    def test_alignment_and_fusion_parity_with_eval(self):
        ref = reference("dialogue_align_eval.py", ["align_line", "fuse"])
        rng = np.random.default_rng(42)
        for _ in range(20):
            a, z = sorted(rng.integers(0, 1500, size=2))
            current = line(start=int(a), end=int(z))
            rms = np.zeros(300)
            silent = int(rng.integers(50, 170))
            rms[silent:silent + 15] = -40
            expected = []
            for name in ("mms", "kana"):
                model = emission(name)
                model.log_probs = rng.dirichlet(np.ones(model.log_probs.shape[1]), len(model.log_probs)).astype(np.float32)
                model.log_probs = np.log(model.log_probs)
                value = ref.align_line(dict(name=name, lp=model.log_probs, frame_ms=model.frame_ms,
                                            vocab=model.vocab, blank=model.blank, star=model.star),
                                       current.kana, current.start, current.end, rms, -20.)
                result = d.align_dialogue([current], [model], rms)[0]
                actual = None if result is None else (result.speech_start, result.speech_end, result.conf)
                self.assertEqual(actual, value)
                expected.append(value)
            values = [None if value is None else edge(*value) for value in expected]
            fused = d.fuse(*values)
            self.assertEqual(None if fused is None else (fused.speech_start, fused.speech_end, fused.conf), ref.fuse(*expected))

    def test_malformed_emissions_fail_before_alignment(self):
        model = emission()
        for field, value in (("frame_ms", 0), ("blank", 9), ("name", "unknown"), ("star", 0)):
            bad = copy.copy(model)
            setattr(bad, field, value)
            with self.subTest(field=field), self.assertRaises(ValueError):
                d.align_dialogue([line()], [bad], [])
        with self.assertRaises(ValueError):
            d.align_dialogue([line()], [model], [np.nan])

    def test_reusable_aligner_validates_and_calculates_silence_once(self):
        models, rms = [emission("mms"), emission()], np.zeros(300)
        lines = [line(start=1200, end=1640), line("")]
        progress = Mock()
        expected = d.align_dialogue(lines, models, rms, 1000, window_ms=700)
        with patch.object(np, "isposinf", wraps=np.isposinf) as validate_emission, \
                patch.object(np, "percentile", wraps=np.percentile) as percentile:
            aligner = d.DialogueAligner(models, rms, clip_ms=1000, window_ms=700)
            self.assertEqual(validate_emission.call_count, 2)
            percentile.assert_called_once_with(rms, 80)
            self.assertEqual(aligner.align(lines, progress), expected)
            self.assertEqual(aligner.align(lines), expected)
            # Viterbi checks its own windows. Count only whole-emission validation.
            checked = [id(call.args[0]) for call in validate_emission.call_args_list]
            for model in models:
                self.assertEqual(checked.count(id(model.log_probs)), 1)
            self.assertEqual(percentile.call_count, 1)
        self.assertEqual([call.args for call in progress.call_args_list], [(1, 2), (2, 2)])

    def test_activity_requires_one_dimensional_floating_data_without_nan(self):
        for activity in (np.ones((2, 2)), [1, 2], [np.nan]):
            with self.subTest(activity=activity), self.assertRaisesRegex(ValueError, "activity"):
                d.DialogueAligner([], [], activity)

    def test_aligner_votes_only_on_disagreement_with_activity_before_end_refinement(self):
        clip = 1003
        # The observed 200/650 ms edges are exactly 600 ms from the window edges.
        lines = [line(start=clip + 800, end=clip + 1250)]
        mms = emission("mms")
        kana = emission(peaks=((25, 1), (45, 2)))
        activity = np.zeros(150, np.float32)
        activity[20:65] = .8

        fused = d.DialogueAligner([mms, kana], [], clip_ms=clip).align(lines)[0]
        self.assertEqual((fused.speech_start, fused.speech_end, fused.flags),
                         (clip + 450, clip + 920, ["disagree"]))
        voting_aligner = d.DialogueAligner([mms, kana], [], activity,
                                           clip_ms=clip, end_refine_ms=0)
        self.assertEqual(voting_aligner.align(lines)[0],
                         d.DialogueEdge("jp", clip + 190, clip + 620,
                                        fused.conf, ["disagree", "voted"]))
        outside_search = line(start=clip + 801, end=clip + 1251)
        self.assertEqual(voting_aligner.align([outside_search]), [fused])
        refined = d.DialogueAligner([mms, kana], [], activity, clip_ms=clip).align(lines)[0]
        self.assertEqual(refined, d.DialogueEdge("jp", clip + 190, clip + 650,
                                                 fused.conf, ["disagree", "voted"]))

        for models, start, flags in (([mms, emission()], 170, []), ([mms], 190, ["one_model"])):
            with self.subTest(flags=flags):
                base = d.DialogueAligner(models, [], clip_ms=clip).align(lines)[0]
                self.assertEqual(base, d.DialogueEdge("jp", clip + start, clip + 620,
                                                      base.conf, flags))
                unchanged = d.DialogueAligner(models, [], activity, clip_ms=clip,
                                              end_refine_ms=0).align(lines)[0]
                self.assertEqual(unchanged, base)
                refined = d.DialogueAligner(models, [], activity, clip_ms=clip).align(lines)[0]
                self.assertEqual(refined, d.DialogueEdge("jp", clip + start, clip + 650,
                                                         base.conf, flags))

    def test_aligner_checks_speech_runs_at_model_starts_in_clip_coordinates(self):
        clip = 293000
        current = line(start=294764, end=297540)
        models = [emission("mms"), emission()]
        a, b = edge(294307, 297520, .077), edge(294929, 297501, .159)
        activity = np.zeros(620, np.float32)
        activity[127:202] = .8
        activity[211:454] = .8
        self.assertEqual(autotime.hint_speech_edges(activity, current.start - clip, current.end - clip),
                         (2110, 4540))
        aligner = d.DialogueAligner(models, [], activity, clip_ms=clip, end_refine_ms=0)
        with patch.object(d, "_align_line_detail", side_effect=[(a, 297510), (b, 297500)]):
            self.assertEqual(aligner.align([current])[0],
                             d.DialogueEdge("jp", 294307, 297520, .159, ["disagree", "voted"]))

    def test_vocal_activity_refines_only_the_fused_end(self):
        models = [emission("mms"), emission()]
        rms = np.zeros(150)
        rms[92:107] = -40
        for clip in (0, 1003):
            lines = [line(start=clip + 200, end=clip + 640)]
            with patch.object(autotime, "speech_segments") as segments:
                original = d.align_dialogue(lines, models, rms, clip)[0]
            segments.assert_not_called()
            self.assertEqual(original.speech_end, clip + 920)
            cases = (
                (((600, 860), (960, 1080)), 860),  # nearest even with a later run
                (((620, 820), (910, 1020)), 820),  # ties prefer the earlier run
                (((700, 1070),), 1070),           # may extend past the fused end
                (((450, 620),), 620),             # -300 ms is included
                (((800, 1220),), 1220),           # +300 ms is included
                (((450, 610),), 920),             # -310 ms is excluded
                (((800, 1230),), 920),            # +310 ms is excluded
            )
            for runs, expected in cases:
                with self.subTest(clip=clip, runs=runs):
                    activity = np.zeros(150, np.float32)
                    for a, b in runs:
                        activity[a // 10:b // 10] = .8
                    refined = d.align_dialogue(lines, models, rms, clip, activity=activity)[0]
                    self.assertEqual(refined, d.DialogueEdge(original.mid, original.speech_start,
                                                             clip + expected, original.conf, original.flags))

    def test_vocal_activity_cannot_trim_before_the_earliest_last_token(self):
        clip = 1003
        rms = np.zeros(150)
        rms[80:95] = -40
        current = line(start=clip + 200, end=clip + 640)
        for frame_ms, run_end, expected in (
            (20., 610, 800),
            (20., 620, 620),
            (20.01, 620, 800),
            (20.01, 630, 630),
            (20.01, 880, 880),
        ):
            with self.subTest(frame_ms=frame_ms, run_end=run_end):
                models = [emission("mms", frame_ms=frame_ms), emission(peaks=((10, 1), (34, 2)))]
                activity = np.zeros(150, np.float32)
                activity[30:run_end // 10] = .8
                result = d.align_dialogue([current], models, rms, clip, activity=activity)[0]
                self.assertEqual(result.speech_end, clip + expected)

    def test_default_end_refinement_accepts_228_ms_and_rejects_301_ms(self):
        activity = np.zeros(150, np.float32)
        activity[20:85] = .8
        aligner = d.DialogueAligner([emission()], [], activity)
        self.assertEqual(aligner.end_refine_ms, 300)
        for aligned_end, expected in ((622, 850), (549, 549)):
            with self.subTest(aligned_end=aligned_end):
                with patch.object(d, "_align_line_detail", return_value=(edge(200, aligned_end), 540)):
                    result = aligner.align([line()])[0]
                self.assertEqual(result, d.DialogueEdge("jp", 200, expected, .9, ["one_model"]))

    def test_refinement_keeps_end_after_start_and_ignores_truncated_runs(self):
        for end_frame, count in ((51, 150), (53, 150), (70, 70)):
            with self.subTest(end_frame=end_frame, count=count):
                activity = np.zeros(count, np.float32)
                activity[20:end_frame] = .8
                with patch.object(d, "_align_line_detail", return_value=(edge(530, 620), 500)):
                    result = d.DialogueAligner([emission()], [], activity).align([line()])[0]
                self.assertEqual((result.speech_start, result.speech_end), (530, 620))

    def test_fresh_import_is_qt_and_model_free(self):
        code = "\n".join(("import sys", f"sys.path.insert(0, {str(ROOT / 'src')!r})",
                          "from subkit.kalign import dialogue",
                          "heavy = ('torch', 'torchaudio', 'transformers', 'demucs', 'sudachipy', 'PySide6')",
                          "assert not any(n == p or n.startswith(p + '.') for n in sys.modules for p in heavy)"))
        proc = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", code], capture_output=True,
                              text=True, encoding="utf-8", timeout=20,
                              creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        self.assertEqual(proc.returncode, 0, proc.stderr)


class DialogueNearWindows(unittest.TestCase):
    def test_disabled_near_keeps_rule5_serialized_output(self):
        current = line(start=1200, end=1600)
        aligner = d.DialogueAligner([emission("mms"), emission()], [])
        expected = (b'{"mid": "jp", "speech_start": 345, "speech_end": 2525, '
                    b'"conf": 0.9, "flags": []}')
        for options in ({}, {"near": (False, False)}):
            with self.subTest(options=options), patch.object(
                d, "_align_line_detail",
                side_effect=[(edge(350, 2450), 2400), (edge(340, 2601), 2450),
                             (edge(100, 2750), 2700), None],
            ):
                result = aligner.align([current], **options)[0]
                self.assertEqual(result.to_json().encode("utf-8"), expected)

    def test_near_finds_the_weaker_voice_inside_the_rough_time(self):
        current = line(start=2000, end=2300)
        model = emission("mms", frames=220, peaks=((70, 1), (75, 2), (105, 1), (110, 2)))
        model.shift_ms = 0
        model.log_probs[105] = np.log([.35, .60, .025, .025])
        model.log_probs[110] = np.log([.35, .025, .60, .025])
        aligner = d.DialogueAligner([model], [])
        wide = aligner.align([current])[0]
        nearby, empty = aligner.align([current, replace(current, kana="")], near=(True, True))
        self.assertEqual((wide.speech_start, wide.speech_end, wide.flags), (1400, 1520, ["one_model"]))
        self.assertEqual((nearby.speech_start, nearby.speech_end, nearby.flags),
                         (2100, 2220, ["one_model", "near"]))
        self.assertIsNone(empty)

    def test_near_start_rejects_earlier_voice_and_keeps_late_tail(self):
        current = line(start=2000, end=2400)
        model = emission("mms", frames=220, peaks=((70, 1), (75, 2), (112, 1), (149, 2)))
        model.shift_ms = 0
        model.log_probs[112] = np.log([.10, .88, .01, .01])
        model.log_probs[149] = np.log([.10, .01, .88, .01])
        aligner = d.DialogueAligner([model], [])
        wide = aligner.align([current])[0]
        nearby = aligner.align([current], near=(True, False))[0]
        self.assertEqual((wide.speech_start, wide.speech_end), (1400, 1520))
        self.assertEqual((nearby.speech_start, nearby.speech_end, nearby.flags),
                         (2240, 3000, ["one_model", "near"]))
        self.assertEqual(d._align_line(current, model, [], -np.inf, 0, 1000),
                         d._align_line(current, model, [], -np.inf, 0, (1000, 1000)))

    def test_only_the_non_near_right_side_can_widen(self):
        current = line("あ", start=2000, end=2400)
        probs = np.tile([.4, .001, .599], (230, 1))
        for frame, target_prob in ((132, .55), (165, .72), (180, .96)):
            probs[frame] = [.03, target_prob, .97 - target_prob]
        log_probs = np.log(probs).astype(np.float32)
        models = [ModelEmission("mms", log_probs, 20., {"a": 1}, 0, star=2, shift_ms=0),
                  ModelEmission("kana", log_probs, 20., {"あ": 1}, 0, star=2, shift_ms=0)]
        aligner = d.DialogueAligner(models, [])

        with patch.object(d, "_align_line_detail", wraps=d._align_line_detail) as align:
            result = aligner.align([current], near=(False, True))[0]
        self.assertEqual((result.speech_start, result.speech_end, result.flags), (2640, 2660, ["near"]))
        self.assertEqual([(call.args[0], call.args[-1]) for call in align.call_args_list],
                         [(current, (1000, 300))] * 2)

        with patch.object(d, "_align_line_detail", wraps=d._align_line_detail) as align:
            result = aligner.align([current], near=(True, False))[0]
        self.assertEqual((result.speech_start, result.speech_end, result.flags),
                         (3600, 3620, ["widened", "near"]))
        wide = replace(current, end=2900)
        self.assertEqual([(call.args[0], call.args[-1]) for call in align.call_args_list],
                         [(current, (300, 1000))] * 2 + [(wide, (300, 1000))] * 2)


class StrayEdges(unittest.TestCase):
    def test_only_adjacent_edges_count_and_own_overlap_prevents_a_drop(self):
        current, neighbour = edge(1000, 1500), edge(1250, 1600, mid="next")
        partial = replace(neighbour, speech_start=1251)
        for name, edges, times, expected in (
            ("half inside next", [current, neighbour], [(0, 900), (1000, 1600)], [True, False]),
            ("half inside own", [current, neighbour], [(750, 1250), (1000, 1600)], [False, False]),
            ("less than half inside next", [current, partial], [(0, 900), (1000, 1600)], [False, False]),
            ("inside previous", [neighbour, current], [(1000, 1500), (1500, 2000)], [False, True]),
            ("missing neighbour", [current, None, neighbour],
             [(0, 900), (900, 1000), (1000, 1600)], [False, False, False]),
            ("empty span", [edge(1300, 1300), neighbour], [(0, 900), (1000, 1600)], [False, False]),
        ):
            with self.subTest(name=name):
                self.assertEqual(d.stray_edges(edges, times), expected)
                self.assertEqual(d.drop_strays(edges, times),
                                 [None if flag else value for flag, value in zip(expected, edges)])

    def test_mutual_overlap_uses_the_original_edges(self):
        edges = [edge(1000, 1500), edge(1100, 1600, mid="next")]
        times = [(0, 700), (700, 1000)]
        before = copy.deepcopy(edges)
        self.assertEqual(d.stray_edges(edges, times), [True, True])
        self.assertEqual(d.drop_strays(edges, times), [None, None])
        kept = d.drop_strays(edges, times, inside=.9)
        self.assertEqual(kept, before)
        self.assertIsNot(kept, edges)
        self.assertEqual(edges, before)

    def test_empty_inputs_and_length_mismatch(self):
        for function in (d.stray_edges, d.drop_strays):
            self.assertEqual(function([], []), [])
            with self.assertRaises(ValueError):
                function([edge()], [])


class DialogueSuggestions(unittest.TestCase):
    # The 0.34.5 default pads aligned ends by 160 ms.
    def test_previous_modes_current_suggested_and_unclamped(self):
        edges = [edge(500, 900), edge(1300, 1700, mid="next")]
        times = [(0, 1600), (1700, 2200)]
        self.assertEqual(d.suggest_times(edges, times, []), [(335, 1060), (1640, 1860)])
        self.assertEqual(d.suggest_times(edges, times, [], previous="current"), [(335, 1060), (1640, 1860)])
        self.assertEqual(d.suggest_times(edges, times, [], previous="suggested"), [(335, 1060), (1135, 1860)])
        self.assertEqual(d.suggest_times(edges, times, [], previous=None), [(335, 1060), (1135, 1860)])

    def test_suggested_previous_falls_back_after_missing_or_collapsed_row(self):
        for first in (None, edge(1000, 500)):
            self.assertEqual(d.suggest_times([first, edge()], [(0, 1000), (1100, 1800)], [],
                                            previous="suggested"), [None, (1040, 1660)])
        with self.assertRaises(ValueError):
            d.suggest_times([], [], [], previous="invalid")

    def test_unclamped_mode_matches_reference_on_overlapping_rows(self):
        ref = reference("dialogue_tpp_eval.py", ["snap", "post_process"])
        times = [(900, 2300), (1100, 1800), (1600, 2100)]
        edges = [edge(), edge(1200, 1700, mid="two"), None]
        params = dict(chain=None, end_before=300, end_after=250, start_before=0,
                      start_after=0, keep_start=0, keep_end=0)
        expected = ref.post_process([dict(start=s, end=e) for s, e in times],
                       [None if e is None else (e.speech_start, e.speech_end) for e in edges],
                       [1300, 1800], *d.DEFAULT_PADDING, 40, params)
        self.assertEqual(d.suggest_times(edges, times, [1300, 1800], previous=None), expected)

    def test_default_padding_and_no_start_snapping(self):
        self.assertEqual(d.suggest_times([edge()], [(900, 1800)], [900, 1800]), [(835, 1800)])
        self.assertEqual(d.suggest_times([edge(50, 300)], [(0, 1000)], []), [(0, 460)])

    def test_keyframe_window_bounds_inclusive_outside_and_ties(self):
        for keyframe, expected in ((1360, 1360), (1910, 1910), (1359, 1660), (1911, 1660)):
            self.assertEqual(d.suggest_times([edge()], [(500, 2000)], [keyframe]), [(835, expected)])
        self.assertEqual(d.suggest_times([edge()], [(500, 2000)], [1610, 1710]), [(835, 1610)])

    def test_next_suggested_start_overlap_clamp_and_chained_end_not_snapped(self):
        edges = [edge(), edge(1800, 2300, mid="next")]
        times = [(900, 1400), (1700, 2500)]
        result = d.suggest_times(edges, times, [1500, 1600, 2000])
        self.assertEqual(result, [(835, 1595), (1635, 2460)])

    def test_next_current_start_when_edge_missing_and_snap_rejected(self):
        times = [(900, 1600), (1800, 2300)]
        self.assertEqual(d.suggest_times([edge(), None], times, [1900]), [(835, 1660), None])
        self.assertEqual(d.suggest_times([edge(end=1700), None], times, [1700]), [(835, 1760), None])

    def test_previous_current_end_plus_gap_even_without_edge(self):
        times = [(0, 1000), (1100, 1800)]
        self.assertEqual(d.suggest_times([None, edge()], times, []), [None, (1040, 1660)])
        self.assertEqual(d.suggest_times([None, edge()], [(0, 1800), times[1]], []), [None, None])

    def test_no_edges_and_length_mismatch(self):
        self.assertEqual(d.suggest_times([], [], []), [])
        self.assertEqual(d.suggest_times([None, None], [(0, 100), (200, 300)], []), [None, None])
        with self.assertRaises(ValueError):
            d.suggest_times([edge()], [], [])

    def test_random_episode_parity_with_eval_and_previous_safety(self):
        ref = reference("dialogue_tpp_eval.py", ["snap", "post_process"])
        rng = np.random.default_rng(713)
        params = dict(chain=None, end_before=300, end_after=250, start_before=0, start_after=0, keep_start=0, keep_end=0)
        for trial in range(20):
            starts = np.cumsum(rng.integers(1800, 3000, 50)).tolist()
            times = [(int(start), int(start + rng.integers(500, 1800))) for start in starts]
            edges = [None if rng.random() < .2 else edge(int(start + rng.integers(-300, 400)),
                                                       int(end + rng.integers(-400, 600)), mid=str(i))
                     for i, (start, end) in enumerate(times)]
            ks = np.sort(rng.integers(0, times[-1][1] + 1000, 300))
            raw = ref.post_process([dict(start=s, end=e) for s, e in times],
                                   [None if e is None else (e.speech_start, e.speech_end) for e in edges],
                                   ks, *d.DEFAULT_PADDING, 40, params)
            expected = []
            for i, value in enumerate(raw):
                if value is None:
                    expected.append(None)
                else:
                    s, e = value
                    s = max(s, times[i - 1][1] + 40) if i else s
                    expected.append((s, e) if e > s else None)
            with self.subTest(trial=trial):
                self.assertEqual(d.suggest_times(edges, times, ks), expected)


class DialogueHabit(unittest.TestCase):
    # Only the 0.34.5 fallback uses 160 ms. Manual samples here still learn 250 ms.
    def samples(self, count=20):
        edges, rows = [], []
        for i in range(count):
            start = i * 3000 + 1000
            edges.append(edge(start, start + 500, mid=str(i)))
            rows.append(dict(mid=str(i), start=start - 165, end=start + 750,
                             time_src=dict(start="manual", end="manual")))
        return edges, rows

    def test_19_20_threshold_and_stored_fallback(self):
        edges, rows = self.samples()
        self.assertEqual(d.learn_habit(edges, rows), (165, 250, "habit", 20, 20))
        self.assertEqual(d.learn_habit(edges, rows[:19]), (165, 160, "default", 19, 19))
        self.assertEqual(d.learn_habit(edges, rows[:19], (80, 90)), (80, 90, "stored", 19, 19))

    def test_both_edges_need_minimum_and_adopted_autotime_do_not_train(self):
        edges, rows = self.samples()
        rows[-1]["time_src"]["end"] = "adopted"
        rows[0]["time_src"]["start"] = "autotime"
        self.assertEqual(d.learn_habit(edges, rows, (0, 100)), (0, 100, "stored", 19, 19))
        rows[0]["time_src"]["start"] = "manual"
        self.assertEqual(d.learn_habit(edges, rows), (165, 160, "default", 20, 19))

    def test_chained_ends_50ms_inclusive_excluded_next_row_without_edge(self):
        edges = [edge(1000, 1500)]
        for gap, n_end in ((-1, 0), (0, 0), (50, 0), (51, 1)):
            rows = [dict(mid="jp", start=835, end=1750), dict(mid="missing", start=1750 + gap, end=2300)]
            self.assertEqual(d.learn_habit(edges, rows, minimum=1)[-2:], (1, n_end))

    def test_explicit_next_start_episode_boundaries_and_partial_manual_edges(self):
        rows = [dict(mid="jp", start=800, end=1800, next_start=None),
                dict(mid="other", start=0, end=100)]
        self.assertEqual(d.learn_habit([edge()], rows, minimum=1), (200, 300, "habit", 1, 1))
        rows[0].update(start=None, next_start=1830)
        self.assertEqual(d.learn_habit([edge()], rows, minimum=1), (165, 160, "default", 0, 0))

    def test_medians_truncate_and_clip_both_directions(self):
        edges, rows = self.samples(2)
        rows[0].update(start=834, end=1750)
        self.assertEqual(d.learn_habit(edges, rows, minimum=2), (165, 250, "habit", 2, 2))
        for onset, offset, expected in ((1000, 1000, (600, 800)), (-1000, -1000, (-100, -200))):
            for e, row in zip(edges, rows):
                row.update(start=e.speech_start - onset, end=e.speech_end + offset, next_start=None)
            self.assertEqual(d.learn_habit(edges, rows, minimum=2)[:2], expected)

    def test_member_matching_missing_edges_and_empty_input(self):
        edges, rows = self.samples(2)
        self.assertEqual(d.learn_habit(list(reversed(edges)), rows, minimum=2), (165, 250, "habit", 2, 2))
        self.assertEqual(d.learn_habit([None, edges[0]], rows, minimum=2)[-2:], (1, 1))
        self.assertEqual(d.learn_habit([], []), (165, 160, "default", 0, 0))

    def test_gold_learning_parity_with_chain_eval(self):
        ref = reference("dialogue_chain_eval.py", ["learn"], ev=SimpleNamespace(DEFAULT_PADDING=d.DEFAULT_PADDING))
        rng = np.random.default_rng(86)
        edges, rows = self.samples(100)
        for i, (e, row) in enumerate(zip(edges, rows)):
            row["start"] = e.speech_start - int(rng.integers(-120, 700))
            row["end"] = e.speech_end + int(rng.integers(-250, 900))
            if i % 3 == 0 and i + 1 < len(rows):
                row["end"] = rows[i + 1]["start"] - 40
            row.pop("time_src")
        data = dict(gold={"A": rows}, mapping={"A": list(range(len(rows)))},
                    edges={"A": [(e.speech_start, e.speech_end) for e in edges]})
        self.assertEqual(d.learn_habit(edges, rows)[:2], ref.learn([data], "A")[:2])


if __name__ == "__main__":
    unittest.main()
