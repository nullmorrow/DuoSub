"""Detached video jobs with GUI-owned status, options and cache validation."""
from __future__ import annotations

from dataclasses import replace
import threading

from PySide6.QtCore import QObject, QRunnable, QTimer, Qt
from PySide6.QtWidgets import QLabel, QProgressBar, QPushButton, QMessageBox

from subkit.proc import CancelledError, KillableRun
from subkit.model.serialize import read_json
from subkit.remote.preview_video import PreviewVideoOptions, generate_preview, is_stale
from subkit.remote.protocol import ProtocolError, VideoAsset

from . import pool


class PreviewVideoJob(QRunnable):
    def __init__(self, tasks, cache_dir):
        super().__init__()
        self.setAutoDelete(False)
        self.tasks, self.cache_dir = tasks, cache_dir
        self.runner = KillableRun()
        self.finished = threading.Event()
        self.progress = (0, 0.0)
        self.results = []
        self.error = None
        self.cancelled = False

    def cancel(self):
        self.cancelled = True
        self.runner.cancel()

    def run(self):
        try:
            for index, (eid, source, options) in enumerate(self.tasks):
                self.runner.check_cancelled()
                self.progress = (index, 0.0)

                def progress(fraction):
                    self.progress = (index, fraction)
                self.results.append(generate_preview(source, self.cache_dir, eid, options,
                                                     progress=progress, runner=self.runner))
        except CancelledError:
            self.cancelled = True
        except Exception as exc:
            self.error = exc
        finally:
            self.finished.set()


class TabletVideos(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.job = None
        self.root = None
        self.widgets = []
        self.report = ""
        self.timer = QTimer(self)
        self.timer.setInterval(100)
        self.timer.timeout.connect(self._poll)

    def options(self, episode, values=None):
        settings = self.window.settings
        options = PreviewVideoOptions(settings.value("tablet/video_mode", "auto"),
                                      settings.value("tablet/video_size", "1080p"),
                                      (episode.data.get("media") or {}).get("audio_track"))
        return replace(options, **(values or {}))

    def episode(self, eid):
        w = self.window
        if w.project is None or eid not in w.project.episode_ids():
            raise ProtocolError("invalid_operation", "Unknown episode", 409)
        if w.session is not None and w.session.episode.id == eid:
            return w.session.episode
        return w.project.episode(eid)

    def start(self, ids, values=None):
        if self.job is not None:
            raise ProtocolError("invalid_operation", "A preview video job is running", 409)
        tasks = []
        for eid in ids:
            ep = self.episode(eid)
            if ep.video is None or not ep.video.is_file():
                raise ProtocolError("video_unavailable", "Source video is unavailable", 409)
            tasks.append((eid, ep.video, self.options(ep, values)))
        if not tasks:
            raise ProtocolError("invalid_operation", "No episodes selected", 409)
        job = PreviewVideoJob(tuple(tasks), self.window.project.cache_dir)
        self.root = self.window.project.root
        self.job = job
        label, bar, cancel = QLabel(), QProgressBar(), QPushButton("取消")
        bar.setRange(0, 100)
        bar.setMaximumWidth(120)
        cancel.clicked.connect(self.cancel)
        self.widgets = [label, bar, cancel]
        for widget in self.widgets:
            self.window.statusBar().addPermanentWidget(widget)
        self.timer.start()
        pool.start(job)
        self._poll()

    def status(self, eid):
        ep = self.episode(eid)
        job = self.job
        if job is not None and self.root == self.window.project.root:
            for index, task in enumerate(job.tasks):
                if task[0] == eid:
                    current, fraction = job.progress
                    if index >= current:
                        return {"status": "generating", "percent": int(fraction * 100) if index == current else 0}
        asset = self.asset_paths(eid)
        if not asset.path.is_file():
            return {"status": "none"}
        try:
            # Existing previews keep their chosen size/mode when local defaults change.
            options = PreviewVideoOptions(**read_json(asset.sidecar)["options"])
        except (OSError, ValueError, KeyError, TypeError):
            return {"status": "stale"}
        if ep.video is None or is_stale(asset.sidecar, ep.video, options):
            return {"status": "stale"}
        return {"status": "ready", "size": asset.path.stat().st_size}

    def asset_paths(self, eid):
        folder = self.window.project.cache_dir / "tablet"
        return VideoAsset(folder / f"{eid}.mp4", folder / f"{eid}.json")

    def asset(self, eid):
        if self.status(eid)["status"] != "ready":
            raise ProtocolError("video_unavailable", "Preview video is unavailable or stale", 409)
        return self.asset_paths(eid)

    def cancel(self):
        if self.job is not None:
            self.job.cancel()
            if pool.try_take(self.job):
                self.job.finished.set()
            if self.widgets:
                self.widgets[2].setEnabled(False)

    def stop(self):
        self.cancel()
        if self.job is not None:
            if not self.job.finished.wait(2):
                return False
            self._finish(show_report=False)
        return True

    def _poll(self):
        job = self.job
        if job is None:
            return
        index, fraction = job.progress
        self.widgets[0].setText(f"生成平板预览视频 {job.tasks[index][0]}（{index + 1}/{len(job.tasks)}）")
        self.widgets[1].setValue(int((index + fraction) / len(job.tasks) * 100))
        if job.finished.is_set():
            self._finish(show_report=True)

    def _finish(self, *, show_report):
        job, self.job = self.job, None
        self.timer.stop()
        for widget in self.widgets:
            self.window.statusBar().removeWidget(widget)
            widget.deleteLater()
        self.widgets = []
        lines = [f"{r.path.stem}：{r.actual_size / 1024 ** 2:.1f} MiB，{r.elapsed_seconds:.1f} 秒，{r.encoder}"
                 for r in job.results]
        if job.cancelled:
            lines.append("已取消")
        if job.error is not None:
            lines.append(f"生成失败：{job.error}")
        self.report = "\n".join(lines)
        self.window.statusBar().showMessage(self.report.replace("\n", "；"), 15000)
        if show_report:
            box = QMessageBox(self.window)
            box.help_anchor = "tablet"
            box.setWindowTitle("生成平板预览视频")
            box.setText(self.report)
            box.setStandardButtons(QMessageBox.StandardButton.Close)
            box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            from .help import add_help_button
            add_help_button(box)
            box.open()
