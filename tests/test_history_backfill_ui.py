"""Offscreen backfill dialog and menu tests with an actual two-episode backup chain."""

from hashlib import sha1
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from tests import test_help as ui

from PySide6.QtCore import QSettings, QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog, QLabel, QMessageBox

from subkit.core.changeset import apply_changes, changeset_backup_label, load_changeset
from subkit.core.history_backfill import plan_backfill, write_backfill
from subkit.core.ops import Editor
from subkit.core.text_origin import current_text
from subkit.core.workspace import DOCUMENT_FILE, Project
from subkit.model.document import Document, Group, Member, Run
from subkit_app.session import EpisodeSession
from subkit_app.views import history_backfill as view
from subkit_app.views.group_editor import _OriginLine
from subkit_app.views.group_table import C_CN, ORIGIN_ROLE


EPISODE = (
    "S01E01\n"
    "  「变更单前-初校」之后：对上 1，对不上 0\n"
    "  「复核前」之后：对上 0，对不上 1\n"
    "  最早的备份之前：来源不详 1\n"
)
SECOND = (
    "S01E02\n"
    "  「变更单前-初校」之后：对上 0，对不上 1\n"
    "  「复核前」之后：对上 0，对不上 1\n"
    "  最早的备份之前：来源不详 1\n"
)
TOTAL = "合计：对上 1，对不上 1，来源不详（最早的备份之前） 1"
SEASON_TOTAL = "合计：对上 1，对不上 3，来源不详（最早的备份之前） 2"
EMPTY_EPISODES = "".join(
    f"{eid}\n"
    "  「变更单前-初校」之后：对上 0，对不上 0\n"
    "  「复核前」之后：对上 0，对不上 0\n"
    "  最早的备份之前：来源不详 0\n"
    for eid in ("S01E01", "S01E02")
)
EMPTY_TOTAL = "合计：对上 0，对不上 0，来源不详（最早的备份之前） 0"


