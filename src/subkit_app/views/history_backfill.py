"""Recover pre-history text versions for the open episode or season."""

from __future__ import annotations

from contextlib import nullcontext
from hashlib import sha1
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QApplication, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QLabel,
                               QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit, QPushButton,
                               QRadioButton, QVBoxLayout)

from subkit.core.history_backfill import load_backfill_changesets, plan_backfill, report_lines, write_backfill

from .. import help as app_help


class HistoryBackfillDialog(QDialog):
    help_anchor = "text-history-backfill"
    written = Signal(int)

    def __init__(self, session, settings, parent=None):
        super().__init__(parent)
        self.session = session
        self.settings = settings
        digest = sha1(str(session.project.root.resolve()).encode("utf-8")).hexdigest()[:12]
        self._settings_key = f"backfill/changesets/{digest}"
        self._busy = self._cancelled = self._can_write = False

        self.setWindowTitle("从备份和变更单回填")
        self.resize(680, 520)
        root = QVBoxLayout(self)
        intro = QLabel("按备份和变更单，补出开始留痕之前的修改历史。"
                       "只加记录，不改字幕；对不上变更单的改动记作「来源不详」，不会算成手改。")
        intro.setWordWrap(True)
        root.addWidget(intro)

        scope = QHBoxLayout()
        self.current = QRadioButton(f"当前集（{session.episode.id}）")
        self.season = QRadioButton("整季")
        self.current.setChecked(True)
        scope.addWidget(self.current)
        scope.addWidget(self.season)
        scope.addStretch()
        root.addLayout(scope)

        root.addWidget(QLabel("变更单所在的文件夹："))
        folders = QHBoxLayout()
        self.folders = QListWidget()
        self.folders.setMaximumHeight(110)
        folders.addWidget(self.folders, 1)
        folder_buttons = QVBoxLayout()
        self.add_folder = QPushButton("添加文件夹…")
        self.remove_folder = QPushButton("移除")
        for button in (self.add_folder, self.remove_folder):
            button.setAutoDefault(False)
            folder_buttons.addWidget(button)
        folder_buttons.addStretch()
        folders.addLayout(folder_buttons)
        root.addLayout(folders)
        self.empty_folders = QLabel("不加文件夹时，所有改动都记作来源不详。")
        root.addWidget(self.empty_folders)

        self.report = QPlainTextEdit(readOnly=True)
        root.addWidget(self.report, 1)
        self.progress = QLabel()
        self.progress.setTextFormat(Qt.TextFormat.PlainText)
        root.addWidget(self.progress)
        buttons = QDialogButtonBox()
        self.dry_run = buttons.addButton("试跑", QDialogButtonBox.ButtonRole.ActionRole)
        # ApplyRole keeps 写入 next to 试跑 on the right; it emits neither accepted nor rejected.
        self.write = buttons.addButton("写入", QDialogButtonBox.ButtonRole.ApplyRole)
        self.close_button = buttons.addButton("关闭", QDialogButtonBox.ButtonRole.RejectRole)
        root.addWidget(buttons)
        # Shared row: 试跑 | 写入 | 关闭 | 帮助; Enter runs the dry run (写入 is enabled only after one).
        self.help_button = app_help.dialog_buttons(self, buttons, primary=self.dry_run)

        for folder in settings.value(self._settings_key, [], type=list):
            self._add_folder_item(folder)
        self.current.toggled.connect(self._invalidate)
        self.folders.currentRowChanged.connect(self._sync_controls)
        self.add_folder.clicked.connect(self._choose_folder)
        self.remove_folder.clicked.connect(self._remove_folder)
        self.dry_run.clicked.connect(lambda: self._run(writing=False))
        self.write.clicked.connect(lambda: self._run(writing=True))
        buttons.rejected.connect(self.reject)
        self._sync_controls()

    def _add_folder_item(self, folder: str) -> None:
        label = folder if Path(folder).is_dir() else folder + "（找不到）"
        item = QListWidgetItem(label)
        item.setData(Qt.ItemDataRole.UserRole, folder)
        self.folders.addItem(item)

    def _folder_paths(self) -> list[str]:
        return [self.folders.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.folders.count())]

    def _choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "变更单所在的文件夹", str(self.session.project.root))
        if folder:
            folder = str(Path(folder).resolve())
            if folder not in self._folder_paths():
                self._add_folder_item(folder)
                self._save_folders()

    def _remove_folder(self) -> None:
        self.folders.takeItem(self.folders.currentRow())
        self._save_folders()

    def _save_folders(self) -> None:
        self.settings.setValue(self._settings_key, self._folder_paths())
        self._invalidate()

    def _invalidate(self) -> None:
        self._can_write = False
        self._sync_controls()

    def _sync_controls(self) -> None:
        for widget in (self.current, self.season, self.folders, self.add_folder, self.dry_run, self.help_button):
            widget.setEnabled(not self._busy)
        self.remove_folder.setEnabled(not self._busy and self.folders.currentRow() >= 0)
        self.write.setEnabled(not self._busy and self._can_write)
        self.close_button.setText("取消" if self._busy else "关闭")
        self.empty_folders.setVisible(self.folders.count() == 0)

    def reject(self) -> None:
        if self._busy:
            self._cancelled = True
        else:
            super().reject()

    def _run(self, *, writing: bool) -> None:
        if self._busy or (writing and not self._can_write):
            return
        self._busy, self._cancelled = True, False
        self._can_write = False
        self._sync_controls()
        self.report.clear()
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        plans = []
        written = written_episodes = 0
        error = None
        try:
            project, current = self.session.project, self.session.episode
            ids = project.episode_ids() if self.season.isChecked() else [current.id]
            changesets = None
            for i, eid in enumerate(ids, 1):
                activity = "写入" if writing else "核对"
                self.progress.setText(f"正在{activity} {eid}（{i}／{len(ids)}）…")
                QApplication.processEvents()
                if self._cancelled:
                    break
                if changesets is None:
                    changesets = load_backfill_changesets(Path(folder) for folder in self._folder_paths())
                episode = current if eid == current.id else project.episode(eid)
                with self.session.lock if episode is current else nullcontext():
                    plan = plan_backfill(episode, changesets)
                    plans.append(plan)
                    if writing:
                        count = write_backfill(episode, plan)
                        written += count
                        written_episodes += int(count > 0)
        except Exception as exc:
            error = exc
        finally:
            QApplication.restoreOverrideCursor()
            self.progress.clear()
            self._busy = False
            self._sync_controls()

        if writing and (written or (error is None and not self._cancelled)):
            self.written.emit(written)
        if error is not None:
            QMessageBox.warning(self, self.windowTitle(), f"回填失败：{error}")
            return
        if self._cancelled:
            message = (f"已取消：已写入 {written} 条回填记录（{written_episodes} 集），其余没有写入。"
                       if writing else "已取消，没有写入。")
            self.report.setPlainText(message)
            return

        lines = report_lines(plans, written if writing else None)
        lines.extend(f"跳过备份 {item.path}：{item.reason}" for plan in plans for item in plan.skipped_backups)
        if changesets is not None:
            lines.extend(f"跳过变更单 {item.path}：{item.reason}" for item in changesets.skipped)
        self.report.setPlainText("\n".join(lines))
        if not writing:
            self._can_write = any(plan.before_oldest or any(item.records for item in plan.intervals) for plan in plans)
            self._sync_controls()
