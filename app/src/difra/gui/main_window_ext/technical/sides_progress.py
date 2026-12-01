"""Small window that narrates Find sides while it runs, then shows the size found."""

import time

from PyQt5.QtWidgets import QPlainTextEdit

from difra.gui.qt_compat import Qt
from difra.gui.qt_compat import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout


class SidesProgressDialog(QDialog):
    def __init__(self, on_stop, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Find sides")
        self.setWindowFlags(self.windowFlags() | Qt.Tool)
        self.setModal(False)
        self.resize(460, 380)
        self._on_stop = on_stop
        self._started = time.time()

        layout = QVBoxLayout(self)
        self.phase = QLabel("Starting…")
        self.phase.setStyleSheet("font-weight: bold; font-size: 14px;")
        self.phase.setWordWrap(True)
        layout.addWidget(self.phase)
        self.detail = QLabel("")
        self.detail.setWordWrap(True)
        layout.addWidget(self.detail)
        self.edges = QLabel("Left —   Right —   Bottom —   Top —")
        layout.addWidget(self.edges)

        self.result = QLabel("")
        self.result.setStyleSheet("font-size: 14px;")
        self.result.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.result.hide()
        layout.addWidget(self.result)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(500)
        layout.addWidget(self.log, 1)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.clicked.connect(self._stop)
        self.close_btn = QPushButton("Close")
        self.close_btn.clicked.connect(self.close)
        buttons.addWidget(self.stop_btn)
        buttons.addWidget(self.close_btn)
        layout.addLayout(buttons)
        self._edges = {}

    def restart(self):
        self._started = time.time()
        self._edges = {}
        self.phase.setText("Starting…")
        self.phase.setStyleSheet("font-weight: bold; font-size: 14px;")
        self.detail.setText("")
        self.edges.setText("Left —   Right —   Bottom —   Top —")
        self.result.hide()
        self.log.clear()
        self.stop_btn.setEnabled(True)

    def _stop(self):
        self.stop_btn.setEnabled(False)
        self._on_stop()

    def apply(self, event):
        """Apply one event from the worker: (kind, payload)."""
        kind, payload = event
        stamp = "%5.1f s" % (time.time() - self._started)
        if kind == "phase":
            self.phase.setText(payload)
            self.log.appendPlainText("%s  %s" % (stamp, payload))
        elif kind == "step":
            self.detail.setText(payload)
            self.log.appendPlainText("%s    %s" % (stamp, payload))
        elif kind == "edge":
            name, value = payload
            self._edges[name] = value
            self.edges.setText(
                "   ".join(
                    "%s %s" % (label, ("%.3f" % self._edges[label]) if label in self._edges else "—")
                    for label in ("Left", "Right", "Bottom", "Top")
                )
            )
            self.log.appendPlainText("%s  %s edge at %.3f mm" % (stamp, name, value))
        elif kind == "done":
            self.phase.setText("Sides found")
            self.phase.setStyleSheet("font-weight: bold; font-size: 14px; color: #2e7d32;")
            self.result.setText(payload)
            self.result.show()
            self.detail.setText("")
            self.stop_btn.setEnabled(False)
            self.log.appendPlainText("%s  Done" % stamp)
        elif kind == "failed":
            self.phase.setText("Find sides failed")
            self.phase.setStyleSheet("font-weight: bold; font-size: 14px; color: #c62828;")
            self.detail.setText(payload)
            self.stop_btn.setEnabled(False)
            self.log.appendPlainText("%s  Failed: %s" % (stamp, payload))
        bar = self.log.verticalScrollBar()
        bar.setValue(bar.maximum())
