"""Review changesets against the current episode's live editor."""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from html import escape
import json

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QDialog, QDialogButtonBox, QHeaderView,
                               QLabel, QTableView, QVBoxLayout)

from subkit.ass.timefmt import cs_to_ass
from subkit.core.changeset import (PASSING_STATUSES, ChangesetError, apply_changes, changeset_backup_label,
                                   check_change, episode_styles, unavailable_change, validate_dependency_episodes)
from subkit.core.suggestions import locate_version, suggestion_record
from subkit.core.text_origin import current_text
from subkit.core.workspace import now, select_episode_entries
from subkit.model.serialize import read_json, write_json_atomic

from ..help import dialog_buttons


_HEADERS = ("行", "时间", "字段", "期望现状", "现在", "改成", "理由", "状态")
_DECISION_FORMAT = "duosub-changeset-decisions"
_DECISION_NAMES = {"approved": "已批准", "rejected": "已驳回"}
_CONFIDENCE = {"high": "高", "medium": "中", "low": "低"}


def _fingerprint(change):
    payload = {"group": change.group, "row": change.row, "member": change.member,
               "expect": change.expect, "set": change.values}
    if change.requires:
        payload["requires"] = change.requires
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(raw.encode("utf-8")).hexdigest()


def _read_decisions(path):
    try:
        data = read_json(path)
    except FileNotFoundError:
        return []
    if (not isinstance(data, dict) or data.get("format") != _DECISION_FORMAT
            or type(data.get("format_version")) is not int or data["format_version"] != 1
            or not isinstance(data.get("decisions"), list)):
        raise ValueError("无法识别 changeset-decisions.json 的格式")
    for entry in data["decisions"]:
        if (not isinstance(entry, dict)
                or any(not isinstance(entry.get(key), str)
                       for key in ("changeset_label", "fingerprint", "decision", "at"))
                or type(entry.get("change_id")) not in (str, int)
                or entry["decision"] not in _DECISION_NAMES):
            raise ValueError("changeset-decisions.json 中有无法识别的决定记录")
    return data["decisions"]


def _episode_changes(changeset, episode):
    resolved = {}
    for change in changeset.changes:
        if change.episode not in resolved:
            try:
                entry, = select_episode_entries(episode.project, change.episode)
            except ValueError:
                resolved[change.episode] = None
            else:
                resolved[change.episode] = entry["id"]
    validate_dependency_episodes(changeset, resolved)
    return [change for change in changeset.changes if resolved[change.episode] == episode.id]


def _field_text(field, value):
    if field in ("start", "end") and type(value) is int:
        return cs_to_ass((value + 5) // 10)
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)


