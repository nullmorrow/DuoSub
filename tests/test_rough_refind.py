"""Rough dialogue re-finding, including an optional read-only E06 cache check."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from PySide6.QtCore import QCoreApplication
from PySide6.QtGui import QKeySequence, QShortcutEvent
from PySide6.QtWidgets import QApplication, QLineEdit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from subkit.audio import AudioFeatures, ffmpeg_audio_index
from subkit.core.ops import Editor
from subkit.kalign import cache, dialogue
from subkit.model.document import Document, Group, Member, Run
from subkit.model.serialize import read_json
from subkit_app import dialogue_alignment as da
from tests import test_dialign_ui as ui


def record(doc, member, edge, *, at=(1000, 3000), near=(False, False)):
    return dict(mid=member.id, signature=da.signature(doc, member), rule=5,
                speech_start=edge[0], speech_end=edge[1], conf=.9, flags=[],
                at=list(at), near=list(near))


class StubAligner:
    def __init__(self, *, abstain=False):
        self.calls = []
        self.abstain = abstain

    def align(self, lines, *, near=(False, False)):
        line, = lines
        self.calls.append((line.mid, near))
        if self.abstain:
            return [None]
        return [dialogue.DialogueEdge(line.mid, line.start + 200, line.end - 240, .9,
                                      ["near"] if any(near) else [])]


class RoughRefindTests(unittest.TestCase):
    def setUp(self):
        self.group = Group("g")
        self.doc = Document("test", groups=[self.group])
        self.editor = Editor(self.doc, {})
        self.member = self.add_member("jp", "かな")
        self.records = {"jp": record(self.doc, self.member, (1200, 2760))}
        self.aligner = StubAligner()

    def add_member(self, mid, text, start=1000, end=3000, *, lane="original"):
        lang = "ja" if lane == "original" else "zh-Hans"
        member = Member(mid, "g", lang, lane, "dialogue", start, end,
                        runs=[Run(text, ins=mid, b=len(text))])
        self.doc.members[mid] = member
        self.group.members.append(mid)
        return member

    def set_time(self, **kwargs):
        self.editor.set_group_time("g", **kwargs)

    def realign(self, **kwargs):
        return da.realign_group(self.doc, self.group, self.records, self.aligner, **kwargs)

    def assert_row(self, mid, edge, at, near, flags):
        row = self.records[mid]
        self.assertEqual((row["speech_start"], row["speech_end"]), edge)
        self.assertEqual((row["at"], row["near"], row["flags"]), (at, near, flags))
        self.assertEqual(row["rule"], 5)

    def test_manual_relocation_refinds_once_without_text_edit_flag(self):
        self.set_time(start=5000, end=7000)
        self.assertEqual(self.realign(), 1)
        self.assert_row("jp", (5200, 6760), [5000, 7000], [True, True], ["near"])
        self.assertEqual(self.realign(), 0)
        self.assertEqual(self.aligner.calls, [("jp", (True, True))])

    def test_manual_fine_tuning_at_half_overlap_keeps_record(self):
        old = self.records["jp"]
        self.set_time(start=1980)
        self.assertEqual(self.realign(), 0)
        self.assertIs(self.records["jp"], old)
        self.assertEqual(self.aligner.calls, [])

    def test_only_manual_start_refinds_asymmetrically(self):
        self.set_time(start=1981)
        self.assertEqual(da.edge_sources(self.doc, self.group), ("manual", "other"))
        self.assertEqual(self.realign(), 1)
        self.assert_row("jp", (2181, 2760), [1981, 3000], [True, False], ["near"])
        self.assertEqual(self.aligner.calls, [("jp", (True, False))])

    def test_partial_adoption_preserves_manual_side_and_cached_edge(self):
        self.set_time(start=5000, end=7000)
        self.assertEqual(self.realign(), 1)
        self.set_time(start=5035, source="adopted")
        self.assertEqual(da.edge_sources(self.doc, self.group), ("adopted", "manual"))
        self.assertEqual(self.realign(), 0)
        self.assert_row("jp", (5200, 6760), [5000, 7000], [True, True], ["near"])
        self.assertEqual(self.aligner.calls, [("jp", (True, True))])

    def test_undo_releases_near_and_restores_wide_edge(self):
        wide = self.records["jp"].copy()
        self.set_time(start=5000, end=7000)
        self.assertEqual(self.realign(), 1)
        self.editor.history.undo()
        self.assertEqual(self.doc.group_time(self.group), (1000, 3000))
        self.assertEqual(da.edge_sources(self.doc, self.group), ("other", "other"))
        self.assertEqual(self.realign(), 1)
        self.assertEqual(self.records["jp"], wide)
        self.assertEqual(self.realign(), 0)
        self.assertEqual(self.aligner.calls, [("jp", (True, True)), ("jp", (False, False))])

    def test_undo_to_adopted_time_refinds_when_the_edge_left_it(self):
        self.set_time(start=5000, end=7000)
        self.assertEqual(self.realign(), 1)
        self.set_time(start=5035, end=6927, source="adopted")
        self.assertEqual(self.realign(), 0)
        self.set_time(start=9000, end=11000)
        self.assertEqual(self.realign(), 1)
        self.editor.history.undo()
        self.assertEqual(da.edge_sources(self.doc, self.group), ("adopted", "adopted"))
        self.assertEqual(self.realign(), 1)
        self.assert_row("jp", (5235, 6687), [5035, 6927], [True, True], ["near"])
        self.assertEqual(self.realign(), 0)
        self.assertEqual(self.aligner.calls, [("jp", (True, True))] * 3)

    def test_undo_to_adopted_time_keeps_an_edge_still_inside_it(self):
        self.set_time(start=5000, end=7000)
        self.realign()
        self.set_time(start=5035, end=6927, source="adopted")
        self.set_time(end=7100)
        self.assertEqual(self.realign(), 1)
        self.editor.history.undo()
        self.assertEqual(self.realign(), 0)
        self.assert_row("jp", (5235, 6860), [5035, 7100], [True, True], ["near"])

    def test_adopting_after_abstention_does_not_refind(self):
        self.aligner.abstain = True
        self.set_time(start=5000, end=7000)
        self.assertEqual(self.realign(), 1)
        self.set_time(start=5035, end=6927, source="adopted")
        self.assertEqual(self.realign(), 0)
        self.assertEqual(self.aligner.calls, [("jp", (True, True))])

    def test_command_only_mode_refinds_after_undo_but_never_after_a_drag(self):
        self.set_time(start=5000, end=9000)
        self.assertEqual(self.realign(follow_user=False, force_near=True), 1)
        self.set_time(start=5035, end=8927, source="adopted")
        self.set_time(start=8000)
        self.assertEqual(da.edge_sources(self.doc, self.group), ("manual", "adopted"))
        self.assertEqual(self.realign(follow_user=False), 0)
        self.editor.history.undo()
        self.set_time(start=12000, end=14000)
        self.assertEqual(self.realign(follow_user=False, force_near=True), 1)
        self.editor.history.undo()
        self.assertEqual(self.doc.group_time(self.group), (5035, 8927))
        self.assertEqual(self.realign(follow_user=False), 1)
        self.assert_row("jp", (5235, 8687), [5035, 8927], [True, True], ["near"])
        self.assertEqual(self.aligner.calls, [("jp", (True, True))] * 3)

    def test_legacy_record_refinds_once(self):
        del self.records["jp"]["at"], self.records["jp"]["near"]
        self.set_time(start=1981)
        self.assertEqual(self.realign(), 1)
        self.assert_row("jp", (2181, 2760), [1981, 3000], [True, False], ["near"])
        self.assertEqual(self.realign(), 0)
        self.assertEqual(self.aligner.calls, [("jp", (True, False))])

    def test_command_only_mode_allows_force_and_autotime_release(self):
        self.set_time(start=5000, end=7000)
        self.assertEqual(self.realign(follow_user=False), 0)
        self.assertEqual(da.realign_all(self.doc, self.records, self.aligner, follow_user=False), 0)
        self.assertEqual(self.realign(follow_user=False, force_near=True), 1)
        self.assert_row("jp", (5200, 6760), [5000, 7000], [True, True], ["near"])
        self.set_time(start=1000, end=3000, source="autotime")
        self.assertEqual(da.realign_all(self.doc, self.records, self.aligner, follow_user=False), 1)
        self.assert_row("jp", (1200, 2760), [1000, 3000], [False, False], [])
        self.assertEqual(self.aligner.calls, [("jp", (True, True)), ("jp", (False, False))])

    def test_signature_change_keeps_near_and_marks_text_realign(self):
        self.set_time(start=5000, end=7000)
        self.assertEqual(self.realign(), 1)
        member = self.doc.members["jp"]
        member.runs[0].text = "かに"
        new_signature = da.signature(self.doc, member)
        self.assertNotEqual(self.records["jp"]["signature"], new_signature)
        self.assertEqual(self.realign(), 1)
        self.assertEqual(self.records["jp"]["signature"], new_signature)
        self.assert_row("jp", (5200, 6760), [5000, 7000], [True, True], ["near", "realigned"])
        self.assertEqual(self.realign(), 0)

    def test_metadata_survives_save_load(self):
        with tempfile.TemporaryDirectory(prefix="rough-refind-") as tmp:
            root = Path(tmp)
            video = root / "video.bin"
            video.write_bytes(b"cache identity only")
            directory = root / "kalign" / cache.cache_key(video, ffmpeg_audio_index(2), None)
            directory.mkdir(parents=True)
            self.set_time(start=1981)
            self.assertEqual(self.realign(), 1)
            da.save_records(video, 2, root, self.records)
            saved, = read_json(directory / "dialogue.json")
            self.assertEqual((saved["at"], saved["near"]), ([1981, 3000], [True, False]))
            self.assertEqual(da.load_records(video, 2, root), self.records)

    def test_none_near_in_an_in_memory_row_is_treated_as_missing(self):
        self.records["jp"]["near"] = None
        self.assertEqual(self.realign(), 0)
        self.set_time(start=1981)
        self.assertEqual(self.realign(), 1)
        self.assertEqual(self.aligner.calls, [("jp", (True, False))])

    def test_invalid_metadata_drops_only_the_invalid_field(self):
        row = self.records["jp"]
        invalid = {
            "at": (None, [True, 3000], [1000, 3000.0], [3000, 1000], [1000], (1000, 3000)),
            "near": (None, [1, False], [False, 0], ["true", False], [True], (True, False)),
        }
        for field, values in invalid.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    parsed = da.records_from_json([dict(row, **{field: value})])
                    self.assertEqual(parsed, {"jp": {k: v for k, v in row.items() if k != field}})
        self.assertEqual(da.records_from_json([dict(row, at=[3000, 3000])])["jp"]["at"], [3000, 3000])

    def test_follow_keeps_near_on_adopted_side_even_when_its_time_changed(self):
        self.set_time(start=5000, end=7000)
        self.assertEqual(self.realign(), 1)
        self.set_time(end=6800, source="adopted")
        self.set_time(start=4800)
        self.assertEqual(self.realign(), 1)
        self.assert_row("jp", (5000, 6560), [4800, 6800], [True, True], ["near"])
        self.assertEqual(self.realign(), 0)

    def test_release_keeps_near_on_adopted_side(self):
        self.set_time(start=5000, end=7000)
        self.assertEqual(self.realign(), 1)
        self.set_time(end=6800, source="adopted")
        self.set_time(start=4800, source="autotime")
        self.assertEqual(self.realign(), 1)
        self.assert_row("jp", (5000, 6560), [4800, 6800], [False, True], ["near"])
        self.assertEqual(self.realign(), 0)

    def test_moving_already_near_start_earlier_refinds_despite_full_overlap(self):
        self.set_time(start=1981)
        self.assertEqual(self.realign(), 1)
        self.set_time(start=1800)
        self.assertEqual(self.realign(), 1)
        self.assert_row("jp", (2000, 2760), [1800, 3000], [True, False], ["near"])
        self.assertEqual(self.realign(), 0)
        self.assertEqual(self.aligner.calls, [("jp", (True, False)), ("jp", (True, False))])

    def test_no_text_gets_search_metadata_and_converges_with_other_members(self):
        member = self.add_member("punctuation", "？")
        self.assertEqual(da.kana_and_signature(self.doc, member)[0], "")
        self.records[member.id] = record(self.doc, member, (None, None))
        self.add_member("cn", "中文", lane="translation")
        self.set_time(start=5000, end=7000)
        self.assertEqual(self.realign(), 2)
        self.assert_row("jp", (5200, 6760), [5000, 7000], [True, True], ["near"])
        self.assert_row("punctuation", (None, None), [5000, 7000], [True, True], ["no_text"])
        self.assertNotIn("cn", self.records)
        self.assertEqual(self.realign(), 0)
        self.assertEqual(self.aligner.calls, [("jp", (True, True))])

    def test_edge_sources_prioritize_manual_at_extremes_and_keep_legacy_rules(self):
        self.member.extra["time_src"] = {"start": "adopted", "end": "autotime"}
        tied = self.add_member("tied", "かな", lane="translation")
        tied.extra["time_src"] = {"start": "manual", "end": "adopted"}
        inner = self.add_member("inner", "かな", 1100, 2900)
        inner.extra["time_src"] = {"start": "manual", "end": "manual"}
        self.assertEqual(da.edge_sources(self.doc, self.group), ("manual", "adopted"))
        self.assertEqual(da.manual_edges(self.doc, self.group), {"start": "manual", "end": "other"})
        tied.extra["time_src"] = {"start": "autotime", "end": "autotime"}
        self.assertEqual(da.edge_sources(self.doc, self.group), ("adopted", "other"))
        self.group.state = "confirmed"
        del tied.extra["time_src"]["end"]
        self.assertEqual(da.edge_sources(self.doc, self.group), ("adopted", "manual"))
        self.group.state = "auto"
        tied.extra = {"time_manual": True}
        self.assertEqual(da.edge_sources(self.doc, self.group), ("manual", "manual"))

    def test_existing_rule_updates_only_stale_or_missing_members_using_group_near(self):
        current = self.records["jp"]
        current.update(near=[True, False], flags=["near"])
        stale = self.add_member("stale", "かな")
        self.records["stale"] = record(self.doc, stale, (1200, 2760), at=(500, 3000))
        self.records["stale"].update(rule=5.0, flags=["realigned"])
        self.add_member("missing", "かな")
        self.assertEqual(self.realign(), 2)
        self.assertIs(self.records["jp"], current)
        self.assert_row("stale", (1200, 2760), [1000, 3000], [True, False], ["near", "realigned"])
        self.assert_row("missing", (1200, 2760), [1000, 3000], [True, False], ["near", "realigned"])
        self.assertEqual(self.realign(), 0)
        self.assertEqual(self.aligner.calls, [("stale", (True, False)), ("missing", (True, False))])

    def test_release_considers_unknown_at_only_for_rows_that_used_near_on_that_side(self):
        self.records["jp"]["near"] = [True, False]
        wide = self.add_member("wide", "かな")
        self.records["wide"] = record(self.doc, wide, (1200, 2760))
        del self.records["wide"]["at"]
        self.assertEqual(self.realign(), 0)
        del self.records["jp"]["at"]
        self.assertEqual(self.realign(), 2)
        for mid in ("jp", "wide"):
            self.assert_row(mid, (1200, 2760), [1000, 3000], [False, False], [])


class RoughRefindUI(unittest.TestCase):
    setUpClass = classmethod(ui.DialogueAlignUI.setUpClass.__func__)
    setUp = ui.DialogueAlignUI.setUp
    dispose = ui.DialogueAlignUI.dispose
    line = ui.DialogueAlignUI.line
    add_line = ui.DialogueAlignUI.add_line
    snapshot = ui.DialogueAlignUI.snapshot

    def install_alignment(self, *, abstain=False):
        rows = {self.first.id: record(self.doc, self.first, (1200, 2760)),
                self.second.id: record(self.doc, self.second, (4200, 4760), at=(4000, 5000))}
        aligner = StubAligner(abstain=abstain)
        self.wave.set_dialogue_records(rows, aligner)
        return aligner, rows

    def press_c(self):
        with patch.object(self.window, "_typing", return_value=False):
            shortcut = self.window.action_hub.action("time.adopt")
            QCoreApplication.sendEvent(shortcut, QShortcutEvent(QKeySequence("C"), 0))

    def press_shift_c(self, focus=None):
        action = self.window.action_hub.action("time.refind")
        with patch.object(QApplication, "focusWidget", return_value=focus):
            QCoreApplication.sendEvent(action, QShortcutEvent(QKeySequence("Shift+C"), 0))

    def test_follow_setting_reaches_waveform_and_episode_realign(self):
        aligner, rows = self.install_alignment()
        group = self.doc.group("g1")
        follow_actions = self.window.wave_panel.dialogue_follow_actions
        for mode, enabled in (("command", False), ("auto", True)):
            with self.subTest(mode=mode):
                follow_actions[mode].trigger()
                self.assertEqual(self.settings.value("dialogue/follow_rough"), mode)
                self.assertIs(self.wave.dialogue_follow_user, enabled)
                with patch.object(da, "realign_group", wraps=da.realign_group) as realign:
                    self.wave.dialogue_edge(group)
                    realign.assert_called_once_with(self.doc, group, rows, aligner, follow_user=enabled)
                with patch.object(da, "realign_all", wraps=da.realign_all) as realign:
                    self.window._realign_dialogue_episode()
                    realign.assert_called_once_with(self.doc, rows, aligner, follow_user=enabled)

    def test_dialogue_edge_does_not_realign_during_live_bar_edge_drag(self):
        aligner, rows = self.install_alignment()
        group = self.doc.group("g1")
        with patch.object(da, "realign_group", wraps=da.realign_group) as realign:
            try:
                for mode in ("start", "end"):
                    with self.subTest(mode=mode):
                        self.wave._drag = {"mode": mode}
                        self.assertIsNotNone(self.wave.dialogue_edge(group))
                        realign.assert_not_called()
            finally:
                self.wave._drag = None
            self.wave.dialogue_edge(group)
            realign.assert_called_once_with(self.doc, group, rows, aligner, follow_user=True)

    def test_shift_c_forces_near_in_command_mode_and_enables_hint_lines(self):
        aligner, rows = self.install_alignment()
        panel = self.window.wave_panel
        self.assertIn("建议来源：按台词对齐；置信：", panel.legend.text())
        self.assertNotIn("在你定的位置附近", panel.legend.text())
        panel.dialogue_follow_actions["command"].trigger()
        panel.btn_hint_lines.setChecked(True)
        panel.btn_hint_lines.setChecked(False)
        self.assertFalse(self.wave.hint_lines)
        self.assertIsNone(self.wave.suggested_times())
        before = self.snapshot()
        history = self.session.editor.history
        undo = len(history.done)

        self.press_shift_c()

        self.assertEqual(self.window.statusBar().currentMessage(), "已按当前位置重找建议")
        self.assertTrue(panel.btn_hint_lines.isChecked())
        self.assertTrue(self.wave.hint_lines)
        self.assertTrue(panel.btn_adopt_time.isEnabled())
        self.assertIn("建议来源：按台词对齐（在你定的位置附近）", panel.legend.text())
        self.assertEqual(aligner.calls, [(self.first.id, (True, True))])
        self.assertEqual(rows[self.first.id]["near"], [True, True])
        self.assertTrue(self.wave.dialogue_dirty)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(history.done), undo)

    def test_shift_c_when_alignment_abstains_with_or_without_energy(self):
        panel = self.window.wave_panel
        self.project.data["settings"] = {"hint_padding": {"mode": "fixed", "fixed": [100, 160]}}
        panel.set_hint_context(self.project)
        panel.dialogue_follow_actions["command"].trigger()
        aligner, rows = self.install_alignment(abstain=True)
        self.session.editor.set_group_time("g1", start=6000, end=8000)
        activity = np.zeros(1000, np.float32)
        activity[620:750] = .55
        silent = np.zeros_like(activity)
        self.wave._features = AudioFeatures(silent, silent, np.zeros((1000, 128), np.uint8),
                                            silent, snap_activity=activity)
        before = self.snapshot()
        history = self.session.editor.history
        undo = len(history.done)

        self.press_shift_c()

        self.assertEqual(self.window.statusBar().currentMessage(),
                         "当前位置附近没有认出这句台词，改用人声能量建议")
        self.assertIn("建议来源：按人声能量", panel.legend.text())
        self.assertEqual(self.wave.suggested_times(), (6100, 7660))
        self.assertIsNone(rows[self.first.id]["speech_start"])
        self.assertIsNone(rows[self.first.id]["speech_end"])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(history.done), undo)

        self.wave._features = None
        self.wave._hint_cache.clear()
        self.press_shift_c()

        self.assertEqual(self.window.statusBar().currentMessage(), "当前位置附近没有找到建议")
        self.assertIsNone(self.wave.suggested_times())
        self.assertEqual(aligner.calls, [(self.first.id, (True, True))] * 2)
        self.press_c()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(history.done), undo)

    def test_shift_c_reports_missing_aligner_and_ineligible_dialogue(self):
        self.press_shift_c()
        self.assertEqual(self.window.statusBar().currentMessage(),
                         "这一集还没有台词对齐结果，先运行「精确对话轴」")

        aligner, _ = self.install_alignment()
        with patch.object(self.first, "lang", "en"):
            self.press_shift_c()
            self.assertEqual(self.window.statusBar().currentMessage(), "这一组没有可对齐的日文台词")
        self.assertEqual(aligner.calls, [])
        self.assertFalse(self.wave.dialogue_dirty)

    def test_shift_c_ignored_in_karaoke_hidden_non_dialogue_and_while_typing(self):
        aligner, _ = self.install_alignment()
        group = self.doc.group("g1")
        status = self.window.statusBar()
        status.clearMessage()
        for obj, attr, value in ((self.window, "edit_layout", "karaoke"),
                                 (group, "flags", ["hidden"]), (group, "kind", "song")):
            with self.subTest(attr=attr), patch.object(obj, attr, value):
                self.press_shift_c()
                self.assertEqual(status.currentMessage(), "")
        editor = QLineEdit(self.window)
        self.press_shift_c(focus=editor)
        self.assertEqual(status.currentMessage(), "")
        self.assertEqual(aligner.calls, [])
        self.assertFalse(self.wave.dialogue_dirty)

    def test_c_adopts_near_suggestion_without_refinding(self):
        aligner, rows = self.install_alignment()
        self.session.editor.set_group_time("g1", start=6000, end=8000)
        group = self.doc.group("g1")
        self.assertEqual(self.wave.suggested_times(), (6035, 7920))
        near = rows[self.first.id]
        self.press_c()
        self.assertEqual(self.doc.group_time(group), (6035, 7920))
        self.assertEqual(da.edge_sources(self.doc, group), ("adopted", "adopted"))
        self.assertEqual(self.wave.suggested_times(), (6035, 7920))
        self.press_c()
        self.assertEqual(self.doc.group_time(group), (6035, 7920))
        self.assertIs(rows[self.first.id], near)
        self.assertEqual(aligner.calls, [(self.first.id, (True, True))])

    def test_abstention_uses_energy_then_c_does_nothing_without_energy(self):
        self.project.data["settings"] = {"hint_padding": {"mode": "fixed", "fixed": [100, 160]}}
        self.window.wave_panel.set_hint_context(self.project)
        aligner, rows = self.install_alignment(abstain=True)
        self.assertEqual(self.wave.suggested_times(), (1100, 2920))
        activity = np.zeros(1000, np.float32)
        activity[620:750] = .55
        silent = np.zeros_like(activity)
        self.wave._features = AudioFeatures(silent, silent, np.zeros((1000, 128), np.uint8),
                                            silent, snap_activity=activity)
        self.session.editor.set_group_time("g1", start=6000, end=8000)
        row = rows[self.first.id]
        self.assertEqual((row["speech_start"], row["speech_end"]), (None, None))
        self.assertEqual((row["at"], row["near"], row["flags"]), ([6000, 8000], [True, True], []))
        hints = self.wave._current_dialogue_hint()
        self.assertEqual(hints["source"], "energy")
        self.assertEqual(hints["suggested"], (6100, 7660))
        self.assertIn("建议来源：按人声能量", self.window.wave_panel.legend.text())
        self.wave._features = None
        self.wave._hint_cache.clear()
        self.wave._refresh_hints()
        self.assertIsNone(self.wave.suggested_times())
        self.press_c()
        self.assertEqual(self.doc.group_time(self.doc.group("g1")), (6000, 8000))
        self.assertEqual(aligner.calls, [(self.first.id, (True, True))])


class RoughRefindE06(unittest.TestCase):
    """E06 row 283 against the real cached emissions, with the row itself fixed here.

    The project is only read for the video (the cache key) and the dialogue cache. The user has since
    adopted a suggestion on this row, so its text, provenance and the historical rough timing are
    embedded instead of read from the live document.
    """
    GID, MID = "g_01a22726639aee4ad405", "m_01a22726639a0f236f04"
    TEXT = "うん？"
    ROUGH = (962726, 963452)  # the user's manual rough timing on 2026-12-05, both ends dragged by hand

    def test_real_e06_row_283(self):
        project = os.environ.get("DUOSUB_ROUGH_REFIND_E06_PROJECT")
        if not project:
            self.skipTest("Set DUOSUB_ROUGH_REFIND_E06_PROJECT to the real E06 project with its cache")
        root = Path(project)
        try:
            entry = next(row for row in read_json(root / "subkit-project.json")["episodes"]
                         if row["id"] == "S01E06")
            episode = root / entry["path"]
            media = read_json(episode / "episode.json")["media"]
            video, track = media["video"]["path"], media.get("audio_track")
            cache_root = root / "cache"
            directory = cache_root / "kalign" / cache.cache_key(video, ffmpeg_audio_index(track), None)
            if not cache.dialogue_cache_complete(directory):
                self.skipTest("E06 dialogue cache is unavailable")
        except (FileNotFoundError, PermissionError) as exc:
            self.skipTest(f"E06 project or cache is unavailable: {exc}")
        aligner = da.load_aligner(video, track, cache_root)
        if aligner is None:
            try:
                for name in ("rms.npy", "activity.npy", "mms.json", "mms.npy", "kana.json", "kana.npy"):
                    with (directory / name).open("rb") as stream:
                        stream.read(1)
            except (FileNotFoundError, PermissionError) as exc:
                self.skipTest(f"E06 cache is unavailable: {exc}")
            self.fail("E06 cache is readable but failed aligner validation")
        group = Group(self.GID)
        doc = Document("S01E06", groups=[group])
        member = Member(self.MID, group.id, "ja", "original", "dialogue", *self.ROUGH,
                        runs=[Run(self.TEXT, ins=self.MID, b=len(self.TEXT))],
                        extra={"time_src": {"start": "manual", "end": "manual"}})
        doc.members[member.id] = member
        group.members.append(member.id)
        at = doc.group_time(group)
        self.assertEqual(at, self.ROUGH)
        self.assertEqual(da.edge_sources(doc, group), ("manual", "manual"))
        members = [member for member in doc.members_of(group) if da.eligible(member)]
        da.prefetch_groups(doc, [group])
        lines = [dialogue.DialogueLine(group.id, member.id, *at, *da.kana_and_signature(doc, member))
                 for member in members]
        records = {}
        for member, edge in zip(members, aligner.align(lines)):
            bounds = (None, None) if edge is None else (edge.speech_start, edge.speech_end)
            records[member.id] = record(doc, member, bounds, at=at)
        self.assertEqual(da.realign_group(doc, group, records, aligner, follow_user=False), 0)
        wide = da.group_edge(doc, group, records)
        self.assertIsNotNone(wide)
        self.assertEqual((wide.speech_start, wide.speech_end), (962416, 962660))
        self.assertEqual(da.realign_group(doc, group, records, aligner), len(members))
        near = da.group_edge(doc, group, records)
        self.assertIsNotNone(near)
        self.assertLessEqual(abs(near.speech_start - 962905), 10)
        self.assertLessEqual(abs(near.speech_end - 963200), 10)
        self.assertEqual(da.realign_group(doc, group, records, aligner), 0)
