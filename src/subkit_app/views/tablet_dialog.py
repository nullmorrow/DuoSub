"""Local tablet connection controls. Closing this tool keeps the switch state."""
from __future__ import annotations

from datetime import datetime
import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtNetwork import QAbstractSocket, QNetworkInterface
from PySide6.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel,
                               QListWidget, QListWidgetItem, QMessageBox, QPushButton,
                               QSpinBox, QVBoxLayout)

from .. import help as app_help


class TabletDialog(QDialog):
    help_anchor = "tablet"

    def __init__(self, backend, settings, parent=None):
        super().__init__(parent)
        self.backend, self.settings = backend, settings
        self.setWindowTitle("平板连接")
        self.resize(520, 360)
        layout = QVBoxLayout(self)
        self.enabled = QCheckBox("允许平板连接")
        layout.addWidget(self.enabled)
        row = QHBoxLayout()
        row.addWidget(QLabel("端口"))
        self.port = QSpinBox()
        self.port.setRange(1024, 65535)
        self.port.setValue(settings.value("tablet/port", 47321, type=int))
        row.addWidget(self.port)
        layout.addLayout(row)
        self.address, self.code = QLabel(), QLabel()
        self.address.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.code.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.address)
        layout.addWidget(self.code)
        self.devices = QListWidget()
        layout.addWidget(self.devices)
        self.unpair = QPushButton("取消配对")
        self.unpair.clicked.connect(self._unpair)
        layout.addWidget(self.unpair)
        self.status = QLabel("没有平板连接")
        layout.addWidget(self.status)
        note = QLabel("首次打开时 Windows 防火墙会询问，只允许「专用网络」。")
        note.setWordWrap(True)
        layout.addWidget(note)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        app_help.dialog_buttons(self, buttons, default=False)
        self.enabled.toggled.connect(self._toggle)
        self.backend.changed.connect(self.refresh)
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        self.refresh()

    def _toggle(self, enabled):
        if enabled:
            try:
                self.settings.setValue("tablet/port", self.port.value())
                self.backend.start(self.port.value())
            except (OSError, ValueError) as exc:
                self.enabled.setChecked(False)
                QMessageBox.warning(self, "平板连接", str(exc))
        else:
            self.backend.stop()
        self.refresh()

    def _unpair(self):
        item = self.devices.currentItem()
        if item is not None and self.backend.pairing is not None:
            self.backend.pairing.unpair(item.data(Qt.ItemDataRole.UserRole))
        self.refresh()

    def refresh(self):
        server = self.backend.server
        active = server is not None
        self.enabled.blockSignals(True)
        self.enabled.setChecked(active)
        self.enabled.blockSignals(False)
        self.port.setEnabled(not active)
        addresses = []
        if active:
            addresses = sorted({address.toString() for address in QNetworkInterface.allAddresses()
                                if address.protocol() == QAbstractSocket.NetworkLayerProtocol.IPv4Protocol
                                and not address.isLoopback()})
        self.address.setText("\n".join(f"电脑地址：{ip}:{server.address[1]}" for ip in addresses) if active else "")
        self.code.setText(f"配对码：{self.backend.pairing.code}" if active else "")
        selected = self.devices.currentItem()
        selected_id = selected.data(Qt.ItemDataRole.UserRole) if selected else None
        self.devices.clear()
        devices = self.backend.pairing.devices() if self.backend.pairing else []
        for device in devices:
            when = datetime.fromtimestamp(device["last_seen"]).strftime("%Y-%m-%d %H:%M:%S")
            item = QListWidgetItem(f"{device['device_name']}　上次连接 {when}")
            item.setData(Qt.ItemDataRole.UserRole, device["device_id"])
            self.devices.addItem(item)
            if selected_id == device["device_id"]:
                self.devices.setCurrentItem(item)
        recent = [d for d in devices if active and time.time() - d["last_seen"] < 35]
        episode = self.backend.window.session.episode.id if self.backend.window.session else ""
        self.status.setText(f"平板已连接：{recent[-1]['device_name']}，正在看 {episode}" if recent else "没有平板连接")
        self.unpair.setEnabled(bool(devices))

class PreviewVideoDialog(QDialog):
    help_anchor = "tablet"

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        from PySide6.QtWidgets import QComboBox, QFormLayout

        self.setWindowTitle("生成平板预览视频")
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.mode, self.size = QComboBox(), QComboBox()
        for label, value in (("自动（推荐）", "auto"), ("显卡（NVENC）", "nvenc"), ("CPU（较慢）", "cpu")):
            self.mode.addItem(label, value)
        for label, value in (("1080p（推荐）", "1080p"), ("720p（省空间）", "720p")):
            self.size.addItem(label, value)
        for combo, key, default in ((self.mode, "mode", "auto"), (self.size, "size", "1080p")):
            combo.setCurrentIndex(max(0, combo.findData(settings.value("tablet/video_" + key, default))))
        form.addRow("方式", self.mode)
        form.addRow("画面大小", self.size)
        layout.addLayout(form)
        self.season = QCheckBox("生成整季")
        layout.addWidget(self.season)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("生成")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        app_help.dialog_buttons(self, buttons)

    def values(self):
        return {"mode": self.mode.currentData(), "size": self.size.currentData()}
