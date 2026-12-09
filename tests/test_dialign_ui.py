"""Dialogue analysis wiring offscreen, with fake runner/cache and no models."""
import copy
import json
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PySide6.QtCore import QCoreApplication, QSettings, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcutEvent

from tests import test_karaoke_ui as base
from tests.test_kalign_ui import FakeRunner
from subkit.audio import ffmpeg_audio_index
from subkit.flicker import flicker_limit_ms, shown_gap_ms
from subkit.kalign import cache, dialogue, worker
from subkit_app.dialogue_alignment import (habit_samples, load_aligner, load_records, records_from_json,
                                           save_records, signature)


class DialogueAlignUI(unittest.TestCase):
    # The 0.34.5 default pads aligned ends by 160 ms.
    setUpClass = classmethod(base.KaraokeUI.setUpClass.__func__)
    dispose = base.KaraokeUI.dispose
    line = base.KaraokeUI.line
    snapshot = base.KaraokeUI.snapshot

    def setUp(self):
        base.KaraokeUI.setUp(self)
        self.project.save = Mock()
        self.project.episode_ids = Mock(return_value=[])
        self.episode.video = self.path / "fake.mkv"
        self.episode.video.write_bytes(b"fake video identity, never decoded")
        self.episode.data = {"media": {"audio_track": 2}}
        self.window.kalign_runner_factory = FakeRunner
        p = patch("subkit.kalign.available", return_value=(True, []))
        p.start()
        self.addCleanup(p.stop)
        self.first = self.add_line("かな", "g1", 1000, 3000)
        self.second = self.add_line("かに", "g2", 4000, 5000)
        self.window.wave_panel.set_hint_context(self.project)
        self.window.select_group("g1")
        self.wave.hint_lines = True

    def add_line(self, text, gid, start, end, *, reading=""):
        member = self.line(text, gid=gid, timed=False, reading=reading)
        member.role = "dialogue"
        member.start, member.end = start, end
        self.doc.group(gid).kind = "dialogue"
        return member

    def rows(self):
        return [dict(mid=m.id, signature=dialogue.spoken_kana(self.doc, m)[1],
                     speech_start=a, speech_end=b, conf=.9, flags=flags, rule=dialogue.FUSION_RULE)
                for m, a, b, flags in ((self.first, 1300, 2600, []),
                                      (self.second, 4200, 4800, ["disagree"]))]

    def start(self):
        self.window._start_dialogue_align()
        self.assertIsNotNone(self.window._dialign_runner)
        return self.window._dialign_runner

    def finish(self):
        runner = self.start()
        runner.finished.emit(self.rows())
        return self.window._dialign_results

    def start_background(self):
        with patch("subkit_app.mainwindow.app_help.ProgressDialog") as progress:
            self.window._maybe_start_auto_dialogue()
        progress.assert_not_called()
        runner = self.window._dialign_runner
        self.assertIsNotNone(runner)
        self.assertIsNone(self.window._dialign_dialog)
        self.assertTrue(self.window._dialign_context["background"])
        self.assertEqual(runner.request.options, {"allow_download": False})
        self.assertFalse(self.window.lbl_dialign.isHidden())
        self.assertFalse(self.window.btn_dialign_cancel.isHidden())
        return runner

    def assert_background_idle(self):
        self.assertIsNone(self.window._dialign_context)
        self.assertIsNone(self.window._dialign_runner)
        self.assertTrue(self.window.lbl_dialign.isHidden())
        self.assertTrue(self.window.btn_dialign_cancel.isHidden())

    def switch_episode(self, eid):
        episode = copy.copy(self.episode)
        episode.id = eid
        episode.document = copy.deepcopy(self.doc)
        self.project.episode = Mock(return_value=episode)
        with patch.object(self.window, "_load_media"), patch.object(self.window, "_offer_autosave_recovery"), \
                patch.object(base.EpisodeSession, "request_preview"):
            self.window._switch_episode(eid)
        self.assertIs(self.window.session.episode, episode)

    def test_episode_switch_cancels_background_and_only_new_timer_can_start(self):
        with patch.object(QTimer, "singleShot") as timer:
            self.switch_episode("E02")
            delay, owner, start_e02 = timer.call_args.args
            self.assertEqual(delay, 1500)
            self.assertIs(owner, self.window)
            self.assert_background_idle()
            start_e02()
            runner = self.window._dialign_runner
            self.assertIsNotNone(runner)
            self.switch_episode("E03")
            start_e03 = timer.call_args.args[-1]
        runner.cancel.assert_called_once()
        runner.finished.emit(self.rows())
        runner.failed.emit(worker.MODELS_MISSING)
        self.assertFalse(self.window._dialign_models_missing)
        self.assertFalse(self.wave.dialogue_records)
        start_e02()
        self.assert_background_idle()
        start_e03()
        self.assertIs(self.window._dialign_context["session"], self.window.session)
        self.assertTrue(self.window._dialign_context["background"])

    def test_pending_timer_is_ignored_after_close_or_replacement(self):
        with patch.object(QTimer, "singleShot") as timer:
            self.switch_episode("E02")
            start_e02 = timer.call_args.args[-1]
            self.switch_episode("E03")
            start_e03 = timer.call_args.args[-1]
        start_e02()
        self.assert_background_idle()
        self.assertTrue(self.window.close_session())
        start_e03()
        self.assert_background_idle()

    def test_auto_mode_starts_with_real_qt_timer(self):
        from PySide6.QtCore import QEventLoop

        loop = QEventLoop()

        def create_runner(parent):
            loop.quit()
            return FakeRunner(parent)

        self.window.kalign_runner_factory = create_runner
        actions = self.window.wave_panel.dialogue_auto_actions
        actions["manual"].trigger()
        actions["auto"].trigger()
        self.assert_background_idle()
        deadline = QTimer(loop)
        deadline.setSingleShot(True)
        deadline.timeout.connect(loop.quit)
        deadline.start(5000)
        loop.exec()
        deadline.stop()
        self.assertIsNotNone(self.window._dialign_runner)
        self.assertTrue(self.window._dialign_context["background"])

    def test_background_start_skips_manual_mode_and_complete_cache(self):
        self.settings.setValue("dialogue/auto_analysis", "manual")
        self.window._maybe_start_auto_dialogue()
        self.assert_background_idle()
        self.settings.setValue("dialogue/auto_analysis", "auto")
        directory = self.write_cached_emissions()
        cache.write_array(directory / "activity.npy", np.zeros(800, np.float32))
        cache.write_json(directory / "dialogue.json", self.rows())
        self.window._maybe_start_auto_dialogue()
        self.assert_background_idle()

    def test_background_start_skips_unavailable_media_and_no_japanese_lines(self):
        self.episode.video = self.path / "missing.mkv"
        self.window._maybe_start_auto_dialogue()
        self.assert_background_idle()
        self.episode.video.write_bytes(b"fixture")
        for member in self.doc.members.values():
            member.lang = "en"
        with patch("subkit_app.mainwindow.QMessageBox.warning") as warning:
            self.window._maybe_start_auto_dialogue()
        warning.assert_not_called()
        self.assertEqual(self.window.statusBar().currentMessage(), "")
        self.assert_background_idle()

    def test_background_progress_and_cancel_button(self):
        runner = self.start_background()
        label, button = self.window.lbl_dialign, self.window.btn_dialign_cancel
        self.assertEqual(label.text(), "精确对话轴（后台）：读取音频")
        self.assertEqual(button.text(), "取消")
        self.assertEqual(button.toolTip(), "停止后台分析；下次打开这一集时继续")
        self.assertEqual((label.help_anchor, button.help_anchor), ("dialogue-align", "dialogue-align"))
        runner.progress.emit(dict(stage="extract", device="cpu"))
        runner.progress.emit(dict(stage="align", done=1, total=2))
        self.assertEqual(label.text(), "精确对话轴（后台）：对齐台词（1/2）（没有可用的显卡，约需 15–20 分钟）")
        button.click()
        runner.cancel.assert_called_once()
        self.assert_background_idle()
        self.assertEqual(self.window.statusBar().currentMessage(), "")

    def test_background_finish_loads_aligner_and_counts_valid_groups_after_realign(self):
        runner = self.start_background()
        rows = self.rows()
        sibling = copy.deepcopy(self.first)
        sibling.id = "second_in_g1"
        self.doc.members[sibling.id] = sibling
        self.doc.group("g1").members.append(sibling.id)
        hidden = self.add_line("かな", "hidden", 7000, 8000)
        self.doc.group("hidden").flags.append("hidden")
        for member in (sibling, hidden):
            rows.append(dict(rows[0], mid=member.id, signature=signature(self.doc, member)))
        self.second.runs[0].text = "かぬ"
        aligner = Mock(spec=dialogue.DialogueAligner)
        aligner.align.return_value = [dialogue.DialogueEdge(self.second.id, 4220, 4700, .9)]
        with patch("subkit_app.dialogue_alignment.load_aligner", return_value=aligner) as load, \
                patch.object(self.window.wave_panel, "recalibrate_dialogue_padding",
                             wraps=self.window.wave_panel.recalibrate_dialogue_padding) as recalibrate:
            runner.finished.emit(rows)
        load.assert_called_once_with(*self.cache_args())
        recalibrate.assert_called_once()
        aligner.align.assert_called_once()
        self.assertIs(self.wave.dialogue_aligner, aligner)
        self.assertTrue(self.wave.dialogue_dirty)
        self.assertIn("realigned", self.wave.dialogue_records[self.second.id]["flags"])
        self.assertIsNone(self.window._dialign_results)
        self.assertEqual(self.window.statusBar().currentMessage(), "精确对话轴已完成：2 句按台词给建议")
        self.assert_background_idle()

    def test_background_failure_and_models_missing_have_no_popup(self):
        runner = self.start_background()
        with patch("subkit_app.mainwindow.QMessageBox.warning") as warning:
            runner.failed.emit("模型错误")
            self.assertEqual(self.window.statusBar().currentMessage(), "精确对话轴（后台）失败：模型错误")
            self.assert_background_idle()
            runner = self.start_background()
            runner.failed.emit(worker.MODELS_MISSING)
        warning.assert_not_called()
        self.assertEqual(self.window.statusBar().currentMessage(),
                         "精确对话轴需要先下载识别模型（约 2.5 GB）：请用「时间轴 → 精确对话轴（按台词对齐）…」开始一次")
        self.assertTrue(self.window._dialign_models_missing)
        with patch.object(QTimer, "singleShot") as timer:
            self.switch_episode("E02")
        timer.call_args.args[-1]()
        self.assert_background_idle()
        self.window.time_menu.aboutToShow.emit()
        self.window.act_dialogue_align.trigger()
        self.assertEqual(self.window._dialign_runner.request.options, {})

    def test_switching_to_manual_stops_and_switching_to_auto_schedules(self):
        runner = self.start_background()
        actions = self.window.wave_panel.dialogue_auto_actions
        actions["manual"].trigger()
        runner.cancel.assert_called_once()
        self.assert_background_idle()
        self.assertEqual(self.window.statusBar().currentMessage(), "已停止后台精确对话轴")
        with patch.object(QTimer, "singleShot") as timer:
            actions["auto"].trigger()
        timer.assert_called_once()
        delay, owner, start = timer.call_args.args
        self.assertEqual(delay, 1500)
        self.assertIs(owner, self.window)
        self.assert_background_idle()
        start()
        self.assertTrue(self.window._dialign_context["background"])

    def test_manual_action_promotes_background_and_preserves_stage(self):
        runner = self.start_background()
        runner.progress.emit(dict(stage="model2", device="cpu"))
        self.window.time_menu.aboutToShow.emit()
        action = self.window.act_dialogue_align
        self.assertTrue(action.isEnabled())
        action.trigger()
        self.assertIs(self.window._dialign_runner, runner)
        runner.cancel.assert_not_called()
        self.assertFalse(action.isEnabled())
        self.assertFalse(self.window._dialign_context["background"])
        self.assertTrue(self.window.lbl_dialign.isHidden())
        self.assertTrue(self.window.btn_dialign_cancel.isHidden())
        self.assertEqual(self.window._dialign_dialog.labelText(),
                         "精确对话轴：识别（2/2）\n没有可用的显卡，CPU 上需要 15–20 分钟")
        self.window.wave_panel.dialogue_auto_actions["manual"].trigger()
        runner.cancel.assert_not_called()
        runner.progress.emit(dict(stage="align", done=2, total=2))
        self.assertIn("对齐台词（2/2）", self.window._dialign_dialog.labelText())
        runner.finished.emit(self.rows())
        self.assertTrue(self.window._dialign_results.isVisible())

    def test_promoted_run_missing_models_restarts_as_manual_run_that_may_download(self):
        runner = self.start_background()
        self.assertEqual(runner.request.options, {"allow_download": False})
        self.window.time_menu.aboutToShow.emit()
        self.window.act_dialogue_align.trigger()
        with patch("subkit_app.mainwindow.QMessageBox.warning") as warning:
            runner.failed.emit(worker.MODELS_MISSING)
        warning.assert_not_called()
        self.assertFalse(self.window._dialign_models_missing)
        restarted = self.window._dialign_runner
        self.assertIsNot(restarted, runner)
        self.assertEqual(restarted.request.options, {})
        self.assertFalse(self.window._dialign_context["background"])
        self.assertIsNotNone(self.window._dialign_dialog)

    def test_auto_karaoke_entry_yields_background_and_starts_song(self):
        runner = self.start_background()
        song = self.line("かな", gid="song", timed=False)
        song.style = "ED.JP"
        self.window.select_group("song")
        self.window._sync_k_menu()
        action = self.window.wave_panel.kauto_scopes["line"]
        self.assertTrue(action.isEnabled())
        action.trigger()
        runner.cancel.assert_called_once()
        self.assert_background_idle()
        self.assertIsNotNone(self.window._kalign_runner)
        self.assertEqual(self.window._kalign_runner.request.kind, "song")
        self.assertEqual(self.window.statusBar().currentMessage(), "已停止后台精确对话轴，下次打开这一集时继续")

    def test_listening_entry_yields_background_and_starts_listening(self):
        from tests.test_listening_mainwindow import ProposalDialog

        runner = self.start_background()
        translation = self.line("中文", gid="target", lane="translation", timed=False)
        translation.role = self.doc.group("target").kind = "dialogue"
        self.window.listening_dialog_factory = ProposalDialog
        self.window.select_group("target")
        self.window._update_group_menu_actions()
        action = self.window.action_hub.action("group.ai_listen")
        self.assertTrue(action.isEnabled())
        action.trigger()
        runner.cancel.assert_called_once()
        self.assert_background_idle()
        self.assertEqual(self.window._listening_context["gid"], "target")
        self.assertEqual(self.window.statusBar().currentMessage(), "已停止后台精确对话轴，下次打开这一集时继续")

    def test_app_exit_cancels_background(self):
        runner = self.start_background()
        self.assertTrue(self.window.close())
        runner.cancel.assert_called_once()
        self.assert_background_idle()

    def test_menu_dependency_video_and_busy_states(self):
        self.window.time_menu.aboutToShow.emit()
        action = self.window.act_dialogue_align
        self.assertEqual(action.text(), "精确对话轴（按台词对齐）…")
        self.assertEqual(action.property("help_anchor"), "dialogue-align")
        self.assertTrue(action.isEnabled())
        with patch("subkit.kalign.available", return_value=(False, ["torch"])):
            self.window.time_menu.aboutToShow.emit()
        self.assertFalse(action.isEnabled())
        self.assertEqual(action.toolTip(), "需要安装 torch、torchaudio、transformers、demucs（见说明「自动 K 轴」）")
        self.start()
        self.window.time_menu.aboutToShow.emit()
        self.assertFalse(action.isEnabled())
        self.window._start_auto_karaoke("line")
        self.assertIsNone(self.window._kalign_runner)
        self.window._cancel_dialogue_align()

    def test_progress_cpu_warning_and_cancel_discard_late_results(self):
        before = self.snapshot()
        runner = self.start()
        self.assertEqual(runner.request.kind, "dialogue")
        self.assertIsNone(runner.request.clip)
        self.assertEqual(len(runner.request.lines), 2)
        for stage, label in (("extract", "读取音频"), ("download", "下载模型"),
                             ("separate", "分离人声"), ("model1", "识别（1/2）"),
                             ("model2", "识别（2/2）"), ("align", "对齐台词（1/2）")):
            runner.progress.emit(dict(stage=stage, done=1, total=2, device="cpu"))
            self.assertIn(label, self.window._dialign_dialog.labelText())
            self.assertIn("没有可用的显卡，CPU 上需要 15–20 分钟", self.window._dialign_dialog.labelText())
        self.window._dialign_dialog.canceled.emit()
        runner.cancel.assert_called_once()
        runner.finished.emit(self.rows())
        self.assertEqual(before, self.snapshot())
        self.assertFalse(self.wave.dialogue_records)

    def test_failure_closes_progress_without_editing(self):
        before = self.snapshot()
        runner = self.start()
        with patch("subkit_app.mainwindow.QMessageBox.warning") as warning:
            runner.failed.emit("模型错误")
        warning.assert_called_once_with(self.window, "精确对话轴", "精确对话轴失败：模型错误")
        self.assertIsNone(self.window._dialign_dialog)
        self.assertEqual(before, self.snapshot())

    def test_result_summary_and_enabled_apply_and_close(self):
        before = self.snapshot()
        dialog = self.finish()
        self.assertEqual(dialog.windowTitle(), "精确对话轴")
        self.assertEqual(dialog.help_anchor, "dialogue-align")
        self.assertFalse(dialog.isModal())
        self.assertEqual(dialog.summary.text(), "已对齐 2 句，0 句没有日文或对不上（用能量判断），1 句两种识别不一致")
        self.assertEqual(dialog.offset.text(), "提前 165 ms，延后 160 ms（默认值）")
        self.assertTrue(dialog.apply_button.isEnabled())
        self.assertEqual(dialog.apply_button.text(), "整集采用…")
        self.assertEqual(before, self.snapshot())
        dialog.close()
        self.window._show_dialogue_results()
        self.assertIs(self.window._dialign_results, dialog)
        self.assertTrue(dialog.isVisible())

    def test_cache_identity_track_and_corrupt_cache(self):
        key = cache.cache_key(self.episode.video, ffmpeg_audio_index(2), None)
        folder = self.path / "kalign" / key
        folder.mkdir(parents=True)
        result = folder / "dialogue.json"
        result.write_text(json.dumps(self.rows(), ensure_ascii=False), encoding="utf-8")
        self.window._load_dialogue_cache()
        self.assertEqual(self.wave.suggested_times(), (1135, 2760))
        self.episode.data["media"]["audio_track"] = 3
        self.window._load_dialogue_cache()
        self.assertFalse(self.wave.dialogue_records)
        self.episode.data["media"]["audio_track"] = 2
        result.write_text("broken", encoding="utf-8")
        self.window._load_dialogue_cache()
        self.assertFalse(self.wave.dialogue_records)

    def test_aligned_hints_legend_and_c_key_adoption_one_undo(self):
        self.finish()
        hints = self.wave._group_hints(self.doc.group("g1"))
        self.assertEqual((hints["start"], hints["end"]), ([1300], [2600]))
        self.assertIn("建议来源：按台词对齐", self.window.wave_panel.legend.text())
        before, undo = self.snapshot(), len(self.session.editor.history.done)
        self.window._typing = Mock(return_value=False)
        shortcut = self.window.action_hub.action("time.adopt")
        QCoreApplication.sendEvent(shortcut, QShortcutEvent(QKeySequence("C"), 0))
        self.assertEqual(self.doc.group_time(self.doc.group("g1")), (1135, 2760))
        self.assertEqual(self.first.extra["time_src"], {"start": "adopted", "end": "adopted"})
        self.assertEqual(len(self.session.editor.history.done), undo + 1)
        self.window.undo()
        self.assertEqual(self.snapshot(), before)
        self.window.redo()
        QCoreApplication.sendEvent(shortcut, QShortcutEvent(QKeySequence("C"), 0))
        self.assertEqual(self.doc.group_time(self.doc.group("g1")), (1135, 2760))

    def test_signature_edit_falls_back_and_reopened_summary_counts_stale(self):
        self.finish()
        self.first.runs[0].text = "かぬ"
        self.wave._refresh_hints()
        self.assertIsNone(self.wave.suggested_times())  # No energy loaded in this test.
        self.assertIn("建议来源：按人声能量", self.window.wave_panel.legend.text())
        self.window._show_dialogue_results()
        self.assertEqual(self.window._dialign_results.stale.text(), "1 句文字改过，需要重新分析")
        self.assertIn("已对齐 1 句，1 句", self.window._dialign_results.summary.text())

    def test_keyframe_snap_is_opt_in_persists_per_project_and_updates_end_only(self):
        from types import SimpleNamespace

        self.finish()
        panel = self.window.wave_panel
        self.assertFalse(panel.dialogue_snap_action.isChecked())
        self.wave._keyframes_loaded(np.array([1100, 2900]))
        # Aligned ends are no longer snapped by default.
        self.assertEqual(self.wave.suggested_times(), (1135, 2760))
        panel.dialogue_snap_action.trigger()
        self.project.save.assert_called_once()
        self.assertIs(self.project.data["settings"]["dialogue_align"]["snap_end"], True)
        self.assertEqual(self.wave.suggested_times(), (1135, 2900))
        panel.set_hint_context(SimpleNamespace(data={}, save=Mock()))
        self.assertFalse(panel.dialogue_snap_action.isChecked())
        self.assertEqual(self.wave.suggested_times(), (1135, 2760))
        panel.set_hint_context(self.project)
        self.assertTrue(panel.dialogue_snap_action.isChecked())
        self.assertEqual(self.wave.suggested_times(), (1135, 2900))
        panel.dialogue_snap_action.trigger()
        self.assertIs(self.project.data["settings"]["dialogue_align"]["snap_end"], False)
        self.assertEqual(self.wave.suggested_times(), (1135, 2760))
        self.first.start, self.first.end = 1000, 4100
        self.window.select_group("g2")
        self.assertEqual(self.wave.suggested_times()[0], 4100)
        self.first.end = 4300
        self.assertEqual(self.wave.suggested_times()[0], 4300)

    def test_auto_analysis_radio_persists_in_qsettings_and_emits(self):
        panel = self.window.wave_panel
        auto, manual = (panel.dialogue_auto_actions[mode] for mode in ("auto", "manual"))
        self.assertEqual(auto.text(), "打开一集时自动分析（推荐）")
        self.assertEqual(manual.text(), "只在手动开始时分析")
        self.assertTrue(auto.isChecked())
        self.assertFalse(manual.isChecked())
        self.assertEqual(auto.toolTip(), manual.toolTip())
        emitted = []
        panel.dialogueAutoChanged.connect(emitted.append)
        manual.trigger()
        self.settings.sync()
        loaded = QSettings(self.settings.fileName(), QSettings.Format.IniFormat)
        self.assertEqual(loaded.value("dialogue/auto_analysis"), "manual")
        panel.set_settings(loaded)
        self.assertFalse(auto.isChecked())
        self.assertTrue(manual.isChecked())
        self.assertEqual(emitted, ["manual"])
        auto.trigger()
        self.assertEqual(loaded.value("dialogue/auto_analysis"), "auto")
        self.assertEqual(emitted, ["manual", "auto"])
        self.assertIsNone(self.window._dialign_context)

    def cache_args(self):
        return self.episode.video, 2, self.path

    def write_cached_emissions(self):
        from tests.test_kalign_dialogue import emission

        directory = self.path / "kalign" / cache.cache_key(self.episode.video, ffmpeg_audio_index(2), None)
        for name in ("mms", "kana"):
            cache.write_emission(directory, emission(name, frames=400, peaks=((65, 1), (70, 2))),
                                 dtype=np.float16)
        cache.write_array(directory / "rms.npy", np.zeros(800, np.float32))
        return directory

    def test_deleted_interjection_realigns_and_survives_adoption_close_and_reload(self):
        self.session.editor.replace_text(self.first.id, "えと、あい")
        directory = self.write_cached_emissions()
        activity = np.zeros(800, np.float32)
        activity[129:153] = .55
        cache.write_array(directory / "activity.npy", activity)
        cache.write_json(directory / "dialogue.json", self.rows())
        self.window._load_dialogue_cache()
        self.assertIsInstance(self.wave.dialogue_aligner, dialogue.DialogueAligner)
        self.assertFalse(self.wave.dialogue_dirty)
        gid, mid = self.first.group, self.first.id
        with patch.object(self.wave.dialogue_aligner, "align", wraps=self.wave.dialogue_aligner.align) as align:
            self.assertEqual(self.wave.suggested_times(), (1135, 2760))
            align.assert_not_called()
            self.session.editor.replace_text(mid, "あい")
            self.assertEqual(self.wave.suggested_times(), (1105, 1690))
            self.assertIn("realigned", self.wave.dialogue_records[mid]["flags"])
            self.window._adopt_timing()
            self.assertEqual(self.doc.group_time(self.doc.group(gid)), (1105, 1690))
            self.assertEqual(self.wave.suggested_times(), (1105, 1690))
            align.assert_called_once()
        self.assertTrue(self.wave.dialogue_dirty)
        self.assertIsNone(self.window._dialign_context)
        self.window._show_dialogue_results()
        self.assertEqual(self.window._dialign_results.stale.text(), "其中 1 句文字改过，已按新文字重新对齐")
        args = self.cache_args()
        self.assertNotEqual(load_records(*args)[mid]["signature"], signature(self.doc, self.doc.members[mid]))
        with patch.object(self.window, "_confirm_session_close", return_value=True):
            self.assertTrue(self.window.close_session())
        self.assertEqual(load_records(*args)[mid]["signature"], signature(self.doc, self.doc.members[mid]))
        self.assertIn("realigned", load_records(*args)[mid]["flags"])
        self.assertIsNone(self.wave.dialogue_aligner)
        self.assertFalse(self.wave.dialogue_dirty)

    def test_old_rules_realign_lazily_and_preserve_only_existing_edit_flags(self):
        self.wave.t0, self.wave.span = 0, 6000
        self.second.start, self.second.end = 15000, 17000
        third = self.add_line("かめ", "g3", 25000, 27000)
        self.window.select_group(self.first.group)
        rows = self.rows()
        rows[0]["rule"] = 2
        rows[1].update(rule=1, flags=["realigned", "disagree"])
        rows.append(dict(mid=third.id, signature=signature(self.doc, third), speech_start=25200,
                         speech_end=26200, conf=.9, flags=[], rule=1))
        result = self.write_cached_emissions() / "dialogue.json"
        cache.write_json(result, rows)
        aligner = Mock(spec=dialogue.DialogueAligner)
        aligner.align.side_effect = [
            [dialogue.DialogueEdge(self.first.id, 1400, 2500, .9, ["disagree", "voted"])],
            [dialogue.DialogueEdge(self.second.id, 15400, 16300, .9)],
            [dialogue.DialogueEdge(third.id, 25400, 26300, .9)],
        ]

        with patch("subkit_app.dialogue_alignment.load_aligner", return_value=aligner):
            self.window._load_dialogue_cache()
        records = self.wave.dialogue_records
        self.assertEqual(self.wave.suggested_times(), (1235, 2660))
        self.assertEqual([call.args[0][0].mid for call in aligner.align.call_args_list],
                         [self.first.id, self.second.id])
        self.assertEqual(records[self.first.id]["flags"], ["disagree", "voted"])
        self.assertEqual(records[self.first.id]["rule"], dialogue.FUSION_RULE)
        self.assertEqual(records[self.second.id]["rule"], dialogue.FUSION_RULE)
        self.assertEqual(records[third.id]["rule"], 1)

        self.window._show_dialogue_results()
        self.assertEqual([call.args[0][0].mid for call in aligner.align.call_args_list],
                         [self.first.id, self.second.id, third.id])
        self.assertEqual(records[self.second.id]["flags"], ["realigned"])
        self.assertEqual(self.window._dialign_results.stale.text(), "其中 1 句文字改过，已按新文字重新对齐")
        self.assertTrue(self.wave.dialogue_dirty)

        self.assertTrue(self.window.close_session())
        saved = {row["mid"]: row for row in json.loads(result.read_text(encoding="utf-8"))}
        self.assertEqual(set(saved), {self.first.id, self.second.id, third.id})
        for member, edges in ((self.first, (1400, 2500)), (self.second, (15400, 16300)), (third, (25400, 26300))):
            row = saved[member.id]
            self.assertEqual(row["rule"], dialogue.FUSION_RULE)
            self.assertEqual((row["speech_start"], row["speech_end"]), edges)
            self.assertEqual(row["flags"], records[member.id]["flags"])

    def test_legacy_rule_stays_usable_without_cached_emissions(self):
        row = self.rows()[0]
        for rule in (1, str(dialogue.FUSION_RULE), float(dialogue.FUSION_RULE), True, None):
            with self.subTest(rule=rule):
                records = records_from_json([dict(row, rule=rule)])
                if type(rule) is int:
                    self.assertEqual(records[row["mid"]]["rule"], 1)
                else:
                    self.assertNotIn("rule", records[row["mid"]])
                self.wave.set_dialogue_records(records)
                self.assertEqual(self.wave.suggested_times(), (1135, 2760))
                self.assertFalse(self.wave.dialogue_dirty)

    def test_aligner_requires_both_models_and_rms_and_accepts_legacy_cache_without_activity(self):
        save_records(*self.cache_args(), records_from_json(self.rows()))
        self.assertFalse((self.path / "kalign").exists())
        self.assertIsNone(load_aligner(*self.cache_args()))
        directory = self.write_cached_emissions()
        self.assertIsNone(load_aligner(None, 2, self.path))
        self.assertIsNone(load_aligner(self.path / "missing.mkv", 2, self.path))
        aligner = load_aligner(*self.cache_args())
        self.assertIsNotNone(aligner)
        self.assertIsNone(aligner.activity)
        cache.write_array(directory / "activity.npy", np.array([np.nan], dtype=np.float32))
        self.assertIsNone(load_aligner(*self.cache_args()))
        (directory / "activity.npy").unlink()
        (directory / "rms.npy").unlink()
        self.assertIsNone(load_aligner(*self.cache_args()))
        cache.write_array(directory / "rms.npy", np.zeros(800, np.float32))
        (directory / "kana.npy").unlink()
        self.assertIsNone(load_aligner(*self.cache_args()))

    def test_failed_dialogue_cache_save_shows_status_and_allows_close(self):
        self.finish()
        self.wave.dialogue_dirty = True
        with patch("subkit_app.dialogue_alignment.save_records", side_effect=OSError("cache write failed")):
            self.assertTrue(self.window.close_session())
        self.assertIsNone(self.window.session)
        self.assertFalse(self.wave.dialogue_dirty)
        self.assertIn("保存台词对齐缓存失败", self.window.statusBar().currentMessage())

    def install_fake_aligner(self, rows=None):
        def align(lines):
            line, = lines
            return [dialogue.DialogueEdge(line.mid, line.start + 180,
                                          max(line.end - 180, line.start + 360), .9)]
        aligner = Mock(spec=dialogue.DialogueAligner)
        aligner.align.side_effect = align
        self.wave.set_dialogue_records(records_from_json(self.rows()) if rows is None else rows, aligner)
        return aligner

    def assert_realigned(self, group, *, text_edited=True):
        for member in self.doc.members_of(group, lane="original"):
            row = self.wave.dialogue_records[member.id]
            self.assertEqual(row["signature"], signature(self.doc, member))
            self.assertEqual(row["rule"], dialogue.FUSION_RULE)
            self.assertEqual("realigned" in row["flags"], text_edited)
        hints = self.wave._compute_group_hints(group)
        self.assertEqual(hints["source"], "aligned")
        self.assertIsNotNone(hints["suggested"])

    def test_reading_edit_and_hide_range_realign_once_each_without_worker(self):
        member = self.add_line("私かな", "g3", 6500, 8200, reading="わたしかな")
        rows = records_from_json(self.rows())
        rows[member.id] = dict(mid=member.id, signature=signature(self.doc, member),
                               speech_start=6700, speech_end=8000, conf=.9, flags=[], rule=dialogue.FUSION_RULE)
        aligner = self.install_fake_aligner(rows)
        self.session.editor.set_reading("a_" + member.id, "わたくしかな")
        group = self.doc.group(member.group)
        self.assert_realigned(group)
        aligner.align.assert_called_once()
        self.assertEqual(aligner.align.call_args.args[0][0].kana, "わたくしかな")
        self.assertIsNotNone(self.session.editor.hide_range(member.id, 2, 3))
        self.assert_realigned(group)
        self.assertEqual(aligner.align.call_count, 2)
        self.assertIsNone(self.window._dialign_context)

    def test_split_and_moved_words_realign_both_lines_without_worker(self):
        aligner = self.install_fake_aligner()
        new_gid = self.session.editor.split("g1", jp_at=1)
        self.assertIsNotNone(new_gid)
        self.assert_realigned(self.doc.group("g1"))
        self.assert_realigned(self.doc.group(new_gid))
        self.assertEqual(aligner.align.call_count, 2)
        self.session.editor.replace_text(self.second.id, "かにい")
        self.assert_realigned(self.doc.group("g2"))
        self.assertTrue(self.session.editor.move_phrase("g2", "original", "head_to_prev", at=1))
        self.assert_realigned(self.doc.group(new_gid))
        self.assert_realigned(self.doc.group("g2"))
        self.assertEqual(aligner.align.call_count, 5)
        self.assertIsNone(self.window._dialign_context)

    def test_apply_realigns_outside_waveform_and_uses_project_snap_option(self):
        from subkit_app.views.dialign_apply import DialogueAlignApplyDialog

        aligner = self.install_fake_aligner()
        self.second.start, self.second.end = 15000, 17000
        self.second.runs[0].text = "かい"
        self.wave.keyframes = np.array([2900])
        seen = []
        def reject(dialog):
            seen.append([(r.gid, r.suggested) for r in dialog.rows])
            return dialog.DialogCode.Rejected
        with patch.object(DialogueAlignApplyDialog, "exec", reject):
            self.window._apply_dialogue_episode()
            self.window.wave_panel.dialogue_snap_action.trigger()
            self.window._apply_dialogue_episode()
        self.assertEqual(seen, [
            [("g1", (1135, 2760)), ("g2", (15015, 16980))],
            [("g1", (1135, 2900)), ("g2", (15015, 16980))],
        ])
        self.assertTrue(self.wave.dialogue_dirty)
        aligner.align.assert_called_once()

    def test_fixed_values_and_stored_habit_are_project_specific(self):
        self.project.data["settings"] = {"hint_padding": {"mode": "fixed", "fixed": [100, -100]},
                                         "dialogue_align": {"habit": [200, 300]}}
        self.window.wave_panel.set_hint_context(self.project)
        dialog = self.finish()
        self.assertEqual(self.wave.suggested_times(), (1200, 2500))
        self.assertIn("手动设定", dialog.offset.text())
        panel = self.window.wave_panel
        panel.padding_mode.setCurrentIndex(panel.padding_mode.findData("manual"))
        panel.sync_hint_padding()
        self.assertEqual(self.wave.suggested_times(), (1100, 2900))
        self.assertIn("按我的对齐习惯", panel.legend.text())

    def test_manual_edge_rules_minimum_and_chained_end_exclusion(self):
        for i in range(2, 22):
            self.add_line("かな", f"g{i+1}", 6000 + i*3000, 7000 + i*3000)
        rows = []
        for group in self.doc.groups:
            m = self.doc.members[group.members[0]]
            m.extra["time_src"] = {"start": "manual", "end": "manual"}
            rows.append(dict(mid=m.id, signature=dialogue.spoken_kana(self.doc, m)[1],
                             speech_start=m.start + 120, speech_end=m.end - 180, conf=.9, flags=[]))
        self.wave.set_dialogue_records(records_from_json(rows))
        panel = self.window.wave_panel
        panel.recalibrate_dialogue_padding()
        self.assertEqual(panel._dialogue_habit[:3], (120, 180, "habit"))
        self.assertEqual(self.project.data["settings"]["dialogue_align"]["habit"], [120, 180])
        self.first.extra["time_src"]["start"] = "adopted"
        self.second.start = self.first.end + 40
        edges, manual = habit_samples(self.doc, self.wave.dialogue_records)
        learned = dialogue.learn_habit(edges, manual)
        self.assertEqual(learned[3:], (21, 21))
        self.assertEqual(manual[0]["time_src"]["start"], "other")

    def test_session_close_and_replacement_ignore_late_results(self):
        runner = self.start()
        before, rows = self.snapshot(), self.rows()
        session = self.window.session
        self.window.session = object()
        runner.finished.emit(rows)
        self.window.session = session
        self.assertEqual(before, self.snapshot())
        runner = self.start()
        self.window.close_session()
        runner.cancel.assert_called_once()
        runner.finished.emit(rows)
        self.assertFalse(self.wave.dialogue_records)

    def test_malformed_records_abstain(self):
        row = self.rows()[0]
        for replacement in ({"speech_start": "1300"}, {"speech_end": 1200}, {"flags": "bad"}, {"signature": None}):
            self.assertEqual(records_from_json([dict(row, **replacement)]), {})

    def test_signature_mismatch_uses_existing_energy_result(self):
        from tests.test_waveform_hints import speech_pcm
        self.first.end = 4300
        self.second.start, self.second.end = 6000, 7000
        panel = self.window.wave_panel
        panel.padding_mode.setCurrentIndex(panel.padding_mode.findData("autotime"))
        panel.sync_hint_padding()
        self.wave._loaded(speech_pcm())
        energy = self.wave.suggested_times()
        self.assertIsNotNone(energy)
        self.finish()
        self.assertNotEqual(self.wave.suggested_times(), energy)
        self.first.runs[0].text = "かぬ"
        self.assertEqual(self.wave.suggested_times(), energy)

    def test_pool_other_episode_caches_without_id_collision(self):
        from subkit.model.serialize import save_document
        for i in range(10):
            self.add_line("かな", f"g{i+3}", 6000 + i*3000, 7000 + i*3000)
        records = []
        for group in self.doc.groups:
            m = self.doc.members[group.members[0]]
            m.extra["time_src"] = {"start": "manual", "end": "manual"}
            records.append(dict(mid=m.id, signature=dialogue.spoken_kana(self.doc, m)[1],
                                speech_start=m.start+100, speech_end=m.end-200, conf=.9, flags=[]))
        self.wave.set_dialogue_records(records_from_json(records))
        other = copy.deepcopy(self.doc)
        other.episode = "other"
        folder = self.path / "other"
        folder.mkdir()
        save_document(other, folder / "document.json")
        video = self.path / "other.mkv"
        video.write_bytes(b"other video identity")
        (folder / "episode.json").write_text(json.dumps({"media": {"video": {"path": str(video)}, "audio_track": 2}}), encoding="utf-8")
        directory = self.path / "kalign" / cache.cache_key(video, ffmpeg_audio_index(2), None)
        directory.mkdir(parents=True)
        other_records = [dict(row, speech_start=row["speech_start"]+100, speech_end=row["speech_end"]-100) for row in records]
        (directory / "dialogue.json").write_text(json.dumps(other_records), encoding="utf-8")
        self.project.root = self.path
        self.project.data["episodes"] = [{"id": "other", "path": "other"}]
        panel = self.window.wave_panel
        # Older caches without vocal activity do not contribute other-episode samples.
        for name in ("rms.npy", "mms.json", "mms.npy", "kana.json", "kana.npy"):
            (directory / name).touch()
        panel.recalibrate_dialogue_padding()
        self.assertEqual(panel._dialogue_habit, (165, 160, "default", 12, 12))
        (directory / "activity.npy").touch()
        panel.recalibrate_dialogue_padding()
        self.assertEqual(panel._dialogue_habit, (150, 250, "habit", 24, 24))

    def test_runner_device_protocol_and_windowless_arguments(self):
        from subkit.kalign.request import build_dialogue_request
        from subkit_app.kalign_runner import KalignRunner
        request, _ = build_dialogue_request(self.doc, video=self.episode.video, audio_track=2, cache_dir=self.path)
        runner = KalignRunner(self.window)
        self.addCleanup(runner.deleteLater)
        self.addCleanup(runner._release)
        values = []
        runner.progress.connect(values.append)
        with patch("subkit_app.kalign_runner.QProcess") as process_class:
            process_class.return_value.setCreateProcessArgumentsModifier = None
            runner.start(request)
            process = runner.process
            program, arguments = process.start.call_args.args
            self.assertTrue(program.endswith("pythonw.exe"))
            self.assertIn("-c", arguments)
            self.assertIn("torch.cuda.is_available()", arguments[arguments.index("-c")+1])
            process.readAllStandardOutput.return_value = b'{"dialogue_device":"cpu"}\n{"stage":"align","done":1,"total":2}\n'
            runner._read()
            self.assertEqual(values, [{"stage": "extract", "device": "cpu"}, {"stage": "align", "done": 1, "total": 2}])
            runner._release()

    def apply_dialog(self):
        from subkit_app.views.dialign_apply import DialogueAlignApplyDialog
        self.finish()
        dialog = DialogueAlignApplyDialog(self.doc, self.wave.dialogue_records,
                                          self.wave.keyframes, self.wave.dialogue_padding, self.window)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def test_episode_proposals_once_current_neighbours_active_padding_keyframes(self):
        from subkit_app.views.dialign_apply import DialogueAlignApplyDialog, suggest_times
        self.first.end = 4300
        self.project.data["settings"] = {"hint_padding": {"mode": "fixed", "fixed": [100, 200]}}
        self.window.wave_panel.set_hint_context(self.project)
        self.finish()
        self.wave._keyframes_loaded(np.array([2900]))
        with patch("subkit_app.views.dialign_apply.suggest_times", wraps=suggest_times) as suggest:
            dialog = DialogueAlignApplyDialog(self.doc, self.wave.dialogue_records,
                self.wave.keyframes, self.wave.dialogue_padding, self.window)
            self.addCleanup(dialog.deleteLater)
            self.assertEqual([r.suggested for r in dialog.rows], [(1200, 2900), (4340, 5000)])
            self.assertEqual(suggest.call_count, 1)
            self.assertEqual(suggest.call_args.kwargs["previous"], "current")
            self.assertEqual(suggest.call_args.args[1], [(1000, 4300), (4000, 5000)])
            for col in (2, 4):
                dialog.table.item(1, col).setCheckState(Qt.CheckState.Checked)
            changes = dialog.checked_changes()
            self.session.editor.set_group_times(changes, label="精确对话轴（整集）")
            self.assertEqual(self.doc.group_time(self.doc.group("g2")), (4340, 5000))
            self.assertEqual(suggest.call_count, 1)

    def test_episode_proposals_close_short_gaps_to_reference_edges(self):
        from subkit_app.views.dialign_apply import episode_suggestions

        self.first.end, self.second.end = 3950, 4900
        third = self.add_line("かぬ", "g3", 5100, 6000)
        rows = self.rows()
        rows[0]["speech_end"] = 3835
        rows.append(dict(mid=third.id, signature=signature(self.doc, third), speech_start=5205,
                         speech_end=5700, conf=.9, flags=[], rule=dialogue.FUSION_RULE))
        records = records_from_json(rows)

        for fps, expected_gaps in ((None, [40, 80]), (24000 / 1001, [0, 0]), (25.0, [0, 80])):
            with self.subTest(fps=fps):
                limit = flicker_limit_ms(fps) if fps is not None else None
                proposals, stale = episode_suggestions(self.doc, records, [], dialogue.DEFAULT_PADDING,
                                                       flicker_limit_ms=limit)
                self.assertEqual(stale, 0)
                self.assertEqual([row.gid for row in proposals], ["g1", "g2", "g3"])
                self.assertTrue(all(row.suggested is not None for row in proposals))
                gaps = [shown_gap_ms(first.suggested[1], second.suggested[0])
                        for first, second in zip(proposals, proposals[1:])]
                self.assertEqual(gaps, expected_gaps)

    def test_video_fps_reads_container_property_and_rejects_invalid_values(self):
        self.assertIsNone(self.window._video_fps())
        with patch.object(self.window.player, "mpv") as mpv:
            mpv.get.return_value = "25.000"
            self.assertEqual(self.window._video_fps(), 25.0)
            mpv.get.assert_called_once_with("container-fps")
            for value in (None, "", "not a rate", "0", "-25", "nan", "inf"):
                with self.subTest(value=value):
                    mpv.get.return_value = value
                    self.assertIsNone(self.window._video_fps())
            mpv.get.side_effect = RuntimeError("property unavailable")
            self.assertIsNone(self.window._video_fps())

    def test_apply_omits_stray_edge_and_keeps_neighbour_suggestion(self):
        from subkit_app.views.dialign_apply import DialogueAlignApplyDialog

        rows = self.rows()
        rows[0].update(speech_start=4400, speech_end=4600)
        records = {row["mid"]: row for row in rows}
        dialog = DialogueAlignApplyDialog(self.doc, records, [], dialogue.DEFAULT_PADDING, self.window)
        self.addCleanup(dialog.deleteLater)

        self.assertEqual(dialog.table.rowCount(), 1)
        for col in (2, 4):
            dialog.table.item(0, col).setCheckState(Qt.CheckState.Checked)
        self.assertEqual(dialog.checked_changes(), [("g2", 4035, 4960)])

    def test_apply_manual_edge_grey_selectable_disagreement_and_filter_state(self):
        self.first.extra["time_src"] = {"start": "manual", "end": "autotime"}
        dialog = self.apply_dialog()
        self.assertEqual(dialog.table.item(0, 2).checkState(), Qt.CheckState.Unchecked)
        self.assertEqual(dialog.table.item(0, 4).checkState(), Qt.CheckState.Checked)
        self.assertTrue(dialog.table.item(0, 2).flags() & Qt.ItemFlag.ItemIsEnabled)
        self.assertEqual(dialog.table.item(0, 3).foreground().color().name(), "#808080")
        self.assertIn("手调过", dialog.table.item(0, 7).text())
        self.assertIn("两种识别不一致", dialog.table.item(1, 6).text())
        dialog.table.item(0, 2).setCheckState(Qt.CheckState.Checked)
        for col in (2, 4):
            dialog.table.item(1, col).setCheckState(Qt.CheckState.Checked)
        selected = dialog.checked_changes()
        self.assertEqual(selected, [("g1", 1135, 2760), ("g2", 4035, 4960)])
        self.assertEqual(dialog.threshold.value(), 100)
        dialog.filter.setChecked(True)
        self.assertFalse(dialog.table.isRowHidden(0))
        self.assertTrue(dialog.table.isRowHidden(1))
        dialog.threshold.setValue(240)  # 3000 - (2600 + 160)
        self.assertTrue(dialog.table.isRowHidden(0))  # Strictly greater, not >=.
        self.assertEqual(dialog.checked_changes(), selected)
        dialog.filter.setChecked(False)
        self.assertFalse(dialog.table.isRowHidden(1))

    def test_apply_manual_legacy_confirmed_and_explicit_adopted_rules(self):
        self.first.extra["time_manual"] = True
        self.doc.group("g2").state = "confirmed"
        self.second.extra["time_src"] = {"start": "adopted"}
        rows = self.rows()
        rows[1]["flags"] = []  # High confidence isolates the effect of the edge sources.
        with patch.object(self, "rows", return_value=rows):
            dialog = self.apply_dialog()
        self.assertEqual(dialog.rows[0].sources, ("manual", "manual"))
        self.assertEqual(dialog.rows[1].sources, ("adopted", "manual"))
        self.assertEqual(dialog.table.item(0, 2).checkState(), Qt.CheckState.Unchecked)
        self.assertEqual(dialog.table.item(0, 4).checkState(), Qt.CheckState.Unchecked)
        self.assertEqual(dialog.table.item(1, 2).checkState(), Qt.CheckState.Checked)
        self.assertEqual(dialog.table.item(1, 4).checkState(), Qt.CheckState.Unchecked)

    def test_apply_stale_hidden_song_missing_and_collapsed_rows_not_applicable(self):
        from subkit_app.views.dialign_apply import episode_suggestions
        self.finish()
        self.first.runs[0].text = "かぬ"
        rows, stale = episode_suggestions(self.doc, self.wave.dialogue_records, [], (165, 250))
        self.assertEqual([r.gid for r in rows if r.suggested is not None], ["g2"])
        self.assertEqual(stale, 1)
        self.assertEqual(rows[0].suggested, None)
        self.assertIn("文字改过", rows[0].flags)
        from subkit_app.views.dialign_apply import DialogueAlignApplyDialog
        dialog = DialogueAlignApplyDialog(self.doc, self.wave.dialogue_records, [], (165, 250), self.window)
        self.addCleanup(dialog.deleteLater)
        self.assertIn("文字改过", dialog.table.item(0, 7).text())
        self.assertFalse(dialog.table.item(0, 2).flags() & Qt.ItemFlag.ItemIsUserCheckable)
        for col in (2, 4):
            dialog.table.item(1, col).setCheckState(Qt.CheckState.Checked)
        self.assertEqual([gid for gid, _, _ in dialog.checked_changes()], ["g2"])
        self.doc.group("g2").flags.append("hidden")
        rows, _ = episode_suggestions(self.doc, self.wave.dialogue_records, [], (165, 250))
        self.assertFalse([r for r in rows if r.suggested is not None])
        self.doc.group("g2").flags.clear()
        self.doc.group("g2").kind = "song"
        rows, _ = episode_suggestions(self.doc, self.wave.dialogue_records, [], (165, 250))
        self.assertFalse([r for r in rows if r.suggested is not None])
        self.doc.group("g2").kind = "dialogue"
        self.first.end = 7000
        rows, _ = episode_suggestions(self.doc, self.wave.dialogue_records, [], (165, 250))
        self.assertFalse([r for r in rows if r.suggested is not None])  # Previous current end makes the second span invalid.
        rows, _ = episode_suggestions(self.doc, {}, [], (165, 250))
        self.assertFalse([r for r in rows if r.suggested is not None])

    def test_apply_wiring_checked_edges_one_undo_redo_and_time_sources(self):
        from PySide6.QtWidgets import QDialog
        from subkit_app.views.dialign_apply import DialogueAlignApplyDialog
        self.first.extra["time_src"] = {"start": "manual", "end": "autotime"}
        result = self.finish()
        before, undo = self.snapshot(), len(self.session.editor.history.done)
        def accept(dialog):
            self.assertEqual(dialog.help_anchor, "dialogue-align")
            self.assertEqual(dialog.flicker_limit_ms, 80.0)
            self.window.player.mpv.get.return_value = "50"  # Keep the limit frozen with the proposals.
            dialog.table.item(1, 2).setCheckState(Qt.CheckState.Checked)
            dialog.table.item(1, 4).setCheckState(Qt.CheckState.Unchecked)
            return QDialog.DialogCode.Accepted
        with patch.object(self.window.player, "mpv") as mpv, \
                patch.object(DialogueAlignApplyDialog, "exec", accept), \
                patch.object(self.session.editor, "set_group_times", wraps=self.session.editor.set_group_times) as apply:
            mpv.get.return_value = "25"
            result.apply_button.click()
        apply.assert_called_once()
        self.assertEqual(apply.call_args.kwargs["flicker_limit_ms"], 80.0)
        self.assertTrue(apply.call_args.kwargs["avoid_new_overlap"])
        self.assertEqual(apply.call_args.kwargs["source"], "adopted")
        self.assertEqual(self.doc.group_time(self.doc.group("g1")), (1000, 2760))
        self.assertEqual(self.doc.group_time(self.doc.group("g2")), (4035, 5000))
        self.assertEqual(self.first.extra["time_src"], {"start": "manual", "end": "adopted"})
        self.assertEqual(self.second.extra["time_src"], {"start": "adopted"})
        self.assertEqual(len(self.session.editor.history.done), undo + 1)
        self.assertEqual(self.session.editor.history.done[-1].label, "精确对话轴（整集）")
        after = self.snapshot()
        self.window.undo()
        self.assertEqual(self.snapshot(), before)
        self.window.redo()
        self.assertEqual(self.snapshot(), after)

    def confidence_dialog(self):
        from subkit_app.views.dialign_apply import DialogueAlignApplyDialog

        self.first.extra["time_src"] = {"start": "manual"}
        self.second.extra["time_src"] = {"end": "tool"}
        rows = self.rows()
        sibling = copy.deepcopy(self.second)
        sibling.id = "second_in_g2"
        self.doc.members[sibling.id] = sibling
        self.doc.group("g2").members.append(sibling.id)
        rows.append(dict(rows[1], mid=sibling.id, flags=["one_model", "widened"]))
        for gid, start, end, speech_start, speech_end in (
                ("g3", 6000, 7500, 6200, 7600), ("g4", 9000, 10200, 9175, 10050),
                ("g5", 12000, 13000, 12200, 12700)):
            member = self.add_line("かな", gid, start, end)
            rows.append(dict(mid=member.id, signature=signature(self.doc, member),
                             speech_start=speech_start, speech_end=speech_end, conf=.9, flags=[],
                             rule=dialogue.FUSION_RULE))
        member.runs[0].text = "かぬ"
        dialog = DialogueAlignApplyDialog(self.doc, records_from_json(rows), [],
                                          dialogue.DEFAULT_PADDING, self.window)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def test_apply_confidence_column_summary_and_default_checks(self):
        dialog = self.confidence_dialog()
        table = dialog.table
        self.assertEqual([table.horizontalHeaderItem(i).text() for i in range(table.columnCount())],
                         ["时间", "日文开头", "开始", "当前开始→建议开始（差值）",
                          "结束", "当前结束→建议结束（差值）", "置信", "标记"])
        self.assertEqual(dialog.summary.text(),
                         "4 句有建议：高 2，中 1，低 1，默认只勾「高」；1 句文字改过，需要重新分析")
        high_reason = "两种识别一致，建议没有往外扩超过 200 毫秒"
        low_reason = "两种识别不一致、只有一种识别找到这句、对齐时加宽了搜索范围"
        medium_reason = "结束往后扩了 260 毫秒"
        self.assertEqual([(table.item(i, 6).text(), table.item(i, 6).toolTip()) for i in range(5)],
                         [("高", high_reason), (f"低：{low_reason}", low_reason),
                          (f"中：{medium_reason}", medium_reason), ("高", high_reason), ("", "")])
        self.assertEqual([table.item(i, 7).text() for i in range(5)],
                         ["手调过", "工具调整过", "", "", "文字改过"])
        self.assertIsNone(dialog.rows[4].confidence)
        checked, unchecked = Qt.CheckState.Checked, Qt.CheckState.Unchecked
        self.assertEqual([(table.item(i, 2).checkState(), table.item(i, 4).checkState()) for i in range(4)],
                         [(unchecked, checked), (unchecked, unchecked),
                          (unchecked, unchecked), (checked, checked)])
        self.assertEqual(dialog.checked_changes(), [("g1", None, 2760), ("g4", 9010, 10210)])

    def test_apply_tier_filter_combines_with_difference_filter_and_keeps_stale(self):
        dialog = self.confidence_dialog()

        def visible():
            return [row.gid for i, row in enumerate(dialog.rows) if not dialog.table.isRowHidden(i)]

        self.assertEqual({tier: (box.text(), box.isChecked()) for tier, box in dialog.tier_filters.items()},
                         {"high": ("高", True), "medium": ("中", True), "low": ("低", True)})
        self.assertEqual(visible(), ["g1", "g2", "g3", "g4", "g5"])
        dialog.tier_filters["low"].click()
        self.assertEqual(visible(), ["g1", "g3", "g4", "g5"])
        dialog.filter.click()
        self.assertEqual(visible(), ["g1", "g3", "g5"])
        dialog.tier_filters["medium"].click()
        self.assertEqual(visible(), ["g1", "g5"])
        dialog.tier_filters["low"].click()
        self.assertEqual(visible(), ["g1", "g5"])
        dialog.filter.click()
        self.assertEqual(visible(), ["g1", "g2", "g4", "g5"])
        dialog.tier_filters["high"].click()
        dialog.tier_filters["low"].click()
        self.assertEqual(visible(), ["g5"])
        self.assertEqual(dialog.checked_changes(), [("g1", None, 2760), ("g4", 9010, 10210)])

    def test_apply_bulk_checks_respect_visibility_and_protected_edges(self):
        dialog = self.confidence_dialog()
        table = dialog.table
        dialog.threshold.setValue(20)
        dialog.filter.click()
        self.assertTrue(table.isRowHidden(3))
        dialog.check_visible_button.click()
        self.assertEqual(dialog.checked_changes(),
                         [("g1", None, 2760), ("g2", 4035, None), ("g3", 6035, 7760), ("g4", 9010, 10210)])
        for col in (2, 4):
            self.assertIsNone(table.item(4, col).data(Qt.ItemDataRole.CheckStateRole))
        table.item(0, 2).setCheckState(Qt.CheckState.Checked)
        table.item(1, 4).setCheckState(Qt.CheckState.Checked)
        table.item(3, 2).setCheckState(Qt.CheckState.Unchecked)
        dialog.check_visible_button.click()
        self.assertEqual(dialog.checked_changes(),
                         [("g1", 1135, 2760), ("g2", 4035, 4960), ("g3", 6035, 7760), ("g4", None, 10210)])
        dialog.uncheck_visible_button.click()
        self.assertEqual(dialog.checked_changes(), [("g4", None, 10210)])

    def test_apply_bulk_buttons_keep_dialog_default_on_enter(self):
        from PySide6.QtTest import QTest

        dialog = self.confidence_dialog()
        for button, label in ((dialog.check_visible_button, "勾选显示的"),
                              (dialog.uncheck_visible_button, "取消显示的")):
            with self.subTest(label=label):
                dialog.show()
                QCoreApplication.processEvents()
                button.setFocus()
                self.assertEqual(button.text(), label)
                self.assertFalse(button.autoDefault())
                self.assertFalse(button.isDefault())
                self.assertTrue(dialog.apply_button.isDefault())
                before = dialog.checked_changes()
                QTest.keyClick(button, Qt.Key.Key_Return)
                self.assertEqual(dialog.result(), dialog.DialogCode.Accepted)
                self.assertFalse(dialog.isVisible())
                self.assertEqual(dialog.checked_changes(), before)

    def test_apply_cancel_empty_selection_and_f1_do_not_edit(self):
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QPushButton
        from subkit_app.views.dialign_apply import DialogueAlignApplyDialog
        dialog = self.apply_dialog()
        before, undo = self.snapshot(), len(self.session.editor.history.done)
        with patch("subkit_app.help.open_manual") as opener:
            next(b for b in dialog.findChildren(QPushButton) if b.text() == "帮助").click()
            opener.assert_called_once_with("dialogue-align")
            opener.reset_mock()
            def cancel():
                QTest.keyClick(dialog, Qt.Key.Key_F1)
                QTest.keyClick(dialog, Qt.Key.Key_Escape)
            QTimer.singleShot(0, cancel)
            dialog.exec()
            opener.assert_called_once_with("dialogue-align")
        self.assertEqual(self.snapshot(), before)
        with patch.object(DialogueAlignApplyDialog, "exec", return_value=DialogueAlignApplyDialog.DialogCode.Rejected):
            self.window._apply_dialogue_episode()
        def accept_empty(dialog):
            for i in range(len(dialog.rows)):
                for col in (2, 4):
                    dialog.table.item(i, col).setCheckState(Qt.CheckState.Unchecked)
            return dialog.DialogCode.Accepted
        with patch.object(DialogueAlignApplyDialog, "exec", accept_empty):
            self.window._apply_dialogue_episode()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(self.session.editor.history.done), undo)


if __name__ == "__main__":
    unittest.main()
