"""Tool-written timing keeps per-edge provenance and timing protection."""
import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from subkit import autotime as at
from subkit.core.autotime_doc import plan
from subkit.core.batch import BatchOptions, adopt_suggestions
from subkit.core.ops import Editor
from subkit.model.document import Member, Run
from subkit.model.serialize import load_document, save_document
from subkit_app import dialogue_alignment as da
from subkit_app.views.dialign_apply import DialogueAlignApplyDialog
from tests.test_autotime import snap_fixture
from tests.test_autotime_doc import document as paired_document, mapping
from tests.test_hint_adopt import document


class ToolTimingTests(unittest.TestCase):
    def test_single_write_records_only_changed_edges_and_undo_redo(self):
        doc = document()
        editor = Editor(doc, {})
        before = copy.deepcopy(doc.members["m"])

        editor.set_group_time("g", start=3600, end=5000, source="tool")
        self.assertEqual(doc.members["m"], before)
        editor.set_group_time("g", start=3280, end=5000, source="tool")
        after = copy.deepcopy(doc.members["m"])
        self.assertEqual((after.start, after.end), (3280, 5000))
        self.assertEqual(after.extra, {"time_manual": True, "time_src": {"start": "tool"}})
        editor.history.undo()
        self.assertEqual(doc.members["m"], before)
        editor.history.redo()
        self.assertEqual(doc.members["m"], after)

    def test_crossing_the_end_records_both_changed_edges(self):
        doc = document()
        Editor(doc, {}).set_group_time("g", start=6000, source="tool")
        member = doc.members["m"]
        self.assertEqual((member.start, member.end), (6000, 7400))
        self.assertEqual(member.extra["time_src"], {"start": "tool", "end": "tool"})

    def test_batch_write_preserves_legacy_edges_and_round_trips(self):
        doc = paired_document(2)
        editor = Editor(doc, {})
        doc.members["original0"].extra["time_manual"] = True
        before = copy.deepcopy(doc.members)
        editor.set_group_times([("g0", 900, None), ("g1", None, 32000)],
                               label="工具调整", source="tool")
        self.assertEqual(doc.members["original0"].extra,
                         {"time_manual": True, "time_src": {"start": "tool", "end": "manual"}})
        self.assertEqual(doc.members["translation0"].extra,
                         {"time_manual": True, "time_src": {"start": "tool"}})
        for mid in ("original1", "translation1"):
            self.assertEqual(doc.members[mid].extra,
                             {"time_manual": True, "time_src": {"end": "tool"}})
        after = copy.deepcopy(doc.members)
        editor.history.undo()
        self.assertEqual(doc.members, before)
        editor.history.redo()
        self.assertEqual(doc.members, after)

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "document.json"
            save_document(doc, path)
            self.assertEqual(load_document(path).members, after)

    def test_tool_edges_are_excluded_from_both_habit_sample_paths(self):
        doc = document()
        editor = Editor(doc, {})
        editor.set_group_time("g", start=3280, source="tool")
        editor.set_group_time("g", end=5160)
        doc.groups[0].state = "confirmed"
        _, rows = da.habit_samples(doc, {})
        self.assertEqual(rows[0]["time_src"], {"start": "other", "end": "manual"})

        curve = np.zeros(800, np.float32)
        curve[355:500] = .8
        result = at.calibrate_manual_hint_padding([(curve, doc)], (100, 160))
        self.assertEqual((result.onset_samples, result.offset_samples), (0, 1))

    def test_autotime_protects_a_group_with_one_tool_edge(self):
        doc = paired_document(2)
        editor = Editor(doc, {})
        editor.set_group_time("g0", start=900, target="original", source="tool")
        before = copy.deepcopy(doc.members_of(doc.groups[0]))
        preview = plan(doc, {}, None, mapping_override=mapping())
        self.assertEqual(preview.protected_count, 1)
        self.assertEqual([group.group_id for group in preview.changes], ["g1"])
        editor.apply_autotime(preview)
        self.assertEqual(doc.members_of(doc.groups[0]), before)

    def test_batch_adoption_protects_a_group_with_one_tool_edge(self):
        doc = paired_document(2)
        editor = Editor(doc, {})
        editor.set_group_time("g0", start=900, target="original", source="tool")
        before = copy.deepcopy(doc.members_of(doc.groups[0]))
        with patch("subkit.core.batch.suggest_group_times", return_value=(31100, 31900)) as suggest:
            self.assertEqual(adopt_suggestions(editor, snap_fixture(), BatchOptions()), 1)
        self.assertEqual(suggest.call_count, 1)
        self.assertEqual(suggest.call_args.args[1:], (31000, 31800))
        self.assertEqual(doc.group_time(doc.groups[1]), (31100, 31900))
        self.assertEqual(doc.members_of(doc.groups[0]), before)

    def test_edge_source_priority_on_ties_ignores_interior_manual_edges(self):
        doc = paired_document(1)
        group = doc.groups[0]
        original, translation = doc.members_of(group)
        original.extra["time_src"] = {"start": "tool", "end": "tool"}
        inner = copy.deepcopy(original)
        inner.id = "inner"
        inner.start += 10
        inner.end -= 10
        inner.extra["time_src"] = {"start": "manual", "end": "manual"}
        doc.members[inner.id] = inner
        group.members.append(inner.id)

        for provenance, expected in (("autotime", "tool"), ("adopted", "adopted"), ("manual", "manual")):
            translation.extra["time_src"] = {"start": provenance, "end": provenance}
            for order in ([original.id, translation.id, inner.id], [translation.id, original.id, inner.id]):
                with self.subTest(provenance=provenance, order=order):
                    group.members[:] = order
                    self.assertEqual(da.edge_sources(doc, group), (expected, expected))

    def test_realign_treats_tool_as_other(self):
        doc = document(1000, 3000)
        editor = Editor(doc, {})
        editor.set_group_time("g", start=1100, source="tool")
        editor.set_group_time("g", end=2900, source="adopted")
        group = doc.groups[0]
        current = doc.group_time(group)
        for at_time, expected in ((current, (False, (True, True))),
                                  ((1000, current[1]), (True, (False, True)))):
            for source in ("tool", "autotime"):
                with self.subTest(at_time=at_time, source=source):
                    doc.members["m"].extra["time_src"]["start"] = source
                    row = {"at": at_time, "near": (True, True)}
                    self.assertEqual(da._realign_mode(doc, group, {}, [row], current,
                                                      follow_user=True, force_near=False),
                                     expected)


class ToolTimingApplyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_whole_episode_apply_protects_and_labels_each_edge(self):
        doc = document(1000, 3000)
        editor = Editor(doc, {})
        editor.set_group_time("g", start=1100, source="tool")
        editor.set_group_time("g", end=2900)
        records = {"m": dict(mid="m", signature=da.signature(doc, doc.members["m"]),
                             speech_start=1300, speech_end=2600, conf=.9, flags=[])}
        dialog = DialogueAlignApplyDialog(doc, records, [], (165, 160))
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(dialog.rows[0].suggested, (1135, 2760))
        self.assertEqual(dialog.table.item(0, 7).text(), "手调过／工具调整过")
        for check_column, time_column, label in ((2, 3, "工具调整过"), (4, 5, "手调过")):
            with self.subTest(label=label):
                item = dialog.table.item(0, check_column)
                self.assertEqual(item.text(), label)
                self.assertEqual(item.checkState(), Qt.CheckState.Unchecked)
                self.assertTrue(item.flags() & Qt.ItemFlag.ItemIsEnabled)
                self.assertTrue(item.flags() & Qt.ItemFlag.ItemIsUserCheckable)
                self.assertEqual(item.foreground().color().name(), "#808080")
                self.assertEqual(dialog.table.item(0, time_column).foreground().color().name(), "#808080")
        self.assertEqual(dialog.checked_changes(), [])
        dialog.table.item(0, 2).setCheckState(Qt.CheckState.Checked)
        self.assertEqual(dialog.checked_changes(), [("g", 1135, None)])
    def test_relabel_changes_only_the_source_of_extreme_lines_in_one_undo_step(self):
        doc = document()
        doc.groups[0].members.append("t")
        doc.members["t"] = Member("t", "g", "zh", "translation", "dialogue", 3700, 5000,
                                  runs=[Run("譯", ins="j", b=1)])
        editor = Editor(doc, {})
        editor.set_group_time("g", start=3280, end=4800, target="original", source="manual")
        before = copy.deepcopy(doc.members)

        self.assertEqual(editor.relabel_time_source([("g", "start"), ("g", "end")], "tool", label="改标"), 2)
        self.assertEqual((doc.members["m"].start, doc.members["m"].end), (3280, 4800))
        self.assertEqual(doc.members["m"].extra["time_src"], {"start": "tool", "end": "manual"})
        self.assertEqual(doc.members["t"].extra, {"time_src": {"end": "tool"}, "time_manual": True})
        self.assertEqual(da.edge_sources(doc, doc.groups[0]), ("tool", "tool"))
        self.assertEqual(editor.relabel_time_source([("g", "start")], "tool"), 0)
        editor.history.undo()
        self.assertEqual(doc.members, before)

    def test_relabel_converts_legacy_hand_timing_and_rejects_unknown_values(self):
        doc = document()
        doc.members["m"].extra["time_manual"] = True
        editor = Editor(doc, {})
        self.assertEqual(editor.relabel_time_source([("g", "end")], "tool"), 1)
        self.assertEqual(doc.members["m"].extra["time_src"], {"start": "manual", "end": "tool"})
        self.assertEqual(da.manual_edges(doc, doc.groups[0]), {"start": "manual", "end": "other"})
        with self.assertRaises(ValueError):
            editor.relabel_time_source([("g", "end")], "script")
        with self.assertRaises(ValueError):
            editor.relabel_time_source([("g", "middle")], "tool")
