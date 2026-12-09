"""Edit a project's terminology table and check a detached subtitle snapshot."""

from __future__ import annotations

from copy import deepcopy
import re
from threading import Event

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, QRunnable, Qt, Signal, Slot
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QDialog, QHBoxLayout, QLabel,
                               QMessageBox, QPushButton, QSplitter, QStatusBar, QTableView,
                               QTableWidget, QTableWidgetItem, QVBoxLayout)

from subkit.core.terms import FORMAT, FORMAT_VERSION, TERMS_PATH, check_terms, save_terms, validate_terms
from subkit.core.workspace import DOCUMENT_FILE
from subkit.model.serialize import load_document
from subkit.proc import CancelledError

from .. import pool as job_pool
from ..help import dialog_buttons


class _CheckSignals(QObject):
    progress = Signal(int, int, str)
    finished = Signal()


class TermsCheckJob(QRunnable):
    def __init__(self, terms, entries, current_id, current_doc):
        super().__init__()
        self.setAutoDelete(False)
        self.terms = terms
        self.entries = entries
        self.current_id = current_id
        self.current_doc = current_doc
        self.signals = _CheckSignals()
        self.cancelled = Event()
        self.issues = []
        self.error = None
        self.episode = ""

    def _check_cancelled(self):
        if self.cancelled.is_set():
            raise CancelledError()

    def _documents(self):
        for index, (eid, path) in enumerate(self.entries, 1):
            self._check_cancelled()
            self.episode = eid
            self.signals.progress.emit(index, len(self.entries), eid)
            if eid == self.current_id:
                doc = self.current_doc
            else:
                try:
                    doc = load_document(path)
                except FileNotFoundError:
                    doc = None
            yield eid, doc

    def run(self):
        try:
            self._check_cancelled()
            self.issues, _summaries = check_terms(self.terms, self._documents(), check_cancelled=self._check_cancelled)
        except CancelledError:
            self.cancelled.set()
        except Exception as exc:
            self.error = " · ".join(filter(None, (self.episode, str(exc) or type(exc).__name__)))
        finally:
            self.signals.finished.emit()


class _ResultsModel(QAbstractTableModel):
    HEADERS = ("集", "行", "时间", "日文", "应作", "现在")

    def __init__(self, parent):
        super().__init__(parent)
        self.issues = []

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
        if role == Qt.ItemDataRole.ToolTipRole and index.column() == 5:
            return issue["translation"]
        if role == Qt.ItemDataRole.DisplayRole:
            forms = dict.fromkeys(item["zh"] for item in issue["found"])
            current = "／".join(forms) + "（另一条术语）" if forms else "没有这个写法"
            return (issue["episode"], issue["row"], issue["time"], issue["ja"],
                    "／".join(issue["expected"]), current)[index.column()]
        return None


