"""Render-check menu, detached working copy, and results in offscreen Qt."""

from __future__ import annotations

import json
from dataclasses import asdict
import re
from threading import Event, get_ident
import time
import unittest
from unittest.mock import patch

from tests import test_convert_ui as fixtures
from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QInputDialog, QMessageBox

from subkit.core.changeset import load_changeset
from subkit.core.editor_text import editing_text
from subkit.core.readonly import ReadOnlyEpisode
from subkit.core.render_check import Issue, KINDS
from subkit.core.workspace import Project
from subkit.model.document import Document, Group, Member, Run
from subkit_app import help as help_ui
from subkit_app.session import EpisodeSession
from subkit_app.views import render_check


def doc_for(eid):
    groups = [Group(gid, "dialogue", ["m_" + gid]) for gid in ("first", "target")]
    members = {
        m.id: m for m in (
            Member("m_first", "first", "zh-Hans", "translation", "dialogue", 1000, 3000,
                   style="CN", runs=[Run("第一组", ins="first", a=0, b=3)]),
            Member("m_target", "target", "zh-Hans", "translation", "dialogue", 4000, 6000,
                   style="CN", runs=[Run("旧文字", ins="target", a=0, b=3)]),
        )
    }
    return Document(eid, groups=groups, members=members)


class ToolchainUI:
    setUpClass = fixtures.ConversionUI.__dict__["setUpClass"]
    _dispose = fixtures.ConversionUI._dispose

    def setUp(self):
        fixtures.ConversionUI.setUp(self)
        initial_session = self.session
        self.assertTrue(self.window.close_session())
        initial_session.deleteLater()
        preview = patch.object(EpisodeSession, "request_preview")
        preview.start()
        self.addCleanup(preview.stop)
        project = Project.create(self.path / "project", "工具链测试")
        for index in (1, 2):
            eid = f"S01E{index:02}"
            episode = project.add_episode(eid, number=index)
            episode.document = doc_for(eid)
            episode.save()
        self.window.open_project(project.root)
        self.window.show()
        self.app.processEvents()
        self.project, self.session = self.window.project, self.window.session
        self.episode, self.doc = self.session.episode, self.session.doc
        self.addCleanup(self._discard_before_close)

    def _discard_before_close(self):
        if self.window.session is not None:
            self.window.session.dirty = False

    def wait_for(self, condition):
        deadline = time.monotonic() + 5
        while not condition() and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertTrue(condition())


