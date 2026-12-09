"""Preview a backup against the open document before replacing its contents."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QHBoxLayout, QHeaderView, QLabel, QPushButton,
                               QSplitter, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from subkit.ass.timefmt import cs_to_ass
from subkit.core.backups import DIFF_LABELS, diff_documents, list_backups, same_document_content
from subkit.model.serialize import document_from_json, read_json
from subkit.model.validate import Report, check_integrity

from ..help import dialog_buttons


DETAIL_LIMIT = 200
DOCUMENT_LABELS = {"karaoke": "卡拉 OK", "tombstones": "删除记录", "rules": "规则",
                   "extra": "其他文档资料", "order": "组顺序"}


def _table(headers):
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    table.verticalHeader().hide()
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    table.horizontalHeader().setStretchLastSection(True)
    return table


class BackupsDialog(QDialog):
    def __init__(self, session, parent=None):
        super().__init__(parent)
        self.help_anchor = "backups"
        self.setWindowTitle("从备份还原")
        self.resize(1040, 540)
        self.session = session
        self.backups = list_backups(session.episode.dir)
        self.restored_label = None
        self.target = None

        layout = QVBoxLayout(self)
        split = QSplitter()
        self.backup_list = _table(("时间", "标签"))
        self.backup_list.setRowCount(len(self.backups))
        for row, backup in enumerate(self.backups):
            self.backup_list.setItem(row, 0, QTableWidgetItem(backup.time.strftime("%Y-%m-%d %H:%M:%S")))
            item = QTableWidgetItem(backup.label)
            item.setToolTip(backup.name)
            self.backup_list.setItem(row, 1, item)
        split.addWidget(self.backup_list)

        pane = QWidget()
        right = QVBoxLayout(pane)
        right.setContentsMargins(0, 0, 0, 0)
        self.summary = QLabel("这一集还没有备份")
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setWordWrap(True)
        right.addWidget(self.summary)
        self.details = _table(("行号", "时间", "类别", "现在 → 备份"))
        self.details.setWordWrap(False)
        right.addWidget(self.details)
        split.addWidget(pane)
        split.setSizes([310, 730])
        layout.addWidget(split)

        self.restore_button = QPushButton("还原")
        self.restore_button.setEnabled(False)
        self.restore_button.clicked.connect(self._restore)
        close = QPushButton("关闭")
        close.clicked.connect(self.reject)
        buttons = QHBoxLayout()
        buttons.addWidget(self.restore_button)
        buttons.addWidget(close)
        dialog_buttons(self, buttons, primary=self.restore_button, default=False)
        layout.addLayout(buttons)

        self.backup_list.currentCellChanged.connect(self._show_diff)
        if self.backups:
            self.backup_list.setCurrentCell(0, 0)

    def _show_diff(self, row, *_):
        self.restore_button.setEnabled(False)
        self.target = None
        self.details.setRowCount(0)
        if row < 0:
            return
        try:
            data = read_json(self.backups[row].path)
            if (not isinstance(data, dict) or not isinstance(data.get("groups"), list)
                    or not isinstance(data.get("members"), dict)):
                raise ValueError("备份缺少有效的字幕组或成员")
            target = document_from_json(data)
            if target.episode != self.session.doc.episode:
                raise ValueError("备份与当前文档的集号对不上")
            integrity = Report()
            check_integrity(target, self.session.episode.sources, integrity)
            if integrity.errors:
                raise ValueError(integrity.errors[0].message)
            diff = diff_documents(self.session.doc, target)
        except (OSError, ValueError, AttributeError, TypeError, KeyError, IndexError, OverflowError, RecursionError) as exc:
            self.summary.setText(f"无法读取备份：{exc}")
            return

        if same_document_content(self.session.doc, target):
            self.summary.setText("现在的字幕与备份内容相同")
            return

        count_labels = [f"{DIFF_LABELS[kind]} {count} 组" for kind, count in diff.category_counts().items() if count]
        lines = [f"与备份相比，当前新增 {len(diff.added)} 组、删除 {len(diff.removed)} 组、改动 {len(diff.changed)} 组"]
        if count_labels:
            lines.append("、".join(count_labels))
        if diff.document_fields:
            fields = "、".join(DOCUMENT_LABELS[field] for field in diff.document_fields)
            lines.append(f"文档差异：{fields}")
        rows = [(item, "新增") for item in diff.added]
        rows.extend((item, "删除") for item in diff.removed)
        rows.extend((item, "、".join(DIFF_LABELS[kind] for kind in item.categories)) for item in diff.changed)
        rows.sort(key=lambda entry: entry[0].row)
        if len(rows) > DETAIL_LIMIT:
            lines.append(f"显示前 {DETAIL_LIMIT} 组明细")
        self.summary.setText("\n".join(lines))
        self.details.setRowCount(min(len(rows), DETAIL_LIMIT))
        for index, (item, category) in enumerate(rows[:DETAIL_LIMIT]):
            change = f"{item.current if item.current is not None else '—'} → {item.backup if item.backup is not None else '—'}"
            for col, value in enumerate((str(item.row), cs_to_ass(item.start // 10), category, change)):
                cell = QTableWidgetItem(value)
                cell.setToolTip(value)
                self.details.setItem(index, col, cell)
        self.target = target
        self.restore_button.setEnabled(True)

    def _restore(self):
        if self.target is None:
            return
        backup = self.backups[self.backup_list.currentRow()]
        try:
            with self.session.lock:
                self.session.episode.backup_document(self.session.doc, "还原前")
                changed = self.session.editor.restore_document(self.target, label="从备份还原")
        except (OSError, ValueError) as exc:
            self.summary.setText(f"还原失败：{exc}")
            return
        if changed:
            self.restored_label = backup.label
        self.accept()
