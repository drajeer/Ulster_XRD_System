"""Modal checklist for Diffra hardware startup connection checks."""

from __future__ import annotations

from PyQt5.QtCore import QObject, Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)


# (key, display title)
STARTUP_STEPS = (
    ("xy_stage", "XY sample stage"),
    ("detectors", "Detectors"),
    ("beamstop", "Beamstop (COM6)"),
    ("rotation", "Rotation (COM12)"),
    ("he_home", "Homing He Tube"),
    ("rot_home", "Rotation home, then AgBh"),
    ("isg250", "ISG250 X-ray / shutter"),
)


_STATUS_STYLE = {
    "pending": ("…", "#666666"),
    "ok": ("OK", "#1b7a1b"),
    "fail": ("FAILED", "#b00020"),
    "skip": ("SKIPPED", "#666666"),
}


class StartupStatusBridge(QObject):
    """Thread-safe GUI updates (workers must not touch widgets directly)."""

    report = pyqtSignal(str, bool, str)  # key, ok, detail
    progress = pyqtSignal(str, str)  # key, message
    activity = pyqtSignal(str)  # headline activity line


class StartupConnectionDialog(QDialog):
    """Big bold per-check status; Continue / Stop when something fails."""

    continue_requested = pyqtSignal()
    stop_requested = pyqtSignal()
    acknowledged = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Hardware startup")
        self.setModal(True)
        self.setMinimumWidth(560)
        self.setWindowFlags(
            self.windowFlags()
            | Qt.WindowStaysOnTopHint
            | Qt.CustomizeWindowHint
            | Qt.WindowTitleHint
        )
        self._rows = {}
        self._results = {}
        self.bridge = StartupStatusBridge(self)
        self.bridge.report.connect(self._on_bridge_report)
        self.bridge.progress.connect(self.set_progress)
        self.bridge.activity.connect(self.set_activity)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(14)

        self.headline = QLabel("Connecting…")
        self.headline.setAlignment(Qt.AlignCenter)
        self.headline.setStyleSheet(
            "font-size: 28px; font-weight: 800; color: #222; padding: 6px 0;"
        )
        root.addWidget(self.headline)

        self.subhead = QLabel("Waiting for each connection check to finish.")
        self.subhead.setAlignment(Qt.AlignCenter)
        self.subhead.setWordWrap(True)
        self.subhead.setStyleSheet("font-size: 13px; color: #555;")
        root.addWidget(self.subhead)

        self.activity = QLabel("")
        self.activity.setAlignment(Qt.AlignCenter)
        self.activity.setWordWrap(True)
        self.activity.setStyleSheet(
            "font-size: 15px; font-weight: 700; color: #0d47a1; padding: 4px 8px;"
        )
        self.activity.hide()
        root.addWidget(self.activity)

        for key, title in STARTUP_STEPS:
            row = QWidget()
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(4, 6, 4, 6)
            name = QLabel(title)
            name.setStyleSheet("font-size: 18px; font-weight: 700;")
            name.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
            status = QLabel("…")
            status.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            status.setMinimumWidth(120)
            status.setStyleSheet(
                "font-size: 22px; font-weight: 900; color: #666666;"
            )
            detail = QLabel("")
            detail.setStyleSheet("font-size: 12px; color: #555;")
            detail.setWordWrap(True)
            detail.hide()

            col = QVBoxLayout()
            col.setContentsMargins(0, 0, 0, 0)
            col.setSpacing(2)
            top = QHBoxLayout()
            top.addWidget(name)
            top.addWidget(status)
            col.addLayout(top)
            col.addWidget(detail)
            row_layout.addLayout(col)

            root.addWidget(row)
            self._rows[key] = {"status": status, "detail": detail, "name": name}
            self._results[key] = None

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.continue_btn = QPushButton("Continue anyway")
        self.stop_btn = QPushButton("Stop startup")
        self.ok_btn = QPushButton("OK")
        for btn in (self.continue_btn, self.stop_btn, self.ok_btn):
            btn.setMinimumHeight(36)
            btn.setStyleSheet("font-size: 14px; font-weight: 700; padding: 6px 16px;")
            btn.hide()
            btn_row.addWidget(btn)
        root.addLayout(btn_row)

        self.continue_btn.clicked.connect(self._on_continue)
        self.stop_btn.clicked.connect(self._on_stop)
        self.ok_btn.clicked.connect(self._on_ok)
        self._decision_emitted = False
        self._finish_hook = None

    def set_finish_hook(self, callback):
        """Called on the GUI thread when every expected row has settled."""
        self._finish_hook = callback

    def _on_bridge_report(self, key, ok, detail):
        if ok:
            self.set_ok(key, detail)
        else:
            self.set_fail(key, detail)
        hook = self._finish_hook
        if callable(hook):
            hook()

    def set_pending(self, key, detail=""):
        self._set(key, "pending", detail)

    def set_ok(self, key, detail=""):
        self._set(key, "ok", detail)

    def set_fail(self, key, detail=""):
        self._set(key, "fail", detail)

    def set_skipped(self, key, detail="disabled"):
        self._set(key, "skip", detail)

    def set_progress(self, key, message):
        """Live detail under a still-pending row (safe via bridge.progress)."""
        row = self._rows.get(key)
        if row is None:
            return
        if self._results.get(key) not in (None, "pending"):
            return
        self._results[key] = "pending"
        row["status"].setText("…")
        row["status"].setStyleSheet(
            "font-size: 22px; font-weight: 900; color: #666666;"
        )
        text = str(message or "").strip()
        if text:
            row["detail"].setText(text)
            row["detail"].show()
        self.set_activity(text)

    def set_activity(self, message):
        text = str(message or "").strip()
        if not text:
            self.activity.hide()
            self.activity.clear()
            return
        self.activity.setText("Now: %s" % text)
        self.activity.show()

    def _set(self, key, state, detail=""):
        row = self._rows.get(key)
        if row is None:
            return
        text, color = _STATUS_STYLE[state]
        row["status"].setText(text)
        row["status"].setStyleSheet(
            "font-size: 22px; font-weight: 900; color: %s;" % color
        )
        if detail:
            row["detail"].setText(str(detail))
            row["detail"].show()
        elif state == "pending":
            pass
        else:
            row["detail"].hide()
            row["detail"].clear()
        self._results[key] = state

    def results(self):
        return dict(self._results)

    def all_required_ok(self, required_keys):
        for key in required_keys:
            state = self._results.get(key)
            if state not in ("ok", "skip"):
                return False
        return True

    def show_running(self):
        self.headline.setText("Connecting…")
        self.headline.setStyleSheet(
            "font-size: 28px; font-weight: 800; color: #222; padding: 6px 0;"
        )
        self.subhead.setText(
            "Waiting for each connection check to finish.\n"
            "Long pauses are He-tube homing, then rotation homing, on COM12."
        )
        self.continue_btn.hide()
        self.ok_btn.hide()
        # Allow abort while a slow check (He home) is running.
        self.stop_btn.show()
        self.stop_btn.setText("Stop startup")
        self.stop_btn.setDefault(False)

    def show_success(self):
        self.headline.setText("STARTUP OK")
        self.headline.setStyleSheet(
            "font-size: 32px; font-weight: 900; color: #1b7a1b; padding: 6px 0;"
        )
        self.subhead.setText("All connection checks succeeded.")
        self.activity.hide()
        self.continue_btn.hide()
        self.stop_btn.hide()
        self.ok_btn.show()
        self.ok_btn.setDefault(True)

    def show_failure(self, failed_names):
        self.headline.setText("STARTUP FAILED")
        self.headline.setStyleSheet(
            "font-size: 32px; font-weight: 900; color: #b00020; padding: 6px 0;"
        )
        names = ", ".join(failed_names) if failed_names else "one or more checks"
        self.subhead.setText(
            "Failed: %s.\nContinue with a partial startup, or stop and deinitialize."
            % names
        )
        self.activity.hide()
        self.ok_btn.hide()
        self.continue_btn.show()
        self.stop_btn.show()
        self.stop_btn.setDefault(True)

    def _on_continue(self):
        if self._decision_emitted:
            return
        self._decision_emitted = True
        self.continue_requested.emit()
        self.accept()

    def _on_stop(self):
        if self._decision_emitted:
            return
        self._decision_emitted = True
        self.stop_requested.emit()
        self.reject()

    def _on_ok(self):
        if self._decision_emitted:
            return
        self._decision_emitted = True
        self.acknowledged.emit()
        self.accept()

    def closeEvent(self, event):
        # X button: Stop if still pending/failed; otherwise just dismiss.
        if getattr(self, "_decision_emitted", False):
            super().closeEvent(event)
            return
        self._decision_emitted = True
        pending = any(v is None or v == "pending" for v in self._results.values())
        failed = any(v == "fail" for v in self._results.values())
        if pending or failed:
            self.stop_requested.emit()
        else:
            self.acknowledged.emit()
        super().closeEvent(event)
