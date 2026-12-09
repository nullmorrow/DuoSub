"""Offscreen project switching with real cross-process locks and local servers."""

from datetime import datetime
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from tests import test_help as fixtures
from tests import test_project_lock as lock_fixtures
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton
from subkit.core import instance
from subkit.core.workspace import PROJECT_FILE, Project
from subkit.model.document import Document, Group, Member, Run
from subkit_app.mainwindow import MainWindow
from subkit_app.session import EpisodeSession
from subkit_app.single_instance import SingleInstance


class ProjectLockUiTests(unittest.TestCase):
    setUpClass = classmethod(fixtures.HelpTests.setUpClass.__func__)
    holder = lock_fixtures.ProjectLockTests.holder
    child_env = lock_fixtures.ProjectLockTests.child_env
    run_child = lock_fixtures.ProjectLockTests.run_child

    def setUp(self):
        fixtures.HelpTests.setUp(self)
        self.enterContext(patch.object(EpisodeSession, "request_preview"))
        self.scratch = Path(self.tmp.name)
        self.a = Project.create(self.scratch / "project-a", "甲").root
        self.b = Project.create(self.scratch / "project-b", "乙").root

    def dispose(self):
        self.window.close_session()
        fixtures.HelpTests.dispose(self)

    def assert_child_lock(self, root, *, busy=False):
        child = self.run_child("-c", """
import sys
from subkit.core.instance import ProjectBusy, lock_project
try:
    with lock_project(sys.argv[1], kind="script"):
        pass
except ProjectBusy as exc:
    if exc.holder and exc.holder["kind"] == "duosub":
        sys.exit(2)
    raise
""", str(root))
        self.assertEqual(child.returncode, 2 if busy else 0, child.stdout + child.stderr)

    def assert_prompt(self, box, message):
        self.assertIsNone(QApplication.overrideCursor())
        self.assertEqual(box.text(), message)
        self.assertEqual(box.help_anchor, "project-lock")
        self.assertEqual(box.button(QMessageBox.StandardButton.Retry).text(), "重试")
        self.assertEqual(box.button(QMessageBox.StandardButton.Cancel).text(), "取消")
        self.assertIn("帮助", [button.text() for button in box.findChildren(QPushButton)])

    def test_open_takes_lock_before_read_and_switch_releases_old_lock(self):
        w = self.window
        open_original = Project.open

        def check_open(root):
            lock = instance.held_project_lock(root)
            self.assertIsNotNone(lock)
            self.assertEqual(instance.read_lock_info(lock.path)["kind"], "duosub")
            return open_original(root)

        with patch.object(Project, "open", side_effect=check_open):
            w.open_project(self.a)
        self.assert_child_lock(self.a, busy=True)
        self.assert_child_lock(self.b)
        w.open_project(self.b)
        self.assert_child_lock(self.a)
        self.assert_child_lock(self.b, busy=True)

    def test_same_resolved_root_reuses_lock(self):
        w = self.window
        w.open_project(self.a)
        first_lock = w._project_lock
        with patch.object(instance, "lock_project") as acquire:
            w.open_project(self.a / ".." / self.a.name)
        acquire.assert_not_called()
        self.assertIs(w._project_lock, first_lock)
        self.assertFalse(first_lock.released)

    def test_script_busy_waits_before_cancel_without_opening(self):
        w = self.window
        w.open_project(self.a)
        old = w.project
        w._project_wait_seconds = 0.04
        wait_status = []
        with self.holder(self.b, kind="script", program="writer.py") as child:
            since = instance.read_lock_info(self.b / "cache" / "duosub.lock")["since"]
            started = datetime.fromisoformat(since)

            def check_wait():
                wait_status.append((w.statusBar().currentMessage(), QApplication.overrideCursor().shape()))

            def cancel(box):
                self.assert_prompt(box, f"《乙》正在被脚本写入（writer.py，进程 {child.pid}，"
                                         f"{started:%H:%M} 开始）。等它写完再打开，免得读到写了一半的文件。")
                return QMessageBox.StandardButton.Cancel

            QTimer.singleShot(0, check_wait)
            dialog = Mock(side_effect=cancel)
            with patch.object(QMessageBox, "exec", new=lambda box: dialog(box)), \
                    patch.object(Project, "open", wraps=Project.open) as open_project:
                w.open_project(self.b)
                open_project.assert_not_called()
                dialog.assert_called_once()
            self.assertEqual(wait_status, [(f"正在等脚本写完《乙》（writer.py，进程 {child.pid}）…",
                                           Qt.CursorShape.WaitCursor)])
        self.assertIs(w.project, old)
        self.assertIsNone(QApplication.overrideCursor())
        self.assert_child_lock(self.a, busy=True)
        self.assert_child_lock(self.b)

    def test_retry_waits_again_and_opens_after_child_is_killed(self):
        w = self.window
        w._project_wait_seconds = 0.04
        calls = []
        with self.holder(self.b, kind="script", program="writer.py") as child:
            def retry(box):
                self.assertIsNone(QApplication.overrideCursor())
                calls.append(box.text())
                if len(calls) == 2:
                    child.kill()
                    child.wait(timeout=5)
                return QMessageBox.StandardButton.Retry

            with patch.object(QMessageBox, "exec", new=retry), \
                    patch.object(w, "_wait_for_project_lock", wraps=w._wait_for_project_lock) as wait:
                w.open_project(self.b)
            self.assertEqual(wait.call_count, 2)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0], calls[1])
        self.assertEqual(w.project.root, self.b)
        self.assertIsNone(QApplication.overrideCursor())
        self.assert_child_lock(self.b, busy=True)

    def test_unexpected_poll_error_restores_existing_cursor(self):
        w = self.window
        w._project_wait_seconds = 0.04
        with self.holder(self.b, kind="script"):
            with self.assertRaises(instance.ProjectBusy) as held:
                instance.lock_project(self.b, kind="duosub")
            QApplication.setOverrideCursor(Qt.CursorShape.CrossCursor)
            try:
                with patch.object(instance, "lock_project", side_effect=[held.exception, ValueError("poll")]):
                    with self.assertRaisesRegex(ValueError, "poll"):
                        w.open_project(self.b)
                self.assertEqual(QApplication.overrideCursor().shape(), Qt.CursorShape.CrossCursor)
            finally:
                QApplication.restoreOverrideCursor()
        self.assertIsNone(w.project)

    def test_reopen_after_script_writes_reads_new_document(self):
        w = self.window
        project = Project.open(self.a)
        ep = project.add_episode("E01")
        group = Group("g", "dialogue", ["m"])
        member = Member("m", "g", "zh-Hans", "translation", "dialogue", 0, 1000, runs=[Run("旧")])
        ep.document = Document(episode=ep.id, groups=[group], members={"m": member})
        ep.save()
        w.open_project(self.a)
        self.assertEqual(w.session.doc.members["m"].runs[0].text, "旧")
        w.open_project(self.b)
        writer = self.run_child("-c", """
import sys
from subkit.core.instance import lock_project
from subkit.core.workspace import Project
with lock_project(sys.argv[1], kind="script", program="writer.py"):
    episode = Project.open(sys.argv[1]).episode("E01")
    episode.document.members["m"].runs[0].text = "新"
    episode.save()
""", str(self.a))
        self.assertEqual(writer.returncode, 0, writer.stdout + writer.stderr)
        with self.holder(self.a, kind="script", program="writer.py") as child:
            # Deliver a Qt callback during the wait. The child exits normally on EOF.
            QTimer.singleShot(0, lambda: child.communicate(timeout=5))
            w._project_wait_seconds = 2
            with patch.object(QMessageBox, "exec", return_value=QMessageBox.StandardButton.Cancel) as dialog:
                w.open_project(self.a)
            dialog.assert_not_called()
        self.assertEqual(w.session.doc.members["m"].runs[0].text, "新")
        self.assertIsNone(QApplication.overrideCursor())

    def test_duosub_and_unreadable_holder_prompt_without_wait_cursor(self):
        w = self.window
        for corrupt, message in (
            (False, "《乙》已经在另一个 DuoSub 里打开。"),
            (True, "《乙》正被别的程序占用，无法确认是谁。"),
        ):
            with self.subTest(corrupt=corrupt), self.holder(self.b, corrupt=corrupt):
                def cancel(box):
                    self.assert_prompt(box, message)
                    return QMessageBox.StandardButton.Cancel

                dialog = Mock(side_effect=cancel)
                with patch.object(QApplication, "setOverrideCursor") as cursor, \
                        patch.object(QMessageBox, "exec", new=lambda box: dialog(box)):
                    w.open_project(self.b)
                cursor.assert_not_called()
                dialog.assert_called_once()
        self.assertIsNone(w.project)

    def test_project_read_failure_and_close_refusals_release_only_new_lock(self):
        w = self.window
        w.open_project(self.a)
        old = w.project
        project_file = self.b / PROJECT_FILE
        settings = project_file.read_bytes()
        project_file.write_bytes(b"{")
        with self.assertRaises(ValueError):
            w.open_project(self.b)
        self.assertIs(w.project, old)
        self.assertIsNone(instance.held_project_lock(self.b))
        project_file.write_bytes(settings)

        terms = Mock()
        terms.close.return_value = False
        with patch.object(w, "_terms_dialog", terms):
            w.open_project(self.b)
        self.assertIs(w.project, old)
        self.assertIsNone(instance.held_project_lock(self.b))
        with patch.object(w, "close_session", return_value=False):
            w.open_project(self.b)
        self.assertIs(w.project, old)
        self.assert_child_lock(self.b)
        self.assert_child_lock(self.a, busy=True)
        self.assertIsNone(QApplication.overrideCursor())

    def test_uncreatable_lock_opens_with_timed_status_warning(self):
        w = self.window
        w.open_project(self.a)
        (self.b / "cache").write_bytes(b"")
        with self.assertRaises(instance.ProjectUnknown) as unknown:
            instance.lock_project(self.b, kind="duosub")
        with patch.object(w.statusBar(), "showMessage", wraps=w.statusBar().showMessage) as show:
            w.open_project(self.b)
        show.assert_called_with(f"没能给《乙》加上“已打开”标记（{unknown.exception.__cause__}）。", 8000)
        self.assertEqual(w.project.root, self.b)
        self.assertIsNone(w._project_lock)
        self.assert_child_lock(self.a)

    def open_episode(self):
        project = Project.open(self.a)
        episode = project.add_episode("E01")
        group = Group("g", "dialogue", ["m"])
        member = Member("m", "g", "zh-Hans", "translation", "dialogue", 0, 1000, runs=[Run("一行字幕")])
        episode.document = Document(episode=episode.id, groups=[group], members={"m": member})
        episode.save()
        self.window.open_project(self.a)
        return episode

    def test_close_project_menu_releases_lock_and_clears_open_episode(self):
        w = self.window
        action = w.action_hub.action("file.close_project")
        self.assertFalse(action.isEnabled())
        file_actions = w.menuBar().actions()[0].menu().actions()
        self.assertIs(file_actions[file_actions.index(w.action_hub.action("file.open")) + 1], action)
        self.assertEqual(action.text(), "关闭工程")
        self.assertEqual(action.property("help_anchor"), "project-lock")
        self.assertEqual(w.action_hub.registry.effective_keys("file.close_project"), ())
        w.action_hub.registry.set_keys("file.close_project", "main", "Ctrl+Alt+W")

        title = w.windowTitle()
        self.open_episode()
        self.assertTrue(action.isEnabled())
        self.assert_child_lock(self.a, busy=True)
        self.assertEqual(w.ep_box.currentText(), "E01")
        self.assertIsNotNone(w.table.model())
        self.assertEqual(w.current_gid, "g")
        w.player.time, w.player.duration, w.player.paused = 1.0, 2.0, False
        w.player.timeChanged.emit(1.0)
        w.player.durationChanged.emit(2.0)
        w.lbl_task.setText("后台状态")
        w.progress.show()

        action.trigger()
        self.assertIsNone(w.project)
        self.assertIsNone(w.session)
        self.assertIsNone(w._project_lock)
        self.assertIsNone(w.table.model())
        self.assertIsNone(w.model)
        self.assertIsNone(w.proxy)
        self.assertIsNone(w.editor.doc)
        self.assertIsNone(w.source.doc)
        self.assertIsNone(w.wave.doc)
        self.assertIsNone(w.watch.ass)
        self.assertIsNone(w.people.project)
        self.assertIsNone(w.quick_colours.project)
        self.assertIsNone(w.current_gid)
        self.assertEqual(w.ep_box.count(), 0)
        self.assertEqual(w.windowTitle(), title)
        self.assertEqual(w.lbl_counts.text(), "")
        self.assertEqual(w.lbl_task.text(), "")
        self.assertTrue(w.progress.isHidden())
        self.assertEqual(w.lbl_time.text(), "0:00:00.00")
        self.assertEqual((w.seek_strip.time, w.seek_strip.duration), (0.0, 0.0))
        self.assertEqual((w.player.time, w.player.duration, w.player.paused), (0.0, 0.0, True))
        w.player.shutdown.assert_called_once()
        self.assertFalse(action.isEnabled())
        self.assertTrue(w.isVisible())
        self.assertFalse(self.settings.contains("last_project"))
        self.assertEqual(w.statusBar().currentMessage(), "已关闭《甲》，脚本现在可以写入它。")
        self.assert_child_lock(self.a)

        w.open_project(self.a)
        self.assertIsNotNone(w.table.model())
        self.assertTrue(action.isEnabled())

    def test_close_project_save_cancellation_keeps_session_and_lock(self):
        w = self.window
        episode = self.open_episode()
        project, session = w.project, w.session
        session.dirty = True
        session.doc.members["m"].runs[0].text = "改过的字幕"
        with patch.object(w, "_ask_save", return_value=QMessageBox.StandardButton.Cancel) as ask:
            w.action_hub.action("file.close_project").trigger()
        ask.assert_called_once_with()
        self.assertIs(w.project, project)
        self.assertIs(w.session, session)
        self.assertEqual(w.ep_box.currentText(), "E01")
        self.assertEqual(self.settings.value("last_project"), str(self.a))
        self.assert_child_lock(self.a, busy=True)
        with patch.object(w, "_ask_save", return_value=QMessageBox.StandardButton.Save) as ask:
            w.close_project()
        ask.assert_called_once_with()
        self.assertIsNone(w.project)
        self.assert_child_lock(self.a)
        self.assertEqual(Project.open(self.a).episode(episode.id).document.members["m"].runs[0].text, "改过的字幕")

    def test_close_project_respects_busy_and_terms_guards(self):
        w = self.window
        w.open_project(self.a)
        project = w.project
        with patch.object(w, "close_session", wraps=w.close_session) as close:
            for guard, value in (("_episode_job", object()), ("_opening_project", True), ("_closing", True)):
                with self.subTest(guard=guard), patch.object(w, guard, value):
                    w.close_project()
                    self.assertIs(w.project, project)
            terms = Mock()
            terms.close.return_value = False
            with patch.object(w, "_terms_dialog", terms):
                w.close_project()
            terms.close.assert_called_once_with()
            close.assert_not_called()
        self.assertIs(w.project, project)
        self.assert_child_lock(self.a, busy=True)

    def test_close_event_refuses_with_lock_then_releases_on_accept(self):
        w = self.window
        w.open_project(self.a)
        event = QCloseEvent()
        with patch.object(w, "close_session", return_value=False):
            w.closeEvent(event)
        self.assertFalse(event.isAccepted())
        self.assert_child_lock(self.a, busy=True)
        self.assertTrue(w.close())
        self.assertIsNone(w._project_lock)
        self.assert_child_lock(self.a)

    def test_marker_server_listens_until_single_instance_closes(self):
        name = f"DuoSub-s3-{uuid4().hex}"
        marker = name + "-projects"
        guard = SingleInstance(name)
        self.addCleanup(guard.deleteLater)
        self.addCleanup(guard.close)
        with patch.object(instance, "marker_name", return_value=marker):
            self.assertTrue(guard.acquire([]))
            self.assertTrue(guard.marker_server.isListening())
            self.assertEqual(guard.marker_server.serverName(), marker)
            if sys.platform == "win32":
                self.assertTrue(instance.duosub_marker_running())
            guard.close()
            self.assertFalse(guard.marker_server.isListening())
            if sys.platform == "win32":
                self.assertFalse(instance.duosub_marker_running())