class RenderCheckUI(ToolchainUI, unittest.TestCase):
    def start_check(self, scope):
        def accept_scope():
            dialog = self.window.findChild(QInputDialog)
            observed.append(dialog.help_anchor)
            dialog.setTextValue(scope)
            dialog.accept()

        observed = []
        action = self.window.action_hub.action("file.render_check")
        self.assertEqual(action.property("help_anchor"), "render-check")
        self.assertTrue(action.isEnabled())
        QTimer.singleShot(0, accept_scope)
        action.trigger()
        self.assertEqual(observed, ["render-check"])

    def test_season_snapshot_filter_clipboard_and_cross_episode_jump(self):
        e1, e2 = self.project.episode_ids()
        missing = Issue(e2, 2, "target", "m_target", "missing_glyph", "simplified", "error", 4000,
                        {"chars": "字"}, "有字画不出")
        speed = Issue(e1, 2, "target", "m_target", "reading_speed", None, "warn", 4000,
                      {"cps": 10}, "读得太快")
        worker_called = Event()
        release_worker = Event()
        checked = []
        opened = []
        original_open = ReadOnlyEpisode.open
        gui_thread = get_ident()
        saved = {p: p.read_bytes() for p in self.project.root.glob("episodes/*/document.json")}

        def worker_open(project, path):
            opened.append((path.name, get_ident()))
            return original_open(project, path)

        def check(episode, *, cancel):
            if episode.id == e1:
                worker_called.set()
                if not release_worker.wait(5):
                    raise RuntimeError("测试未释放后台任务")
            checked.append((episode.id, get_ident(), editing_text(episode.document.members["m_target"])))
            return [speed if episode.id == e1 else missing]

        editor = self.session.editor
        editor.replace_editor_text("m_target", "未保存文字")
        with (patch.object(render_check, "check_episode", side_effect=check),
              patch.object(ReadOnlyEpisode, "open", side_effect=worker_open)):
            self.start_check("整季")
            try:
                self.wait_for(worker_called.is_set)
                self.wait_for(lambda: "1/2" in self.window.lbl_render_check.text())
                self.assertTrue(self.window.btn_render_check_cancel.isVisible())
                editor.replace_editor_text("m_target", "启动后的文字")
            finally:
                release_worker.set()
            self.wait_for(lambda: self.window._render_check_results is not None)

        self.assertEqual([(eid, text) for eid, _, text in checked], [(e1, "未保存文字"), (e2, "旧文字")])
        self.assertTrue(all(tid != gui_thread for _, tid, _ in checked))
        self.assertEqual([eid for eid, _ in opened], [e2])
        self.assertNotEqual(opened[0][1], gui_thread)
        self.assertEqual({p: p.read_bytes() for p in saved}, saved)
        dialog = self.window._render_check_results
        self.assertTrue(dialog.isVisible())
        self.assertFalse(dialog.isModal())
        self.assertEqual(dialog.help_anchor, "render-check")
        dialog.activateWindow()
        self.app.processEvents()
        with patch.object(help_ui, "open_manual") as opener:
            QTest.keyClick(dialog, Qt.Key.Key_F1)
            opener.assert_called_once_with("render-check")
        self.assertEqual(dialog.model.rowCount(), 2)
        self.assertEqual(dialog.model.index(0, 5).data(), "【警告】读得太快")
        dialog.copy_button.click()
        self.assertEqual([json.loads(line) for line in self.app.clipboard().text().splitlines()],
                         [asdict(speed), asdict(missing)])
        dialog.category.setCurrentIndex(dialog.category.findData("missing_glyph"))
        self.assertEqual(dialog.model.rowCount(), 1)
        self.assertEqual(dialog.model.index(0, 4).data(), "简体")
        self.assertEqual(dialog.model.index(0, 5).data(), "【错误】有字画不出")
        dialog.copy_button.click()
        self.assertEqual(json.loads(self.app.clipboard().text()), asdict(missing))

        self.window.filter_box.setCurrentText("只看已标记")
        index = dialog.model.index(0, 0)
        pos = dialog.table.visualRect(index).center()
        with patch.object(self.window, "_ask_save", return_value=QMessageBox.StandardButton.Discard):
            QTest.mouseClick(dialog.table.viewport(), Qt.MouseButton.LeftButton, pos=pos)
            QTest.mouseDClick(dialog.table.viewport(), Qt.MouseButton.LeftButton, pos=pos)
        self.assertEqual(self.window.session.episode.id, e2)
        self.assertEqual(self.window.current_gid, "target")
        self.assertEqual(self.window.filter_box.currentText(), "全部")
        self.assertTrue(dialog.isVisible())
        self.assertFalse(self.window.btn_render_check_cancel.isVisible())
        dialog.close()
        self.assertIsNone(self.window._render_check_results)

    def test_empty_results_from_this_episode(self):
        with patch.object(render_check, "check_episode", return_value=[]) as check:
            self.start_check("这一集")
            self.wait_for(lambda: self.window._render_check_results is not None)
        check.assert_called_once()
        dialog = self.window._render_check_results
        self.assertEqual(dialog.summary.text(), "没有发现问题")
        self.assertFalse(dialog.copy_button.isEnabled())
        self.assertEqual(dialog.model.rowCount(), 0)

    def test_cancel_restores_status_and_ignores_partial_results(self):
        started = Event()
        cancelled = Event()

        def check(episode, *, cancel):
            started.set()
            deadline = time.monotonic() + 5
            while not cancel() and time.monotonic() < deadline:
                time.sleep(0.01)
            if cancel():
                cancelled.set()
            return []

        with patch.object(render_check, "check_episode", side_effect=check) as worker:
            self.start_check("整季")
            self.wait_for(started.is_set)
            self.window.btn_render_check_cancel.click()
            self.wait_for(lambda: self.window._render_check_job is None)
        self.assertTrue(cancelled.is_set())
        worker.assert_called_once()
        self.assertIsNone(self.window._render_check_results)
        self.assertFalse(self.window.btn_render_check_cancel.isVisible())
        self.assertEqual(self.window.statusBar().currentMessage(), "已取消渲染检查")
        self.assertTrue(self.window.action_hub.action("file.render_check").isEnabled())

    def test_failed_check_shows_error_and_can_be_run_again(self):
        with (patch.object(render_check, "check_episode", side_effect=RuntimeError("探针失败")),
              patch.object(QMessageBox, "warning") as warning):
            self.start_check("这一集")
            self.wait_for(lambda: warning.called)
        self.assertIn("S01E01 · 探针失败", warning.call_args.args[2])
        self.assertIsNone(self.window._render_check_results)
        self.assertTrue(self.window.action_hub.action("file.render_check").isEnabled())

    def test_manual_categories_and_changeset_example_match_implementation(self):
        manual = (fixtures.ROOT / "docs/manual/index.html").read_text(encoding="utf-8")
        marked_rows = re.findall(r'<tr data-render-kind="([^"]+)"><td>([^<]+)</td>', manual)
        self.assertEqual(dict(marked_rows), render_check.CATEGORY_NAMES)
        self.assertEqual(tuple(kind for kind, _ in marked_rows), KINDS)
        example = re.search(r'<pre id="changeset-example"><code>(.*?)</code></pre>', manual, re.S)[1]
        path = self.path / "changeset.json"
        path.write_text(example, encoding="utf-8")
        changes = load_changeset(path).changes
        self.assertEqual([list(change.values) for change in changes], [["start"], ["text"], ["position"]])
        self.assertIsNotNone(changes[1].member)
