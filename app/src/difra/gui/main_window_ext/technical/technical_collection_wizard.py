"""Guided Dark, Empty, Background, and AgBh collection after a new container."""

import logging

from difra.gui.qt_compat import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

logger = logging.getLogger(__name__)

COLLECTION_STEPS = (
    (
        "DARK",
        "Dark",
        "Close the X-ray shutter before this measurement.\n"
        "No beam should reach the detectors. Both detectors are recorded together.",
    ),
    (
        "EMPTY",
        "Empty",
        "Open the beam with nothing in it: no sample and no sample holder.",
    ),
    (
        "BACKGROUND",
        "Background",
        "Put the empty sample holder in the beam.",
    ),
    (
        "AGBH",
        "AgBh",
        "Put the silver behenate (AgBh) calibrant in the beam.",
    ),
)

_DEFAULT_SECONDS = {
    "DARK": 60.0,
    "EMPTY": 60.0,
    "BACKGROUND": 60.0,
    "AGBH": 60.0,
}


def technical_measurement_seconds(config, technical_type: str) -> float:
    """Exposure time for one technical type, from the active setup JSON."""
    key = str(technical_type or "").strip().upper()
    fallback = float(_DEFAULT_SECONDS.get(key, 60.0))
    block = {}
    if isinstance(config, dict):
        raw = config.get("technical_measurement_seconds")
        if isinstance(raw, dict):
            block = raw
    if key not in block:
        return fallback
    try:
        seconds = float(block[key])
    except (TypeError, ValueError):
        return fallback
    if seconds <= 0:
        return fallback
    return seconds


class _CollectionStepDialog(QDialog):
    def __init__(self, owner, step_index: int, technical_type: str, title: str, instructions: str, seconds: float, step_count: int = len(COLLECTION_STEPS)):
        super().__init__(owner)
        self._owner = owner
        self._technical_type = technical_type
        self._seconds = float(seconds)
        self._running = False
        self._succeeded = False

        self.setWindowTitle(f"Technical measurement {step_index} of {step_count} — {title}")
        self.setModal(True)
        self.setMinimumWidth(460)

        layout = QVBoxLayout(self)
        heading = QLabel(f"{step_index}. {title}")
        heading.setStyleSheet("font-size: 16px; font-weight: 600;")
        layout.addWidget(heading)

        body = QLabel(instructions)
        body.setWordWrap(True)
        layout.addWidget(body)

        timing = QLabel(f"Exposure time: {self._seconds:g} seconds. Both detectors are captured together.")
        timing.setWordWrap(True)
        layout.addWidget(timing)

        self._status = QLabel("Set up the instrument, then start the measurement.")
        self._status.setWordWrap(True)
        layout.addWidget(self._status)

        buttons = QHBoxLayout()
        self._start_btn = QPushButton("Start measurement")
        self._start_btn.clicked.connect(self._start)
        self._stop_btn = QPushButton("Stop sequence")
        self._stop_btn.clicked.connect(self.reject)
        buttons.addWidget(self._start_btn)
        buttons.addWidget(self._stop_btn)
        layout.addLayout(buttons)

    def closeEvent(self, event):
        if self._running:
            event.ignore()
            return
        super().closeEvent(event)

    def _start(self):
        if self._running:
            return
        self._running = True
        self._start_btn.setEnabled(False)
        self._stop_btn.setEnabled(False)
        self._status.setText("Measuring. Keep this setup still until the exposure finishes.")
        try:
            import time

            self._owner._aux_start = time.time()
            self._owner._aux_spinner_state = 0
            if getattr(self._owner, "_aux_status", None) is not None:
                self._owner._aux_status.setText("0 s")
            if getattr(self._owner, "_aux_timer", None) is not None:
                self._owner._aux_timer.start()
            self._owner._log_technical_event(
                f"Starting guided {self._technical_type} measurement ({self._seconds:g} s)"
            )
            self._owner._start_capture(
                self._technical_type,
                integration_time_s=self._seconds,
                frames=1,
                on_finished=self._on_finished,
            )
        except Exception as exc:
            logger.error(
                "Guided %s measurement failed to start: %s",
                self._technical_type,
                exc,
                exc_info=True,
            )
            timer = getattr(self._owner, "_aux_timer", None)
            if timer is not None:
                timer.stop()
            self._running = False
            self._start_btn.setEnabled(True)
            self._stop_btn.setEnabled(True)
            self._status.setText(f"Could not start the measurement: {exc}")

    def _on_finished(self, success: bool):
        self._running = False
        if success:
            self._succeeded = True
            self.accept()
            return
        self._start_btn.setEnabled(True)
        self._stop_btn.setEnabled(True)
        self._status.setText(
            "This measurement did not complete. Leave the setup as it is and start it again."
        )


def run_technical_collection_wizard(owner) -> None:
    """Walk the operator through the measurements required before lock (AgBh only when AgBh_only)."""
    from difra.gui.main_window_ext.technical.distance_settings import agbh_only

    config = getattr(owner, "config", None)
    if agbh_only(config):
        steps = [step for step in COLLECTION_STEPS if step[0] == "AGBH"]
        stored = "AgBh is"
    else:
        steps = list(COLLECTION_STEPS)
        stored = "Dark, Empty, Background, and AgBh are"
    for index, (technical_type, title, instructions) in enumerate(steps, start=1):
        seconds = technical_measurement_seconds(config, technical_type)
        if technical_type == "DARK":
            QMessageBox.warning(
                owner,
                "Close the shutter",
                "Close the X-ray shutter before the dark measurement.\n\n"
                "No beam should reach the detectors.",
            )
        dialog = _CollectionStepDialog(
            owner,
            index,
            technical_type,
            title,
            instructions,
            seconds,
            step_count=len(steps),
        )
        if dialog.exec_() != QDialog.Accepted or not dialog._succeeded:
            if hasattr(owner, "_log_technical_event"):
                owner._log_technical_event(
                    f"Guided technical collection stopped at {technical_type}"
                )
            QMessageBox.information(
                owner,
                "Technical measurements",
                "The remaining measurements were not collected.\n"
                "The container is still open. Create Container again only if you want a new empty container.",
            )
            return
        if hasattr(owner, "_log_technical_event"):
            owner._log_technical_event(f"Guided {technical_type} measurement stored")
        if technical_type == "AGBH":
            from difra.gui.main_window_ext.technical.agbh_20mm_poni import (
                build_agbh_poni_after_capture,
            )

            if build_agbh_poni_after_capture(owner):
                locked = False
                lock = getattr(owner, "lock_active_technical_container", None)
                if callable(lock):
                    try:
                        locked = bool(lock())
                    except Exception as exc:
                        logger.error("Automatic container lock failed: %s", exc, exc_info=True)
                        locked = False
                if locked:
                    QMessageBox.information(
                        owner,
                        "Technical measurements",
                        f"{stored} stored.\n"
                        "PRIMARY and SECONDARY PONI files were made from the 20 mm AgBh frame.\n"
                        "The container is locked.",
                    )
                else:
                    QMessageBox.warning(
                        owner,
                        "Technical measurements",
                        f"{stored} stored, and the PONI files were made.\n"
                        "The container was not locked. Use Lock Container.",
                    )
                return

    QMessageBox.information(
        owner,
        "Technical measurements",
        f"{stored} stored on this container.\n"
        "Set the detector distances and AgBh PONI before locking.",
    )
