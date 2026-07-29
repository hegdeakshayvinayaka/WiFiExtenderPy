"""
gui.py
======

PyQt6 desktop front-end for the WiFi Extender.

The GUI is intentionally thin: all real work lives in the backend modules
(:mod:`hotspot`, :mod:`sharing`, :mod:`network`, :mod:`monitor`). This file wires
those together into a dark-themed window with:

* Start / Stop hotspot controls and a profile selector.
* A capability / system report panel (honest about OS limitations).
* A live upload/download bandwidth graph (pyqtgraph).
* A connected-devices table (hostname / MAC / IP).
* Internet-availability + latency + signal indicators.
* A live logs pane fed by the application logger.
* A QR code for the current profile so phones can join by scanning.
* Settings + profile management dialogs with persistence.
* System-tray integration with minimise-to-tray.

Threading model
---------------
Backend start/stop can block for seconds (shelling out to netsh/nmcli), so they
run in :class:`QThread` workers. The :class:`NetworkMonitor` runs on its own
thread and hands samples back via a queued Qt signal, guaranteeing all widget
updates happen on the GUI thread.
"""

from __future__ import annotations

import platform
import sys
from collections import deque
from typing import Deque

import pyqtgraph as pg
from PyQt6.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QColor, QFont, QIcon, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QSystemTrayIcon,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from config import ConfigManager, HotspotProfile, generate_password
from hotspot import HotspotController, HotspotResult
from monitor import MonitorSample, NetworkMonitor
from network import NetworkManager, SystemReport
from qr import qr_pixmap
from utils import LOG_BROADCASTER, current_platform, get_logger, is_admin

logger = get_logger("gui")


# --------------------------------------------------------------------------- #
# Dark theme stylesheet
# --------------------------------------------------------------------------- #

DARK_STYLESHEET = """
QWidget {
    background-color: #1e1f26;
    color: #e6e6e6;
    font-family: 'Segoe UI', 'Cantarell', 'Helvetica Neue', sans-serif;
    font-size: 13px;
}
QMainWindow, QDialog { background-color: #1e1f26; }
QGroupBox {
    border: 1px solid #34363f;
    border-radius: 8px;
    margin-top: 12px;
    padding: 10px;
    font-weight: 600;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 4px;
    color: #8ab4f8;
}
QPushButton {
    background-color: #2d2f3a;
    border: 1px solid #3d3f4b;
    border-radius: 6px;
    padding: 8px 16px;
}
QPushButton:hover { background-color: #3a3d4a; }
QPushButton:pressed { background-color: #454857; }
QPushButton:disabled { color: #6b6d78; background-color: #26272f; }
QPushButton#startButton {
    background-color: #1a7f4b; border-color: #1f9c5c; font-weight: 700;
}
QPushButton#startButton:hover { background-color: #1f9c5c; }
QPushButton#stopButton {
    background-color: #a13a3a; border-color: #c24545; font-weight: 700;
}
QPushButton#stopButton:hover { background-color: #c24545; }
QLineEdit, QComboBox, QSpinBox, QPlainTextEdit {
    background-color: #26272f;
    border: 1px solid #3d3f4b;
    border-radius: 5px;
    padding: 5px;
}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus { border-color: #8ab4f8; }
QTableWidget {
    background-color: #26272f;
    gridline-color: #34363f;
    border: 1px solid #34363f;
    border-radius: 6px;
}
QHeaderView::section {
    background-color: #2d2f3a;
    padding: 6px;
    border: none;
    border-right: 1px solid #34363f;
    font-weight: 600;
}
QTabWidget::pane { border: 1px solid #34363f; border-radius: 6px; }
QTabBar::tab {
    background: #26272f; padding: 8px 16px; border-top-left-radius: 6px;
    border-top-right-radius: 6px; margin-right: 2px;
}
QTabBar::tab:selected { background: #2d2f3a; color: #8ab4f8; }
QLabel#statusValue { font-weight: 700; }
QPlainTextEdit { font-family: 'Consolas', 'Menlo', monospace; font-size: 12px; }
"""