class TermsDialog(QDialog):
    help_anchor = "terms"

    def __init__(self, project, terms, *, current_session, jump, parent):
        super().__init__(parent)
        self.project = project
        self.path = project.root / TERMS_PATH
        self.current_session = current_session
        self.jump = jump
        self._job = None
        self.setWindowTitle("术语表")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(900, 600)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("同一格有多个写法时，用「／」分隔。"))
        splitter = QSplitter(Qt.Orientation.Vertical)
        layout.addWidget(splitter, 1)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(("日文", "中文写法", "备注"))
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 220)
        self.table.setColumnWidth(1, 220)
        splitter.addWidget(self.table)
        for term in terms:
            self._insert_row(term)
        self._saved_rows = self._rows()
        self.table.itemChanged.connect(self._normalize_separator)

        self.results = QTableView()
        self.results_model = _ResultsModel(self.results)
        self.results.setModel(self.results_model)
        self.results.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.results.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.results.verticalHeader().hide()
        self.results.horizontalHeader().setStretchLastSection(True)
        self.results.setWordWrap(False)
        for column, width in enumerate((85, 55, 85, 140, 205)):
            self.results.setColumnWidth(column, width)
        self.results.doubleClicked.connect(self._jump_result)
        self.results.hide()
        splitter.addWidget(self.results)

        self.add_button = QPushButton("添加行")
        self.add_button.clicked.connect(self._add_row)
        self.delete_button = QPushButton("删除行")
        self.delete_button.setEnabled(False)
        self.delete_button.clicked.connect(self._delete_row)
        self.table.itemSelectionChanged.connect(self._update_delete)
        self.check_button = QPushButton("检查全季")
        self.check_button.clicked.connect(self._start_check)
        self.cancel_button = QPushButton("取消检查")
        self.cancel_button.clicked.connect(self._cancel_check)
        self.cancel_button.hide()
        self.save_button = QPushButton("保存")
        self.save_button.clicked.connect(self._save)
        close_button = QPushButton("关闭")
        close_button.clicked.connect(self.close)
        buttons = QHBoxLayout()
        auxiliary = (self.add_button, self.delete_button, self.check_button, self.cancel_button)
        for button in (*auxiliary, self.save_button, close_button):
            buttons.addWidget(button)
        dialog_buttons(self, buttons, auxiliary=auxiliary, default=False)
        layout.addLayout(buttons)

        self.status = QStatusBar()
        self.status.setSizeGripEnabled(False)
        layout.addWidget(self.status)

    def _insert_row(self, term=None):
        row = self.table.rowCount()
        self.table.insertRow(row)
        ja, zh, note = (term.ja, term.zh, term.note) if term else ((), (), "")
        for column, spellings in enumerate((ja, zh)):
            item = QTableWidgetItem("／".join(spellings))
            # Keep spellings from JSON intact when the cell has not been edited,
            # including literal slashes that the table uses as separators.
            item.setData(Qt.ItemDataRole.UserRole, list(spellings))
            self.table.setItem(row, column, item)
        self.table.setItem(row, 2, QTableWidgetItem(note))
        return row

    def _add_row(self):
        row = self._insert_row()
        self.table.setCurrentCell(row, 0)
        self.table.editItem(self.table.item(row, 0))

    def _normalize_separator(self, item):
        if item.column() < 2:
            text = item.text()
            stored = item.data(Qt.ItemDataRole.UserRole)
            if "/" in text and text != "／".join(stored):
                item.setText(text.replace("/", "／"))

    def _update_delete(self):
        self.delete_button.setEnabled(bool(self.table.selectionModel().selectedRows()))

    def _delete_row(self):
        selected = self.table.selectionModel().selectedRows()
        if selected:
            self.table.removeRow(selected[0].row())

    def _commit_editor(self):
        focus = QApplication.focusWidget()
        if focus is not None and focus is not self.table and self.table.isAncestorOf(focus):
            self.table.setFocus()

    def _rows(self):
        return tuple(tuple(self.table.item(row, col).text() for col in range(3))
                     for row in range(self.table.rowCount()))

    def _spellings(self, row, column):
        item = self.table.item(row, column)
        stored = item.data(Qt.ItemDataRole.UserRole)
        text = item.text()
        return stored if text == "／".join(stored) else re.split("[/／]", text)

    def _validated_terms(self):
        self._commit_editor()
        entries = [{"ja": self._spellings(row, 0), "zh": self._spellings(row, 1),
                    "note": self.table.item(row, 2).text()} for row in range(self.table.rowCount())]
        return validate_terms({"format": FORMAT, "format_version": FORMAT_VERSION, "terms": entries})

    def _warning(self, title, exc):
        message = re.sub(r"第 (\d+) 条", r"第 \1 行", str(exc))
        message = message.replace("的 ja", "的日文").replace("的 zh", "的中文写法").replace("的 note", "的备注")
        box = QMessageBox(QMessageBox.Icon.Warning, title, message, QMessageBox.StandardButton.Ok, self)
        box.help_anchor = self.help_anchor
        box.setTextFormat(Qt.TextFormat.PlainText)
        dialog_buttons(box)
        box.exec()
        box.deleteLater()

    def _save(self):
        try:
            terms = self._validated_terms()
            save_terms(self.path, terms)
        except (OSError, ValueError) as exc:
            self._warning("无法保存术语表", exc)
            return False
        for row, term in enumerate(terms):
            for column, spellings in enumerate((term.ja, term.zh)):
                item = self.table.item(row, column)
                item.setText("／".join(spellings))
                item.setData(Qt.ItemDataRole.UserRole, list(spellings))
        self._saved_rows = self._rows()
        if self._job is None:
            self.status.showMessage("术语表已保存")
        return True

    def _start_check(self):
        if self._job is not None:
            return
        try:
            terms = self._validated_terms()
        except ValueError as exc:
            self._warning("无法检查全季", exc)
            return
        self.results_model.set_issues([])
        self.results.hide()
        entries = [(entry["id"], self.project.root / entry["path"] / DOCUMENT_FILE)
                   for entry in self.project.data.get("episodes", ())]
        if not terms or not entries:
            self.status.showMessage("请先添加术语" if not terms else "工程里还没有集")
            return

        session = self.current_session()
        current_id, current_doc = None, None
        if session is not None:
            with session.lock:
                current_id, current_doc = session.episode.id, deepcopy(session.doc)
        job = self._job = TermsCheckJob(terms, entries, current_id, current_doc)
        job.signals.progress.connect(self._progress)
        job.signals.finished.connect(self._finish_check)
        self.check_button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.cancel_button.show()
        self.status.showMessage("正在检查全季术语…")
        job_pool.start(job)

    @Slot(int, int, str)
    def _progress(self, index, total, eid):
        if self._job is not None and not self._job.cancelled.is_set():
            self.status.showMessage(f"检查全季术语 {index}/{total} · {eid}")

    def _cancel_check(self):
        job = self._job
        if job is not None:
            job.cancelled.set()
            self.cancel_button.setEnabled(False)
            self.status.showMessage("正在取消术语检查…")
            if job_pool.try_take(job):
                self._finish_check()

    @Slot()
    def _finish_check(self):
        job, self._job = self._job, None
        if job is None:
            return
        self.cancel_button.hide()
        self.check_button.setEnabled(True)
        if job.cancelled.is_set():
            self.status.showMessage("已取消术语检查")
        elif job.error is not None:
            self.status.showMessage("术语检查失败")
            self._warning("术语检查失败", job.error)
        else:
            self.results_model.set_issues(job.issues)
            self.results.show()
            self.status.showMessage(f"发现 {len(job.issues)} 处术语不一致" if job.issues else "没有发现术语不一致")

    def _jump_result(self, index):
        issue = self.results_model.issues[index.row()]
        eid = issue["episode"]
        session = self.current_session()
        if session is None or eid != session.episode.id:
            short_id = re.sub(r"^S\d+(?=E\d+$)", "", eid)
            self.status.showMessage(f"换到 {short_id} 后可跳转")
        elif self.jump(issue["group"]):
            self.status.showMessage(f"已跳到 {eid} 的字幕组")
        else:
            self.status.showMessage("找不到这一组字幕，可重新检查全季")

    def _confirm_close(self):
        box = QMessageBox(QMessageBox.Icon.Question, "术语表", "术语表有未保存的改动。保存吗？",
                          QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard
                          | QMessageBox.StandardButton.Cancel, self)
        box.help_anchor = self.help_anchor
        box.setDefaultButton(QMessageBox.StandardButton.Save)
        box.setEscapeButton(QMessageBox.StandardButton.Cancel)
        dialog_buttons(box)
        answer = box.exec()
        box.deleteLater()
        return answer == QMessageBox.StandardButton.Discard or (
            answer == QMessageBox.StandardButton.Save and self._save())

    def done(self, result):
        self._commit_editor()
        if self._saved_rows != self._rows() and not self._confirm_close():
            return
        job, self._job = self._job, None
        if job is not None:
            job.cancelled.set()
            job_pool.try_take(job)
        super().done(result)
