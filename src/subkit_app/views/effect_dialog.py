"""特效栏… (字幕 → 位置, the position bar's 「滚动特效 ▾」): the Effect field of each line of a group — in practice
a fansub note scrolling across the screen (Banner;… / Scroll up;…) — as preview and export write it."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from PySide6.QtWidgets import QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit, QVBoxLayout

from ..help import dialog_buttons

FORMAT_HINT = ("Banner;每移动 1 像素的毫秒数;方向（0 从右往左，1 从左往右）;两端淡出的宽度\n"
               "Scroll up（或 Scroll down）;上边界 Y;下边界 Y;每移动 1 像素的毫秒数;淡出的高度\n"
               "毫秒数越小滚得越快。整行滚动时，位置、对齐点和自动换行都不起作用。")


@dataclass
class EffectRow:
    member: str
    label: str                    # 「翻译：注：……」
    shown: str                    # the field preview and export write now
    source: Optional[str] = None  # the source line's own field (None: typed in DuoSub)
    canvas: str = ""              # the source's canvas when it differs from the episode's, e.g. "640×360"


class EffectDialog(QDialog):
    """``changes`` after Accepted: member id → new field, or None for the source line's own field."""

    help_anchor = "scroll-effect"

    def __init__(self, rows: list[EffectRow], canvas: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("特效栏")
        self.setMinimumWidth(560)
        self.rows = rows
        self.changes: dict[str, Optional[str]] = {}
        layout = QVBoxLayout(self)
        intro = QLabel(f"特效栏（Effect）让整行滚动。数值按导出画布 {canvas} 算，留空就不用特效；"
                       "原字幕不变，可以撤销。")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        form = QFormLayout()
        self.edits: dict[str, QLineEdit] = {}
        for row in rows:
            edit = QLineEdit(row.shown)
            edit.setPlaceholderText("（不用特效）")
            edit.setClearButtonEnabled(True)
            self.edits[row.member] = edit
            form.addRow(row.label, edit)
            if row.source:
                where = f"，{row.canvas} 画布，导出时按画布换算" if row.canvas else ""
                note = QLabel(f"原字幕：{row.source}{where}")
                note.setStyleSheet("color:#57606a;")
                form.addRow("", note)
        layout.addLayout(form)
        hint = QLabel(FORMAT_HINT)
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#57606a;")
        layout.addWidget(hint)
        buttons = QDialogButtonBox()
        self.apply_button = buttons.addButton("应用", QDialogButtonBox.ButtonRole.AcceptRole)
        self.restore_button = buttons.addButton("恢复原字幕的特效栏", QDialogButtonBox.ButtonRole.ResetRole)
        restorable = any(row.source is not None for row in rows)
        self.restore_button.setEnabled(restorable)
        self.restore_button.setToolTip("" if restorable else "这一组的行都是在 DuoSub 里打的，没有原字幕的特效栏")
        cancel = buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        cancel.setText("取消")
        self.apply_button.clicked.connect(self._apply)
        self.restore_button.clicked.connect(self._restore)
        buttons.rejected.connect(self.reject)
        dialog_buttons(self, buttons)
        layout.addWidget(buttons)

    def _apply(self) -> None:
        self.changes = {row.member: text for row in self.rows
                        if (text := self.edits[row.member].text().strip()) != row.shown.strip()}
        self.accept()

    def _restore(self) -> None:
        self.changes = {row.member: None for row in self.rows if row.source is not None}
        self.accept()