# --------------------------------------------------------------------------- #
# Worker threads for blocking backend calls
# --------------------------------------------------------------------------- #

class HotspotWorker(QThread):
    """Run a blocking hotspot start/stop off the GUI thread.

    Emits :attr:`finished_result` with the :class:`hotspot.HotspotResult` so the
    window can update its UI without ever blocking event processing.
    """

    finished_result = pyqtSignal(object)

    def __init__(
        self,
        controller: HotspotController,
        action: str,
        profile: HotspotProfile | None = None,
        preferred_uplink: str = "",
    ) -> None:
        super().__init__()
        self._controller = controller
        self._action = action
        self._profile = profile
        self._preferred_uplink = preferred_uplink

    def run(self) -> None:  # noqa: D401 - QThread entry point
        try:
            if self._action == "start" and self._profile is not None:
                result = self._controller.start(self._profile, self._preferred_uplink)
            else:
                result = self._controller.stop()
        except Exception as exc:  # noqa: BLE001
            logger.exception("Hotspot worker crashed")
            result = HotspotResult(False, f"Unexpected error: {exc}")
        self.finished_result.emit(result)


# --------------------------------------------------------------------------- #
# Settings dialog
# --------------------------------------------------------------------------- #

class SettingsDialog(QDialog):
    """Edit global application preferences and the active hotspot profile."""

    def __init__(self, config: ConfigManager, report: SystemReport, parent=None) -> None:
        super().__init__(parent)
        self._config = config
        self._report = report
        self.setWindowTitle("Settings & Profiles")
        self.setMinimumWidth(460)
        self._build_ui()
        self._load_values()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        # --- Profile group -------------------------------------------- #
        profile_box = QGroupBox("Hotspot Profile")
        form = QFormLayout(profile_box)

        self.profile_combo = QComboBox()
        self.profile_combo.currentTextChanged.connect(self._on_profile_switch)
        profile_row = QHBoxLayout()
        profile_row.addWidget(self.profile_combo)
        new_btn = QPushButton("New")
        new_btn.clicked.connect(self._new_profile)
        del_btn = QPushButton("Delete")
        del_btn.clicked.connect(self._delete_profile)
        profile_row.addWidget(new_btn)
        profile_row.addWidget(del_btn)
        form.addRow("Profile:", profile_row)

        self.name_edit = QLineEdit()
        form.addRow("Profile name:", self.name_edit)
        self.ssid_edit = QLineEdit()
        form.addRow("SSID:", self.ssid_edit)

        pw_row = QHBoxLayout()
        self.password_edit = QLineEdit()
        gen_btn = QPushButton("Generate")
        gen_btn.clicked.connect(
            lambda: self.password_edit.setText(generate_password())
        )
        pw_row.addWidget(self.password_edit)
        pw_row.addWidget(gen_btn)
        form.addRow("Password:", pw_row)

        self.security_combo = QComboBox()
        self.security_combo.addItems(["wpa2", "wpa3", "open"])
        form.addRow("Security:", self.security_combo)

        self.band_combo = QComboBox()
        self.band_combo.addItems(["2.4", "5"])
        form.addRow("Band (GHz):", self.band_combo)

        self.channel_spin = QSpinBox()
        self.channel_spin.setRange(0, 196)
        self.channel_spin.setSpecialValueText("Auto")
        form.addRow("Channel:", self.channel_spin)

        self.hidden_check = QCheckBox("Hide SSID (do not broadcast)")
        form.addRow("", self.hidden_check)

        layout.addWidget(profile_box)

        # --- Application group ---------------------------------------- #
        app_box = QGroupBox("Application")
        app_form = QFormLayout(app_box)

        self.uplink_combo = QComboBox()
        self.uplink_combo.addItem("Auto-detect", "")
        for adapter in self._report.adapters:
            if adapter.type.value in ("wifi", "ethernet"):
                self.uplink_combo.addItem(
                    f"{adapter.name} ({adapter.type.value})", adapter.name
                )
        app_form.addRow("Internet uplink:", self.uplink_combo)

        self.ping_edit = QLineEdit()
        app_form.addRow("Ping host:", self.ping_edit)

        self.autostart_hotspot = QCheckBox("Start hotspot automatically on launch")
        self.autostart_boot = QCheckBox("Launch this app on system boot")
        self.tray_check = QCheckBox("Minimise to system tray instead of quitting")
        self.reconnect_check = QCheckBox("Auto-reconnect if the hotspot drops")
        for cb in (
            self.autostart_hotspot,
            self.autostart_boot,
            self.tray_check,
            self.reconnect_check,
        ):
            app_form.addRow("", cb)

        layout.addWidget(app_box)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    # ------------------------------------------------------------------ #
    def _load_values(self) -> None:
        self.profile_combo.blockSignals(True)
        self.profile_combo.clear()
        self.profile_combo.addItems(self._config.profile_names())
        self.profile_combo.setCurrentText(self._config.settings.active_profile)
        self.profile_combo.blockSignals(False)
        self._populate_profile(self._config.active_profile())

        settings = self._config.settings
        self.uplink_combo.setCurrentIndex(
            max(0, self.uplink_combo.findData(settings.preferred_uplink))
        )
        self.ping_edit.setText(settings.ping_host)
        self.autostart_hotspot.setChecked(settings.auto_start_hotspot)
        self.autostart_boot.setChecked(settings.auto_start_on_boot)
        self.tray_check.setChecked(settings.minimize_to_tray)
        self.reconnect_check.setChecked(settings.auto_reconnect)

    def _populate_profile(self, profile: HotspotProfile) -> None:
        self.name_edit.setText(profile.name)
        self.ssid_edit.setText(profile.ssid)
        self.password_edit.setText(profile.password)
        self.security_combo.setCurrentText(profile.security)
        self.band_combo.setCurrentText(profile.band)
        self.channel_spin.setValue(profile.channel)
        self.hidden_check.setChecked(profile.hidden)

    def _current_profile_from_fields(self) -> HotspotProfile:
        return HotspotProfile(
            name=self.name_edit.text().strip() or "Default",
            ssid=self.ssid_edit.text().strip(),
            password=self.password_edit.text(),
            channel=self.channel_spin.value(),
            band=self.band_combo.currentText(),
            security=self.security_combo.currentText(),
            hidden=self.hidden_check.isChecked(),
        )

    def _on_profile_switch(self, name: str) -> None:
        profile = self._config.get_profile(name)
        if profile:
            self._populate_profile(profile)

    def _new_profile(self) -> None:
        base = "Profile"
        idx = 1
        existing = set(self._config.profile_names())
        while f"{base} {idx}" in existing:
            idx += 1
        profile = HotspotProfile(name=f"{base} {idx}", ssid="NewExtender",
                                 password=generate_password())
        self._config.upsert_profile(profile)
        self.profile_combo.addItem(profile.name)
        self.profile_combo.setCurrentText(profile.name)

    def _delete_profile(self) -> None:
        name = self.profile_combo.currentText()
        if self._config.delete_profile(name):
            self.profile_combo.removeItem(self.profile_combo.currentIndex())
        else:
            QMessageBox.warning(
                self, "Cannot delete",
                "You must keep at least one profile.",
            )

    def _save(self) -> None:
        profile = self._current_profile_from_fields()
        errors = profile.validate()
        if errors:
            QMessageBox.warning(self, "Invalid profile", "\n".join(errors))
            return
        # Persist the profile (handle rename by removing the old key).
        old_name = self.profile_combo.currentText()
        if old_name != profile.name:
            self._config.delete_profile(old_name)
        self._config.upsert_profile(profile)
        self._config.set_active_profile(profile.name)
        self._config.update_settings(
            preferred_uplink=self.uplink_combo.currentData() or "",
            ping_host=self.ping_edit.text().strip() or "8.8.8.8",
            auto_start_hotspot=self.autostart_hotspot.isChecked(),
            auto_start_on_boot=self.autostart_boot.isChecked(),
            minimize_to_tray=self.tray_check.isChecked(),
            auto_reconnect=self.reconnect_check.isChecked(),
        )
        _apply_autostart(self.autostart_boot.isChecked())
        self.accept()


