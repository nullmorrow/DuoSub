"""Run detached render checks and browse their read-only results."""

from __future__ import annotations

import json
from dataclasses import asdict
from threading import Event

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, QRunnable, Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QComboBox, QDialog, QHBoxLayout,
                               QInputDialog, QLabel, QPushButton, QTableView, QVBoxLayout)

from subkit.ass.timefmt import cs_to_ass
from subkit.core.readonly import ReadOnlyEpisode
from subkit.core.render_check import Issue, check_episode
from subkit.proc import CancelledError

from ..help import dialog_buttons


# The manual's category table is checked against these names.
CATEGORY_NAMES = {
    "missing_glyph": "缺字体或缺字",
    "scroll_unfinished": "滚动未播完",
    "bad_combo": "不兼容的卡拉 OK 样式",
    "reading_speed": "读速过快",
    "short_duration": "显示时间过短",
    "flicker_gap": "间隔过短",
    "out_of_frame": "出画",
    "overlap": "互压",
    "stack": "叠放",
    "wrap": "折行过多",
    "font_size": "字号异常",
}
DIRECTION_NAMES = {None: "—", "traditional": "繁体", "simplified": "简体"}
SEVERITY_NAMES = {"error": "错误", "warn": "警告"}


def choose_scope(parent, *, has_current):
    dialog = QInputDialog(parent)
    dialog.help_anchor = "render-check"
    dialog.setWindowTitle("检查渲染")
    dialog.setLabelText("检查范围")
    dialog.setComboBoxItems(["这一集", "整季"] if has_current else ["整季"])
    dialog.setCancelButtonText("取消")
    dialog_buttons(dialog)
    try:
        if dialog.exec() == QDialog.DialogCode.Accepted:
            return dialog.textValue()
        return None
    finally:
        dialog.deleteLater()


class _CheckSignals(QObject):
    progress = Signal(int, int, str)
    finished = Signal()


class RenderCheckJob(QRunnable):
    def __init__(self, project, entries, current):
        super().__init__()
        self.setAutoDelete(False)
        self.project = project
        self.entries = entries
        self.current = current
        self.signals = _CheckSignals()
        self.cancelled = Event()
        self.issues: list[Issue] = []
        self.error = None

    def cancel(self):
        self.cancelled.set()

    def run(self):
        try:
            for index, (eid, path) in enumerate(self.entries, 1):
                if self.cancelled.is_set():
                    break
                self.signals.progress.emit(index, len(self.entries), eid)
                episode = (self.current if self.current is not None and eid == self.current.id
                           else ReadOnlyEpisode.open(self.project, self.project.root / path))
                if episode.document is not None:
                    self.issues.extend(check_episode(episode, cancel=self.cancelled.is_set))
        except CancelledError:
            self.cancel()
        except Exception as exc:
            self.error = f"{eid} · {str(exc) or type(exc).__name__}"
        finally:
            self.signals.finished.emit()


class _IssueTable(QAbstractTableModel):
    HEADERS = ("集", "行", "时间", "类别", "方向", "说明")

    def __init__(self, parent):
        super().__init__(parent)
        self.issues: list[Issue] = []

    def set_issues(self, issues):
        self.beginResetModel()
        self.issues = issues
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):  # noqa: N802
        return 0 if parent.isValid() else len(self.issues)

    def columnCount(self, parent=QModelIndex()):  # noqa: N802
        return 0 if parent.isValid() else len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.HEADERS[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        issue = self.issues[index.row()]
        explanation = f"【{SEVERITY_NAMES[issue.severity]}】{issue.summary}"
        if role == Qt.ItemDataRole.ToolTipRole and index.column() == 5:
            return explanation
        if role == Qt.ItemDataRole.DisplayRole:
            return (issue.episode, issue.row, cs_to_ass(issue.start // 10), CATEGORY_NAMES[issue.kind],
                    DIRECTION_NAMES[issue.direction], explanation)[index.column()]
        return None


class RenderCheckDialog(QDialog):
    jumpRequested = Signal(str, str)

    def __init__(self, issues, parent=None):
        super().__init__(parent)
        self.help_anchor = "render-check"
        self.setWindowTitle("检查渲染")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(980, 500)
        self.issues = issues

        layout = QVBoxLayout(self)
        filters = QHBoxLayout()
        filters.addWidget(QLabel("类别"))
        self.category = QComboBox()
        self.category.addItem("全部类别")
        for kind, name in CATEGORY_NAMES.items():
            self.category.addItem(name, kind)
        filters.addWidget(self.category)
        filters.addStretch(1)
        self.summary = QLabel()
        filters.addWidget(self.summary)
        layout.addLayout(filters)

        self.table = QTableView()
        self.model = _IssueTable(self.table)
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setWordWrap(False)
        for col, width in enumerate((85, 55, 100, 175, 65)):
            self.table.setColumnWidth(col, width)
        self.table.doubleClicked.connect(self._jump)
        layout.addWidget(self.table)

        self.copy_button = QPushButton("复制为 JSON")
        self.copy_button.clicked.connect(self._copy_json)
        close = QPushButton("关闭")
        close.clicked.connect(self.close)
        buttons = QHBoxLayout()
        buttons.addWidget(self.copy_button)
        buttons.addWidget(close)
        dialog_buttons(self, buttons, auxiliary=(self.copy_button,), default=False)
        layout.addLayout(buttons)

        self.category.currentIndexChanged.connect(self._filter)
        self.category.setEnabled(bool(issues))
        self._filter()

    def _filter(self):
        kind = self.category.currentData()
        shown = [issue for issue in self.issues if kind is None or issue.kind == kind]
        self.model.set_issues(shown)
        if not shown:
            self.summary.setText("该类别没有问题" if self.issues else "没有发现问题")
        else:
            errors = sum(issue.severity == "error" for issue in shown)
            self.summary.setText(f"{errors} 个错误，{len(shown) - errors} 个警告")
        self.copy_button.setEnabled(bool(shown))

    def _jump(self, index):
        issue = self.model.issues[index.row()]
        self.jumpRequested.emit(issue.episode, issue.group)

    def _copy_json(self):
        lines = [json.dumps(asdict(issue), ensure_ascii=False, separators=(",", ":"))
                 for issue in self.model.issues]
        QApplication.clipboard().setText("\n".join(lines))