class _ReviewRows(QAbstractTableModel):
    def __init__(self, parent):
        super().__init__(parent)
        self.rows = []

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(_HEADERS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole:
            return _HEADERS[section] if orientation == Qt.Orientation.Horizontal else self.rows[section][1]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        number, _id, cells, stale, message = self.rows[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return cells[index.column()]
        if role == Qt.ItemDataRole.ForegroundRole and stale:
            return QApplication.palette().brush(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text)
        if role == Qt.ItemDataRole.BackgroundRole and number % 2:
            return QApplication.palette().brush(QPalette.ColorRole.AlternateBase)
        if role == Qt.ItemDataRole.ToolTipRole:
            return f"<qt>{escape(message or cells[index.column()])}</qt>"
        return None

    def update_rows(self, rows):
        if len(self.rows) != len(rows):
            self.beginResetModel()
            self.rows = rows
            self.endResetModel()
        elif rows:
            self.rows = rows
            self.dataChanged.emit(self.index(0, 0), self.index(len(rows) - 1, len(_HEADERS) - 1))


class ChangesetReviewDialog(QDialog):
    help_anchor = "changeset"
    jumpRequested = Signal(str)
    manualOverwritten = Signal(int)
    suggestionRecorded = Signal(str)

    def __init__(self, session, changeset, parent=None, *, changeset_sha=None, record_rejected=None):
        super().__init__(parent)
        self.session = session
        self.changeset = changeset
        self.changeset_sha = changeset_sha
        self.record_rejected = record_rejected
        self.label = changeset.label
        episode = session.episode
        self.changes = _episode_changes(changeset, episode)
        self.fingerprints = [_fingerprint(change) for change in self.changes]
        self._fingerprints_by_id = {change.id: fingerprint for change, fingerprint in zip(self.changes, self.fingerprints)}
        self.path = episode.dir / "review" / "changeset-decisions.json"
        self.decisions = self._decision_index(_read_decisions(self.path)) if self.changes else {}
        self._apply_errors = {}
        self._stale = set()
        self._blocked = set()
        # One backup per open dialog: later approvals are covered by undo.
        self._backed_up = False

        self.setWindowTitle(f"导入变更单（逐条批准） · {episode.id}")
        self.resize(1080, 550)
        root = QVBoxLayout(self)
        title = QLabel(self.label)
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setWordWrap(True)
        root.addWidget(title)
        other = len(changeset.changes) - len(self.changes)
        if other:
            root.addWidget(QLabel(f"另有 {other} 条属于其他集，换到那一集后再导入"))
        self.table = QTableView()
        self.model = _ReviewRows(self.table)
        self.table.setModel(self.model)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setWordWrap(False)
        header = self.table.horizontalHeader()
        header.setSectionsMovable(False)
        for column, width in enumerate((48, 86, 110, 120, 120, 120, 220, 180)):
            self.table.setColumnWidth(column, width)
        header.setSectionResizeMode(6, QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().setMaximumWidth(150)
        self.table.doubleClicked.connect(self._jump)
        root.addWidget(self.table, 1)

        self.message = QLabel()
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        self.message.hide()
        root.addWidget(self.message)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.approve_button = buttons.addButton("批准", QDialogButtonBox.ButtonRole.ActionRole)
        self.reject_button = buttons.addButton("驳回", QDialogButtonBox.ButtonRole.ActionRole)
        self.approve_button.clicked.connect(self._approve)
        self.reject_button.clicked.connect(self._reject)
        buttons.rejected.connect(self.close)
        dialog_buttons(self, buttons, auxiliary=(self.approve_button, self.reject_button), default=False)
        root.addWidget(buttons)
        self.table.selectionModel().selectionChanged.connect(self._update_buttons)
        self.refresh()
        session.changed.connect(self._document_changed)

    def _decision_index(self, entries):
        return {entry["fingerprint"]: entry["decision"] for entry in entries if entry["changeset_label"] == self.label}

    def _document_changed(self, _groups):
        self._apply_errors.clear()
        self.refresh()

    def _styles(self, changes):
        if any("style" in change.values for change in changes):
            return episode_styles(self.session.episode)
        return None

    def _dependency_status(self, change):
        pending = []
        for requirement in change.requires:
            decision = self.decisions.get(self._fingerprints_by_id[requirement])
            if decision == "rejected":
                return f"已驳回 {requirement}，无法批准"
            if decision != "approved":
                pending.append(str(requirement))
        return "先批准 " + "、".join(pending) if pending else ""

    def refresh(self):
        doc = self.session.doc
        history = self.session.episode.text_history
        self._stale.clear()
        self._blocked.clear()
        rows = []
        styles_error = None
        try:
            styles = self._styles(self.changes)
        except (OSError, ValueError) as exc:
            styles, styles_error = None, f"无法读取该集导出样式：{exc}"
        starts = {}
        for number, (change, fingerprint) in enumerate(zip(self.changes, self.fingerprints)):
            records = (unavailable_change(change, styles_error) if styles_error and "style" in change.values
                       else check_change(doc, change, styles=styles, history=history))
            error = self._apply_errors.get(number) or next(
                (r["message"] for r in records if r["status"] not in PASSING_STATUSES), "")
            decision = self.decisions.get(fingerprint)
            dependency = self._dependency_status(change) if decision is None else ""
            if dependency:
                self._blocked.add(number)
            stale = bool(error) and decision is None and not dependency
            if stale:
                self._stale.add(number)
            status = _DECISION_NAMES[decision] if decision else dependency or ("已过时" if stale else "待确认")
            if not error and any(record["status"] == "warning" for record in records):
                status += " · 手改"
            if change.group not in starts:
                try:
                    group = doc.group(change.group)
                except KeyError:
                    starts[change.group] = "—"
                else:
                    starts[change.group] = _field_text("start", doc.group_time(group)[0]) if group.members else "—"
            reason = change.reason or ""
            if change.confidence is not None:
                confidence = f"把握：{_CONFIDENCE[change.confidence]}"
                reason = f"{reason}（{confidence}）" if reason else confidence
            for index, record in enumerate(records):
                field = record["field"]
                current = record["current"]
                current_known = current is not None or (field != "time_target" and record["status"] != "error")
                cells = (str(record["row"]) if record["row"] is not None else "—", starts[change.group], field,
                         _field_text(field, record["expected"]) if field in change.expect else "—",
                         _field_text(field, current) if current_known else "—",
                         _field_text(field, record["new"]) if field in change.values else "—", reason, status)
                message = dependency or record["message"] or error
                if dependency and record["status"] == "warning":
                    message = f"{dependency}。{record['message']}"
                rows.append((number, str(change.id) if index == 0 else "", cells, stale, message))
        self.model.update_rows(rows)
        self._update_buttons()

    def _selected(self):
        selected = {self.model.rows[index.row()][0] for index in self.table.selectionModel().selectedRows()}
        if len(selected) == 1:
            return selected.pop()
        return None

    def _update_buttons(self):
        number = self._selected()
        pending = number is not None and self.fingerprints[number] not in self.decisions
        self.approve_button.setEnabled(pending and number not in self._stale and number not in self._blocked)
        self.reject_button.setEnabled(pending)

    def _jump(self, index):
        self.jumpRequested.emit(self.changes[self.model.rows[index.row()][0]].group)

    def _record(self, number, decision):
        entries = _read_decisions(self.path)
        current = self._decision_index(entries)
        fingerprint = self.fingerprints[number]
        if fingerprint in current:
            self.decisions = current
            raise ValueError("这一条已有决定，请查看更新后的状态。")
        entries.append({"changeset_label": self.label, "change_id": self.changes[number].id,
                        "fingerprint": fingerprint, "decision": decision, "at": now()})
        write_json_atomic(self.path, {"format": _DECISION_FORMAT, "format_version": 1, "decisions": entries})
        current[fingerprint] = decision
        self.decisions = current

    def _approve(self):
        number = self._selected()
        if number is None or not self.approve_button.isEnabled():
            return
        session = self.session
        change = self.changes[number]

        def approve(_tx):
            # Its requirements were resolved against this dialog's persisted decisions.
            apply_changes(session.editor, (replace(change, requires=()),), label=self.label, styles=styles,
                          role_styles=session.episode.settings().get("merge", {}).get("styles"), approved_by="manual",
                          changeset=self.changeset, changeset_sha=self.changeset_sha)
            self._record(number, "approved")

        self.message.hide()
        try:
            with session.lock:
                styles = self._styles((change,))
                for record in check_change(session.doc, change, styles=styles, history=session.episode.text_history):
                    if record["status"] not in PASSING_STATUSES:
                        raise change.error(record["field"], record["message"])
                if not self._backed_up:
                    session.episode.backup_document(session.doc, changeset_backup_label(self.label))
                    self._backed_up = True
                # If recording the decision fails, the outer transaction rolls back the live edit.
                session.editor.history.run(self.label, approve)
        except (OSError, ValueError) as exc:
            if isinstance(exc, ChangesetError):
                self._apply_errors[number] = exc.detail
            self._show_error(exc)
            self.refresh()
        else:
            self.manualOverwritten.emit(len(session.editor.manual_overwrites))

    def _reject(self):
        number = self._selected()
        if number is None or not self.reject_button.isEnabled():
            return
        self.message.hide()
        try:
            self._record(number, "rejected")
        except (OSError, ValueError) as exc:
            self._show_error(exc)
        else:
            try:
                self._record_rejected_suggestion(self.changes[number])
            except (OSError, ValueError) as exc:
                self._show_error(f"已驳回。记录建议失败：{exc}")
        self.refresh()

    def _record_rejected_suggestion(self, change):
        if "text" not in change.values or (self.record_rejected is not None and not self.record_rejected()):
            return
        session = self.session
        member = session.doc.members.get(change.member)
        if member is None:
            return
        history = session.episode.text_history
        with session.lock:
            entries = history.version_list(member, session.doc, session.episode.sources, include_prehistory=True)
            target = locate_version(entries, change.expect.get("text", current_text(member)))
            if target is None or target.text == change.values["text"]:
                return
            # Rejecting the same entry again (a reopened change set) records it once.
            if any(record.get("item") == change.id and record["text"] == change.values["text"]
                   for records in history.suggestions_for(member, entries).values() for record in records):
                return
            entry = dict(text=change.values["text"], author=self.changeset.author or "变更单",
                         batch=self.changeset.batch or self.label, reason=change.reason,
                         verdict="rejected", decided_by="你", item=change.id)
            record = suggestion_record(session.episode.id, member, target, entry, now(), source="changeset_review")
            written = history.add_suggestions([record], session.doc)
        self.suggestionRecorded.emit(member.group)
        if not written:
            session.autosave()
            self.message.setText("已驳回。未采纳的建议随下次保存写入修改历史。")
            self.message.show()

    def _show_error(self, error):
        self.message.setText(str(error))
        self.message.show()