# --------------------------------------------------------------------------- #
# Main window
# --------------------------------------------------------------------------- #

class MainWindow(QMainWindow):
    """The application's main window and controller glue."""

    # Queued signal so the monitor thread can push samples to the GUI thread.
    sample_ready = pyqtSignal(object)
    log_line = pyqtSignal(str)

    def __init__(self, config: ConfigManager) -> None:
        super().__init__()
        self._config = config
        self._nm = NetworkManager()
        self._controller = HotspotController(self._nm)
        self._report: SystemReport = self._nm.build_report()
        self._worker: HotspotWorker | None = None

        # Rolling graph buffers.
        self._graph_len = 120
        self._up_history: Deque[float] = deque([0.0] * self._graph_len,
                                               maxlen=self._graph_len)
        self._down_history: Deque[float] = deque([0.0] * self._graph_len,
                                                 maxlen=self._graph_len)

        self.setWindowTitle("WiFi Extender")
        self.setMinimumSize(940, 640)

        self._build_ui()
        self._build_tray()
        self._wire_logging()

        # Monitor: emits into sample_ready (queued -> GUI thread).
        self._monitor = NetworkMonitor(
            self._controller,
            self._nm,
            callback=self.sample_ready.emit,
            interval=1.0,
            ping_host=config.settings.ping_host,
        )
        self.sample_ready.connect(self._on_sample)
        self._monitor.start()

        self._refresh_report_view()

        if config.settings.auto_start_hotspot:
            QTimer.singleShot(800, self._start_hotspot)

    # ------------------------------------------------------------------ #
    # UI construction
    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)

        root.addWidget(self._build_control_bar())

        tabs = QTabWidget()
        tabs.addTab(self._build_dashboard_tab(), "Dashboard")
        tabs.addTab(self._build_devices_tab(), "Devices")
        tabs.addTab(self._build_system_tab(), "System")
        tabs.addTab(self._build_logs_tab(), "Logs")
        root.addWidget(tabs, stretch=1)

    def _build_control_bar(self) -> QWidget:
        box = QGroupBox("Hotspot Control")
        layout = QHBoxLayout(box)

        self.profile_combo = QComboBox()
        self.profile_combo.addItems(self._config.profile_names())
        self.profile_combo.setCurrentText(self._config.settings.active_profile)
        self.profile_combo.currentTextChanged.connect(
            self._config.set_active_profile
        )
        layout.addWidget(QLabel("Profile:"))
        layout.addWidget(self.profile_combo)

        self.start_button = QPushButton("Start Hotspot")
        self.start_button.setObjectName("startButton")
        self.start_button.clicked.connect(self._start_hotspot)
        layout.addWidget(self.start_button)

        self.stop_button = QPushButton("Stop Hotspot")
        self.stop_button.setObjectName("stopButton")
        self.stop_button.clicked.connect(self._stop_hotspot)
        self.stop_button.setEnabled(False)
        layout.addWidget(self.stop_button)

        settings_button = QPushButton("Settings")
        settings_button.clicked.connect(self._open_settings)
        layout.addWidget(settings_button)

        layout.addStretch(1)

        self.status_dot = QLabel("● Idle")
        self.status_dot.setObjectName("statusValue")
        self.status_dot.setStyleSheet("color: #b0b0b0;")
        layout.addWidget(self.status_dot)

        return box

    def _build_dashboard_tab(self) -> QWidget:
        widget = QWidget()
        layout = QGridLayout(widget)

        # Live bandwidth graph.
        graph_box = QGroupBox("Live Bandwidth (Mbps)")
        graph_layout = QVBoxLayout(graph_box)
        pg.setConfigOptions(antialias=True)
        self.plot = pg.PlotWidget(background="#26272f")
        self.plot.showGrid(x=True, y=True, alpha=0.2)
        self.plot.setLabel("left", "Mbps")
        self.plot.setLabel("bottom", "seconds ago")
        self.plot.addLegend(offset=(-10, 10))
        x = list(range(-self._graph_len + 1, 1))
        self._down_curve = self.plot.plot(
            x, list(self._down_history), pen=pg.mkPen("#4dabf7", width=2),
            name="Download",
        )
        self._up_curve = self.plot.plot(
            x, list(self._up_history), pen=pg.mkPen("#51cf66", width=2),
            name="Upload",
        )
        graph_layout.addWidget(self.plot)
        layout.addWidget(graph_box, 0, 0, 1, 2)

        # Stat tiles.
        self.stat_labels: dict[str, QLabel] = {}
        stats_box = QGroupBox("Statistics")
        stats_layout = QGridLayout(stats_box)
        tiles = [
            ("download", "Download", "0.00 Mbps"),
            ("upload", "Upload", "0.00 Mbps"),
            ("clients", "Clients", "0"),
            ("signal", "Uplink Signal", "-- %"),
            ("internet", "Internet", "Unknown"),
            ("latency", "Latency", "-- ms"),
        ]
        for i, (key, title, initial) in enumerate(tiles):
            cell = QVBoxLayout()
            title_label = QLabel(title)
            title_label.setStyleSheet("color: #8a8d99; font-size: 11px;")
            value_label = QLabel(initial)
            value_label.setObjectName("statusValue")
            value_label.setStyleSheet("font-size: 18px; color: #e6e6e6;")
            cell.addWidget(title_label)
            cell.addWidget(value_label)
            container = QWidget()
            container.setLayout(cell)
            stats_layout.addWidget(container, i // 3, i % 3)
            self.stat_labels[key] = value_label
        layout.addWidget(stats_box, 1, 0)

        # QR code panel.
        qr_box = QGroupBox("Join by QR")
        qr_layout = QVBoxLayout(qr_box)
        self.qr_label = QLabel("Start the hotspot to see its QR code")
        self.qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.qr_label.setMinimumSize(180, 180)
        qr_layout.addWidget(self.qr_label)
        self.qr_caption = QLabel("")
        self.qr_caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.qr_caption.setStyleSheet("color: #8a8d99;")
        qr_layout.addWidget(self.qr_caption)
        layout.addWidget(qr_box, 1, 1)

        return widget

    def _build_devices_tab(self) -> QWidget:
        widget = QWidget()
        layout = QVBoxLayout(widget)
        self.devices_table = QTableWidget(0, 3)
        self.devices_table.setHorizontalHeaderLabels(["Hostname", "MAC Address", "IP Address"])
        header = self.devices_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.devices_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers
        )
        layout.addWidget(QLabel("Devices currently connected to the hotspot:"))
        layout.addWidget(self.devices_table)
        return widget

    def _build_system_tab(self) -> QWidget:
        widget = QWidget()
        layout = QVBoxLayout(widget)
        self.report_view = QPlainTextEdit()
        self.report_view.setReadOnly(True)
        layout.addWidget(QLabel("Detected capabilities and adapters:"))
        layout.addWidget(self.report_view)
        refresh = QPushButton("Re-scan system")
        refresh.clicked.connect(self._rescan)
        layout.addWidget(refresh)
        return widget

    def _build_logs_tab(self) -> QWidget:
        widget = QWidget()
        layout = QVBoxLayout(widget)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(2000)  # cap memory use
        layout.addWidget(self.log_view)
        clear = QPushButton("Clear log view")
        clear.clicked.connect(self.log_view.clear)
        layout.addWidget(clear)
        return widget

    # ------------------------------------------------------------------ #
    # Tray + logging wiring
    # ------------------------------------------------------------------ #
    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(self)
        self.tray.setIcon(self._app_icon())
        self.tray.setToolTip("WiFi Extender")
        menu = QMenu()
        show_action = QAction("Show / Hide", self)
        show_action.triggered.connect(self._toggle_visibility)
        start_action = QAction("Start Hotspot", self)
        start_action.triggered.connect(self._start_hotspot)
        stop_action = QAction("Stop Hotspot", self)
        stop_action.triggered.connect(self._stop_hotspot)
        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(self._quit)
        for action in (show_action, start_action, stop_action):
            menu.addAction(action)
        menu.addSeparator()
        menu.addAction(quit_action)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _app_icon(self) -> QIcon:
        """Return a simple generated icon (no external asset dependency)."""
        pixmap = QPixmap(64, 64)
        pixmap.fill(QColor("#1a7f4b"))
        return QIcon(pixmap)

    def _wire_logging(self) -> None:
        # Route log records (from any thread) onto the GUI thread via a signal.
        self.log_line.connect(self._append_log)
        LOG_BROADCASTER.subscribe(self.log_line.emit)

    def _append_log(self, line: str) -> None:
        self.log_view.appendPlainText(line)

    # ------------------------------------------------------------------ #
    # Hotspot actions
    # ------------------------------------------------------------------ #
    def _start_hotspot(self) -> None:
        if self._worker and self._worker.isRunning():
            return
        profile = self._config.get_profile(self.profile_combo.currentText())
        if profile is None:
            QMessageBox.warning(self, "No profile", "Select a valid profile first.")
            return
        if not is_admin():
            QMessageBox.information(
                self, "Administrator rights recommended",
                "Creating a hotspot usually requires administrator/root "
                "privileges. If starting fails, relaunch this app elevated.",
            )
        self.start_button.setEnabled(False)
        self._set_status("Starting…", "#e0a800")

        self._worker = HotspotWorker(
            self._controller, "start", profile,
            self._config.settings.preferred_uplink,
        )
        self._worker.finished_result.connect(self._on_start_finished)
        self._worker.start()

    def _on_start_finished(self, result: HotspotResult) -> None:
        if result.ok:
            self._set_status("● Active", "#51cf66")
            self.stop_button.setEnabled(True)
            profile = self._config.get_profile(self.profile_combo.currentText())
            if profile:
                self._update_qr(profile)
            self.tray.showMessage("WiFi Extender", result.message,
                                  QSystemTrayIcon.MessageIcon.Information, 4000)
        else:
            self.start_button.setEnabled(True)
            self._set_status("● Failed", "#ff6b6b")
            QMessageBox.critical(self, "Could not start hotspot", result.message)
            if result.capability:
                logger.warning("Capability limitation: %s", result.capability.detail)
        logger.info("Start result: ok=%s | %s", result.ok, result.message)

    def _stop_hotspot(self) -> None:
        if self._worker and self._worker.isRunning():
            return
        self.stop_button.setEnabled(False)
        self._set_status("Stopping…", "#e0a800")
        self._worker = HotspotWorker(self._controller, "stop")
        self._worker.finished_result.connect(self._on_stop_finished)
        self._worker.start()

    def _on_stop_finished(self, result: HotspotResult) -> None:
        self.start_button.setEnabled(True)
        self._set_status("● Idle", "#b0b0b0")
        self.qr_label.setText("Start the hotspot to see its QR code")
        self.qr_label.setPixmap(QPixmap())
        self.qr_caption.setText("")
        logger.info("Stop result: %s", result.message)

    def _set_status(self, text: str, color: str) -> None:
        self.status_dot.setText(text)
        self.status_dot.setStyleSheet(f"color: {color};")

    def _update_qr(self, profile: HotspotProfile) -> None:
        try:
            pixmap = qr_pixmap(profile).scaled(
                180, 180, Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self.qr_label.setPixmap(pixmap)
            self.qr_caption.setText(f"SSID: {profile.ssid}")
        except Exception as exc:  # noqa: BLE001
            logger.debug("QR render failed: %s", exc)
            self.qr_label.setText("QR unavailable")

    # ------------------------------------------------------------------ #
    # Monitoring updates (GUI thread via queued signal)
    # ------------------------------------------------------------------ #
    def _on_sample(self, sample: MonitorSample) -> None:
        self._down_history.append(sample.download_mbps)
        self._up_history.append(sample.upload_mbps)
        self._down_curve.setData(
            list(range(-self._graph_len + 1, 1)), list(self._down_history)
        )
        self._up_curve.setData(
            list(range(-self._graph_len + 1, 1)), list(self._up_history)
        )

        self.stat_labels["download"].setText(f"{sample.download_mbps:.2f} Mbps")
        self.stat_labels["upload"].setText(f"{sample.upload_mbps:.2f} Mbps")
        self.stat_labels["clients"].setText(str(len(sample.clients)))
        self.stat_labels["signal"].setText(
            f"{sample.signal} %" if sample.signal else "-- %"
        )
        internet = "Online" if sample.internet_up else "Offline"
        self.stat_labels["internet"].setText(internet)
        self.stat_labels["internet"].setStyleSheet(
            "font-size: 18px; color: %s;"
            % ("#51cf66" if sample.internet_up else "#ff6b6b")
        )
        self.stat_labels["latency"].setText(
            f"{sample.latency_ms:.0f} ms" if sample.latency_ms >= 0 else "-- ms"
        )
        self._update_devices_table(sample)

    def _update_devices_table(self, sample: MonitorSample) -> None:
        self.devices_table.setRowCount(len(sample.clients))
        for row, client in enumerate(sample.clients):
            self.devices_table.setItem(
                row, 0, QTableWidgetItem(client.hostname or "unknown")
            )
            self.devices_table.setItem(row, 1, QTableWidgetItem(client.mac))
            self.devices_table.setItem(row, 2, QTableWidgetItem(client.ip or "—"))

    # ------------------------------------------------------------------ #
    # System report
    # ------------------------------------------------------------------ #
    def _rescan(self) -> None:
        self._report = self._nm.build_report()
        self._refresh_report_view()

    def _refresh_report_view(self) -> None:
        r = self._report
        lines = [
            f"Platform          : {r.platform}",
            f"Administrator/root : {'yes' if r.is_admin else 'NO (elevation advised)'}",
            "",
            "Wi-Fi adapters:",
        ]
        for a in r.wifi_adapters:
            lines.append(f"  • {a.name:<18} up={a.is_up} ip={a.ipv4 or '-'} "
                         f"mac={a.mac or '-'}")
        if not r.wifi_adapters:
            lines.append("  (none detected)")
        lines.append("")
        lines.append("Ethernet adapters:")
        for a in r.ethernet_adapters:
            lines.append(f"  • {a.name:<18} up={a.is_up} ip={a.ipv4 or '-'}")
        if not r.ethernet_adapters:
            lines.append("  (none detected)")
        lines.append("")
        conn = r.wifi_connection
        lines.append(
            f"Uplink Wi-Fi      : "
            + (f"connected to '{conn.ssid}' ({conn.signal}%)"
               if conn.connected else "not connected")
        )
        lines.append("")
        lines.append("Capabilities:")
        for cap in r.capabilities:
            mark = "OK " if cap.supported else "N/A"
            lines.append(f"  [{mark}] {cap.name}: {cap.detail}")
        self.report_view.setPlainText("\n".join(lines))

    # ------------------------------------------------------------------ #
    # Settings
    # ------------------------------------------------------------------ #
    def _open_settings(self) -> None:
        dialog = SettingsDialog(self._config, self._report, self)
        if dialog.exec():
            # Refresh profile selector and monitor host after edits.
            self.profile_combo.blockSignals(True)
            self.profile_combo.clear()
            self.profile_combo.addItems(self._config.profile_names())
            self.profile_combo.setCurrentText(self._config.settings.active_profile)
            self.profile_combo.blockSignals(False)
            self._monitor.set_ping_host(self._config.settings.ping_host)

    # ------------------------------------------------------------------ #
    # Tray / window lifecycle
    # ------------------------------------------------------------------ #
    def _on_tray_activated(self, reason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self._toggle_visibility()

    def _toggle_visibility(self) -> None:
        if self.isVisible():
            self.hide()
        else:
            self.showNormal()
            self.activateWindow()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt override
        """Minimise to tray instead of quitting, if configured."""
        if self._config.settings.minimize_to_tray and self.tray.isVisible():
            event.ignore()
            self.hide()
            self.tray.showMessage(
                "WiFi Extender", "Still running in the tray.",
                QSystemTrayIcon.MessageIcon.Information, 2500,
            )
        else:
            self._shutdown()
            event.accept()

    def _quit(self) -> None:
        self._shutdown()
        QApplication.instance().quit()

    def _shutdown(self) -> None:
        """Stop monitoring and tear the hotspot down cleanly on exit."""
        logger.info("Shutting down…")
        try:
            self._monitor.stop()
        except Exception:  # noqa: BLE001
            pass
        if self._controller.active:
            try:
                self._controller.stop()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Cleanup on exit failed: %s", exc)


# --------------------------------------------------------------------------- #
# Auto-start on boot helpers
# --------------------------------------------------------------------------- #

def _apply_autostart(enable: bool) -> None:
    """Register or unregister the app to launch at OS login.

    * Windows: HKCU ``Run`` registry value.
    * Linux:   a ``.desktop`` file in ``~/.config/autostart``.
    * macOS:   a LaunchAgent plist in ``~/Library/LaunchAgents``.

    Failures are logged, not raised — autostart is a convenience, not core.
    """
    system = current_platform()
    entry = f'"{sys.executable}" "{_main_script_path()}"'
    try:
        if system == "windows":
            _apply_autostart_windows(enable, entry)
        elif system == "linux":
            _apply_autostart_linux(enable, entry)
        elif system == "macos":
            _apply_autostart_macos(enable)
        logger.info("Autostart %s", "enabled" if enable else "disabled")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not update autostart: %s", exc)


def _main_script_path() -> str:
    from pathlib import Path

    return str(Path(__file__).resolve().parent / "main.py")


def _apply_autostart_windows(enable: bool, entry: str) -> None:
    import winreg  # type: ignore

    key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE
    ) as key:
        if enable:
            winreg.SetValueEx(key, "WiFiExtender", 0, winreg.REG_SZ, entry)
        else:
            try:
                winreg.DeleteValue(key, "WiFiExtender")
            except FileNotFoundError:
                pass


def _apply_autostart_linux(enable: bool, entry: str) -> None:
    from pathlib import Path

    autostart_dir = Path.home() / ".config" / "autostart"
    desktop = autostart_dir / "wifi-extender.desktop"
    if enable:
        autostart_dir.mkdir(parents=True, exist_ok=True)
        desktop.write_text(
            "[Desktop Entry]\nType=Application\nName=WiFi Extender\n"
            f"Exec={entry}\nX-GNOME-Autostart-enabled=true\n",
            encoding="utf-8",
        )
    elif desktop.exists():
        desktop.unlink()


def _apply_autostart_macos(enable: bool) -> None:
    from pathlib import Path

    plist_dir = Path.home() / "Library" / "LaunchAgents"
    plist = plist_dir / "com.wifiextender.app.plist"
    if enable:
        plist_dir.mkdir(parents=True, exist_ok=True)
        plist.write_text(
            "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"
            "<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" "
            "\"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n"
            "<plist version=\"1.0\"><dict>\n"
            "  <key>Label</key><string>com.wifiextender.app</string>\n"
            "  <key>ProgramArguments</key><array>\n"
            f"    <string>{sys.executable}</string>\n"
            f"    <string>{_main_script_path()}</string>\n"
            "  </array>\n  <key>RunAtLoad</key><true/>\n"
            "</dict></plist>\n",
            encoding="utf-8",
        )
    elif plist.exists():
        plist.unlink()


# --------------------------------------------------------------------------- #
# Entry point used by main.py
# --------------------------------------------------------------------------- #

def run_gui(config: ConfigManager) -> int:
    """Create the QApplication, show the main window and run the event loop.

    Returns the process exit code.
    """
    app = QApplication(sys.argv)
    app.setApplicationName("WiFi Extender")
    app.setApplicationDisplayName("WiFi Extender")
    app.setQuitOnLastWindowClosed(False)  # keep running in tray
    app.setStyleSheet(DARK_STYLESHEET)

    # A crisp default font.
    font = QFont("Segoe UI" if platform.system() == "Windows" else "Sans Serif", 10)
    app.setFont(font)

    window = MainWindow(config)
    window.show()
    return app.exec()