class HistoryBackfillUI(unittest.TestCase):
    setUpClass = ui.HelpTests.__dict__["setUpClass"]

    def setUp(self):
        ui.HelpTests.setUp(self)
        self.enterContext(patch.object(EpisodeSession, "request_preview"))
        path = Path(self.tmp.name)
        self.project = Project.create(path / "回填.DuoSub", "回填", translation="zh-Hans")
        self.folder = path / "变更单"
        self.folder.mkdir()
        source_path = path / "初稿.srt"
        source_path.write_text("1\n00:00:01,000 --> 00:00:03,000\n初稿\n\n"
                               "2\n00:00:04,000 --> 00:00:06,000\n别句\n", encoding="utf-8")
        changeset_path = self.folder / "初校.json"
        changeset_path.write_text(json.dumps({
            "format": "duosub-changeset", "format_version": 1, "label": "初校",
            "changes": [{"id": "初校-1", "episode": "S01E01", "group": "first", "member": "matched",
                         "expect": {"text": "初稿"}, "set": {"text": "校订稿"}}],
        }, ensure_ascii=False), encoding="utf-8")
        self.changeset = load_changeset(changeset_path)
        self.episodes = [self.make_episode(source_path, n) for n in (1, 2)]
        self.document_paths = [ep.dir / DOCUMENT_FILE for ep in self.episodes]
        self.documents = [path.read_bytes() for path in self.document_paths]
        self.history_paths = [ep.dir / "history.jsonl" for ep in self.episodes]

    def dispose(self):
        with patch.object(self.window, "_ask_save", return_value=QMessageBox.StandardButton.Discard):
            self.window.close_project()
        ui.HelpTests.dispose(self)

    def make_episode(self, source_path, number):
        episode = self.project.add_episode(f"S01E0{number}", number=number)
        source = episode.add_source(source_path, lang="zh-Hans", lane="translation")
        members = {mid: Member(mid, gid, "zh-Hans", "translation", "dialogue", start, start + 2000, style="CN",
                               runs=[Run(text, src=source.id, e=index, b=len(text))])
                   for index, (mid, gid, start, text) in enumerate(
                       (("matched", "first", 1000, "初稿"), ("other", "last", 4000, "别句")))}
        episode.document = Document(episode.id, groups=[Group(m.group, members=[m.id]) for m in members.values()],
                                    members=members)
        editor = Editor(episode.document, episode.sources)
        editor.replace_text("other", "早稿")
        episode.save()
        with patch("subkit.core.workspace.time.strftime", return_value="20240101-120000"):
            episode.backup(changeset_backup_label(self.changeset.label))
        apply_changes(editor, self.changeset.changes, label=self.changeset.label, changeset=self.changeset)
        episode.save()
        with patch("subkit.core.workspace.time.strftime", return_value="20240102-120000"):
            episode.backup("复核前")
        editor.replace_text("other", "另改稿")
        episode.save()
        return episode

    def dialog(self, *, add_folder=True, settings=None):
        if self.window.session is None:
            self.window.open_project(self.project.root)
        dialog = view.HistoryBackfillDialog(self.window.session, settings or self.settings, self.window)
        dialog.written.connect(self.window._on_history_backfill_written)
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.close)
        if add_folder:
            self.choose_folder(dialog, self.folder)
        return dialog

    def choose_folder(self, dialog, path):
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(path)):
            dialog.add_folder.click()

    def manifest(self, *intervals):
        path = self.project.root / "归属清单.json"
        path.write_text(json.dumps({
            "format": "duosub-attribution", "version": 1, "tool": "校对脚本", "intervals": intervals,
        }, ensure_ascii=False), encoding="utf-8")
        return path.resolve()

    def choose_manifest(self, dialog, path):
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(path), "")):
            dialog.choose_manifest.click()

    def assert_unchanged_documents(self):
        self.assertEqual([path.read_bytes() for path in self.document_paths], self.documents)

    def assert_idle(self, dialog):
        self.assertIsNone(self.app.overrideCursor())
        self.assertEqual(dialog.progress.text(), "")
        self.assertEqual(dialog.close_button.text(), "关闭")
        for control in (dialog.dry_run, dialog.current, dialog.season, dialog.folders,
                        dialog.add_folder, dialog.choose_manifest):
            self.assertTrue(control.isEnabled())
        self.assertFalse(dialog.write.isEnabled())

    def test_menu_entry_help_and_disabled_during_episode_job(self):
        action = self.window.action_hub.action("tools.history_backfill")
        menus = self.window.tools_menu.actions()
        i = next(i for i, item in enumerate(menus) if item.text() == "原字幕修正")
        menu = menus[i + 1]
        self.assertEqual((menu.text(), menu.property("help_anchor")), ("修改历史", "text-history-backfill"))
        self.assertEqual(menu.menu().actions(), [action, self.window.action_hub.action("tools.record_rejected")])
        self.assertEqual(action.property("help_anchor"), "text-history-backfill")
        self.assertEqual(action.statusTip(), "按备份和变更单补出开始留痕之前的修改历史，只加记录，不改字幕。")
        self.assertFalse(action.isEnabled())
        self.window.open_project(self.project.root)
        self.assertTrue(action.isEnabled())
        seen = []

        def check_dialog():
            dialog = self.app.activeModalWidget()
            if isinstance(dialog, view.HistoryBackfillDialog):
                try:
                    seen.append((dialog.windowTitle(), dialog.current.text(), dialog.current.isChecked(),
                                 dialog.dry_run.isDefault(), dialog.report.isReadOnly(),
                                 "归属清单：" in [label.text() for label in dialog.findChildren(QLabel)]))
                    dialog.choose_manifest.setFocus()
                    QTest.keyClick(dialog.choose_manifest, Qt.Key.Key_F1)
                finally:
                    dialog.close_button.click()
            else:
                self.app.exit(1)

        with patch.object(ui.help_ui, "open_manual") as opened:
            QTimer.singleShot(0, check_dialog)
            action.trigger()
            opened.assert_called_once_with("text-history-backfill")
        self.assertEqual(seen, [("从备份和变更单回填", "当前集（S01E01）", True, True, True, True)])
        job = Mock()
        with patch.object(ui.mw.job_pool, "start") as start:
            self.window._start_episode_job(job)
            start.assert_called_once_with(job)
            try:
                self.assertFalse(action.isEnabled())
            finally:
                self.window._finish_episode_job()
        self.assertTrue(action.isEnabled())
        self.window.close_project()
        self.assertFalse(action.isEnabled())

    def test_dry_run_scope_and_folder_changes_gate_write(self):
        dialog = self.dialog(add_folder=False)
        self.assertEqual(dialog.empty_folders.text(), "不加文件夹时，所有改动都记作来源不详。")
        self.assertFalse(dialog.empty_folders.isHidden())
        self.assertFalse(dialog.write.isEnabled())
        dialog.dry_run.click()
        self.assertEqual(dialog.report.toPlainText(),
                         EPISODE.replace("对上 1，对不上 0", "对上 0，对不上 1")
                         + "合计：对上 0，对不上 2，来源不详（最早的备份之前） 1")
        self.assertTrue(dialog.write.isEnabled())
        self.choose_folder(dialog, self.folder)
        self.assertTrue(dialog.empty_folders.isHidden())
        self.assertFalse(dialog.write.isEnabled())
        dialog.dry_run.click()
        self.assertEqual(dialog.report.toPlainText(), EPISODE + TOTAL)
        self.assertTrue(dialog.write.isEnabled())
        dialog.season.click()
        self.assertFalse(dialog.write.isEnabled())
        dialog.dry_run.click()
        self.assertEqual(dialog.report.toPlainText(), EPISODE + SECOND + SEASON_TOTAL)
        dialog.folders.setCurrentRow(0)
        dialog.remove_folder.click()
        self.assertFalse(dialog.write.isEnabled())
        self.assertFalse(any(path.exists() for path in self.history_paths))
        self.assert_unchanged_documents()

    def test_write_refreshes_marks_panels_and_is_idempotent(self):
        first = self.episodes[0]
        first.text_history.note_remerge(first.document)
        first.text_history.flush()
        dialog = self.dialog()
        window = self.window
        session = window.session
        history = session.episode.text_history
        window.dock_source.show()
        window.select_group("first")
        signal_rows = []
        window.model.dataChanged.connect(lambda top, bottom: signal_rows.extend(range(top.row(), bottom.row() + 1)))
        self.assertEqual([history.mark_state(session.doc.members[m]) for m in ("matched", "other")],
                         ["before_history", "before_history"])
        self.assertIn("来源不详（开始留痕之前）", window.source.toPlainText())
        dialog.season.click()
        dialog.dry_run.click()
        signal_rows.clear()
        window.watch_mode = True
        try:
            with patch.object(window.watch, "redraw") as redraw, \
                    patch.object(session.marks, "invalidate", wraps=session.marks.invalidate) as invalidate, \
                    patch.object(view, "plan_backfill", wraps=plan_backfill) as plan:
                dialog.write.click()
            redraw.assert_called_once_with()
            invalidate.assert_called_once_with()
        finally:
            window.watch_mode = False
        self.assertEqual([call.args[0].id for call in plan.call_args_list], ["S01E01", "S01E02"])
        self.assertIs(plan.call_args_list[0].args[0], session.episode)
        self.assertEqual(dialog.report.toPlainText(), EPISODE + SECOND + SEASON_TOTAL + "\n已写入 6 条回填记录")
        self.assertEqual(window.statusBar().currentMessage(), "已写入 6 条回填记录")
        self.assertEqual([history.mark_state(session.doc.members[m]) for m in ("matched", "other")], ["tool", "unknown"])
        self.assertEqual(set(signal_rows), {0, 1})
        self.assertEqual([window.model.index(row, C_CN).data(ORIGIN_ROLE) for row in (0, 1)],
                         [("changed", "tool"), ("changed", "unknown")])
        self.assertIn("回填 · 工具：改动集", window.source.toPlainText())
        self.assertIn("原字幕：初稿　共 2 版", [label.toolTip() for label in window.editor.findChildren(_OriginLine)])
        self.assertFalse(session.dirty)
        self.assert_unchanged_documents()
        histories = [path.read_bytes() for path in self.history_paths]
        dialog.dry_run.click()
        self.assertEqual(dialog.report.toPlainText(), EMPTY_EPISODES + EMPTY_TOTAL)
        self.assert_idle(dialog)
        dialog.write.click()
        self.assertEqual([path.read_bytes() for path in self.history_paths], histories)

    def test_saved_folders_are_project_specific_and_missing_paths_are_skipped(self):
        missing = self.folder.parent / "找不到的文件夹"
        missing.mkdir()
        dialog = self.dialog()
        self.choose_folder(dialog, missing)
        self.settings.sync()
        missing.rmdir()
        settings = QSettings(self.settings.fileName(), QSettings.Format.IniFormat)
        digest = sha1(str(self.project.root.resolve()).encode("utf-8")).hexdigest()[:12]
        key = f"backfill/changesets/{digest}"
        self.assertEqual(settings.value(key, type=list), [str(self.folder), str(missing)])
        reopened = self.dialog(add_folder=False, settings=settings)
        self.assertEqual([reopened.folders.item(i).text() for i in range(2)],
                         [str(self.folder), f"{missing}（找不到）"])
        reopened.dry_run.click()
        self.assertEqual(reopened.report.toPlainText(), EPISODE + TOTAL + f"\n跳过变更单 {missing}：找不到变更单目录")
        different = Project.create(self.folder.parent / "另一个工程", "另一个工程")
        with patch.object(self.window.session, "project", different):
            other = self.dialog(add_folder=False, settings=settings)
        self.assertEqual(other.folders.count(), 0)

    def test_manifest_picker_persists_per_project_and_invalidates_dry_run(self):
        manifest = self.manifest()
        dialog = self.dialog(add_folder=False)
        self.assertEqual(dialog.manifest_label.text(), "（未选）")
        self.assertEqual((dialog.choose_manifest.text(), dialog.clear_manifest.text()), ("选择…", "清除"))
        self.assertFalse(dialog.clear_manifest.isEnabled())

        dialog.dry_run.click()
        self.assertTrue(dialog.write.isEnabled())
        self.choose_manifest(dialog, "")
        self.assertTrue(dialog.write.isEnabled())
        self.choose_manifest(dialog, manifest)
        self.assertEqual(dialog.manifest_label.text(), str(manifest))
        self.assertTrue(dialog.clear_manifest.isEnabled())
        self.assertTrue(dialog.empty_folders.isHidden())
        self.assertFalse(dialog.write.isEnabled())

        self.settings.sync()
        settings = QSettings(self.settings.fileName(), QSettings.Format.IniFormat)
        reopened = self.dialog(add_folder=False, settings=settings)
        self.assertEqual(reopened.manifest_label.text(), str(manifest))
        self.assertFalse(reopened.write.isEnabled())
        different = Project.create(self.folder.parent / "另一个工程", "另一个工程")
        with patch.object(self.window.session, "project", different):
            other = self.dialog(add_folder=False, settings=settings)
        self.assertEqual(other.manifest_label.text(), "（未选）")

        reopened.dry_run.click()
        self.assertTrue(reopened.write.isEnabled())
        reopened.clear_manifest.click()
        self.assertEqual(reopened.manifest_label.text(), "（未选）")
        self.assertFalse(reopened.clear_manifest.isEnabled())
        self.assertFalse(reopened.write.isEnabled())
        self.assertFalse(reopened.empty_folders.isHidden())
        settings.sync()
        self.assertEqual(self.dialog(add_folder=False).manifest_label.text(), "（未选）")
        self.assertFalse(any(path.exists() for path in self.history_paths))
        self.assert_unchanged_documents()

    def test_manifest_dry_run_and_write_share_core_report(self):
        manifest = self.manifest(
            {"backup": "复核前", "batch": "校对", "lines": [
                {"episode": "S01E01", "member": "other", "after": "另改稿"},
                {"episode": "S01E01", "group": "first", "lane": "translation"},
            ]},
            {"backup": "变更单前-初校", "batch": "初校批次", "scope": "interval"},
            {"backup": "未存", "batch": "缺失", "scope": "interval"},
        )
        dialog = self.dialog()
        self.choose_manifest(dialog, manifest)
        expected_report = (EPISODE + "  归属：1 条（对上清单 1）；点名但这一段没改 1；已对上变更单不覆盖 1\n"
                           "    点名但这一段没改：S01E01 · first · translation\n" + TOTAL
                           + "\n归属合计：1 条；点名但这一段没改 1；已对上变更单不覆盖 1"
                             "\n清单里的备份「未存」在工程里找不到")
        dialog.dry_run.click()
        self.assertEqual(dialog.report.toPlainText(), expected_report)
        self.assertTrue(dialog.write.isEnabled())
        self.assertFalse(any(path.exists() for path in self.history_paths))

        dialog.write.click()
        self.assertEqual(dialog.report.toPlainText(), expected_report + "\n已写入 3 条回填记录\n已写入 1 条归属记录")
        history = self.window.session.episode.text_history
        member = self.window.session.doc.members["other"]
        self.assertEqual(history.mark_state(member), "tool")
        current = self.history_paths[0].read_bytes()
        attr, = [entry for entry in map(json.loads, current.splitlines()) if entry.get("type") == "attribution"]
        self.assertEqual((attr["member"], attr["evidence"]), ("other", "list_text"))
        self.assertEqual(history.record(attr["target"])["by"], "unknown")
        dialog.dry_run.click()
        self.assertFalse(dialog.write.isEnabled())
        self.assertEqual(self.history_paths[0].read_bytes(), current)
        self.assertFalse(self.history_paths[1].exists())
        self.assert_unchanged_documents()

    def test_cancel_attribution_only_write_preserves_first_episode_and_refreshes_marks(self):
        dialog = self.dialog()
        dialog.season.click()
        dialog.dry_run.click()
        dialog.write.click()
        histories = [path.read_bytes() for path in self.history_paths]
        manifest = self.manifest({"backup": "复核前", "batch": "校对", "scope": "interval"})
        self.choose_manifest(dialog, manifest)
        dialog.dry_run.click()
        self.assertEqual(dialog.report.toPlainText().count("  归属：1 条（按批次归属 1）"), 2)
        self.assertIn("归属合计：2 条", dialog.report.toPlainText())
        self.assertTrue(dialog.write.isEnabled())
        self.assertEqual([path.read_bytes() for path in self.history_paths], histories)

        self.cancel_between_episodes(dialog, write_backfill, "正在写入 S01E02（2／2）…")
        self.assertEqual(dialog.report.toPlainText(), "已取消：已写入 0 条回填记录，1 条归属记录（1 集），其余没有写入。")
        first = self.history_paths[0].read_bytes()
        self.assertTrue(first.startswith(histories[0]))
        self.assertIn(b'"type":"attribution"', first[len(histories[0]):])
        self.assertEqual(self.history_paths[1].read_bytes(), histories[1])
        self.assertEqual(self.window.model.index(1, C_CN).data(ORIGIN_ROLE), ("changed", "tool"))
        self.assert_unchanged_documents()

    def test_invalid_manifest_prevents_write_and_restores_controls(self):
        manifest = self.manifest({"backup": "复核前", "batch": "校对", "scope": "interval"})
        dialog = self.dialog()
        self.choose_manifest(dialog, manifest)
        dialog.season.click()
        dialog.dry_run.click()
        self.assertTrue(dialog.write.isEnabled())
        manifest.write_text("!", encoding="utf-8")

        with patch.object(QMessageBox, "warning", side_effect=lambda *_: self.assert_idle(dialog)) as warning:
            dialog.write.click()
        warning.assert_called_once_with(dialog, "从备份和变更单回填", f"回填失败：无法识别的归属清单：{manifest}")
        self.assertTrue(dialog.clear_manifest.isEnabled())
        self.assertFalse(any(path.exists() for path in self.history_paths))
        self.assert_unchanged_documents()

    def test_skipped_backups_and_changesets_are_appended_to_report(self):
        backup = self.episodes[0].dir / "journal" / "backups" / "document-20240103-损坏.json"
        bad_changeset = self.folder / "损坏.json"
        for path in (backup, bad_changeset):
            path.write_text("!", encoding="utf-8")
        dialog = self.dialog()
        dialog.dry_run.click()
        reason = "Expecting value: line 1 column 1 (char 0)"
        self.assertEqual(dialog.report.toPlainText(), EPISODE + TOTAL
                         + f"\n跳过备份 {backup.name}：{reason}\n跳过变更单 {bad_changeset}：{reason}")

    def cancel_between_episodes(self, dialog, operation, expected_progress):
        observed = []

        def cancel():
            observed.append((dialog.progress.text(), dialog.close_button.text(),
                             self.app.overrideCursor().shape(),
                             [button.isEnabled() for button in (dialog.dry_run, dialog.write, dialog.current,
                                                                dialog.season, dialog.folders, dialog.add_folder,
                                                                dialog.remove_folder, dialog.choose_manifest,
                                                                dialog.clear_manifest)]))
            dialog.close_button.click()

        def first(*args):
            result = operation(*args)
            QTimer.singleShot(0, cancel)
            return result

        target = operation.__name__
        with patch.object(view, target, side_effect=first) as doing:
            (dialog.write if target == "write_backfill" else dialog.dry_run).click()
        doing.assert_called_once()
        self.assertEqual(observed, [(expected_progress, "取消", Qt.CursorShape.WaitCursor, [False] * 9)])
        self.assert_idle(dialog)

    def test_cancel_dry_run_keeps_both_episodes_untouched(self):
        dialog = self.dialog()
        dialog.season.click()
        self.cancel_between_episodes(dialog, plan_backfill, "正在核对 S01E02（2／2）…")
        self.assertEqual(dialog.report.toPlainText(), "已取消，没有写入。")
        self.assertFalse(any(path.exists() for path in self.history_paths))
        self.assert_unchanged_documents()

    def test_cancel_write_preserves_first_episode_only(self):
        dialog = self.dialog()
        dialog.season.click()
        dialog.dry_run.click()
        self.cancel_between_episodes(dialog, write_backfill, "正在写入 S01E02（2／2）…")
        self.assertEqual(dialog.report.toPlainText(), "已取消：已写入 3 条回填记录（1 集），其余没有写入。")
        self.assertEqual([path.is_file() for path in self.history_paths], [True, False])
        self.assertEqual(self.window.statusBar().currentMessage(), "已写入 3 条回填记录")
        self.assert_unchanged_documents()

    def test_closing_busy_dialog_cancels_without_dismissing_it(self):
        dialog = self.dialog()
        dialog.season.click()
        dialog.show()
        closed = []

        def close():
            closed.append(dialog.close())

        def first(*args):
            result = plan_backfill(*args)
            QTimer.singleShot(0, close)
            return result

        with patch.object(view, "plan_backfill", side_effect=first) as planned:
            dialog.dry_run.click()
        planned.assert_called_once()
        self.assertEqual(closed, [False])
        self.assertTrue(dialog.isVisible())
        self.assertEqual(dialog.report.toPlainText(), "已取消，没有写入。")
        self.assert_idle(dialog)
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        self.assertFalse(dialog.isVisible())

    def test_error_restores_cursor_and_stops_before_next_episode(self):
        dialog = self.dialog()
        dialog.season.click()
        dialog.dry_run.click()
        with patch.object(view, "write_backfill", side_effect=OSError("模拟写入失败")) as failed, \
                patch.object(QMessageBox, "warning", side_effect=lambda *_: self.assert_idle(dialog)) as warning:
            dialog.write.click()
        failed.assert_called_once()
        warning.assert_called_once_with(dialog, "从备份和变更单回填", "回填失败：模拟写入失败")
        self.assertEqual(dialog.report.toPlainText(), "")
        self.assertFalse(any(path.exists() for path in self.history_paths))
        self.assert_unchanged_documents()

    def test_write_replans_after_dry_run_and_reports_no_new_records(self):
        dialog = self.dialog()
        dialog.dry_run.click()
        backups = self.episodes[0].dir / "journal" / "backups"
        for file in backups.glob("*.json"):
            file.rename(file.with_suffix(".old"))
        dialog.write.click()
        self.assertEqual(dialog.report.toPlainText(), "S01E01\n  最早的备份之前：来源不详 0\n"
                         + EMPTY_TOTAL + "\n已写入 0 条回填记录")
        self.assertEqual(self.window.statusBar().currentMessage(), "没有新的回填记录")
        self.assertFalse(self.history_paths[0].exists())
        self.assert_idle(dialog)

    def test_pending_live_edit_survives_write_and_undo(self):
        dialog = self.dialog()
        session = self.window.session
        history = session.episode.text_history
        dialog.dry_run.click()
        self.window._on_text("matched", "未保存稿")
        pending = list(history.pending)
        record, = pending
        self.assertEqual((record["by"], record["before"], record["after"]), ("manual", "校订稿", "未保存稿"))
        dialog.write.click()
        self.assertEqual(dialog.report.toPlainText(), EPISODE + TOTAL + "\n已写入 3 条回填记录")
        self.assertEqual(history.pending, pending)
        self.assertEqual(current_text(session.doc.members["matched"]), "未保存稿")
        self.assertTrue(session.dirty)
        self.assert_unchanged_documents()
        saved = [json.loads(line) for line in self.history_paths[0].read_bytes().splitlines()]
        self.assertEqual([(r["member"], r["by"], r["after"]) for r in saved if r.get("type") == "text"],
                         [("other", "unknown", "早稿"), ("matched", "tool", "校订稿"),
                          ("other", "unknown", "另改稿")])
        self.assertNotIn(record["id"], [r.get("id") for r in saved])
        session.editor.history.undo()
        self.assertEqual(history.mark_state(session.doc.members["matched"]), "tool")
