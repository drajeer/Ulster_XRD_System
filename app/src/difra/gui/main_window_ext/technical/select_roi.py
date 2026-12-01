"""Settings → Select ROI: 2 cm or 17 cm, then a 1 s frame to drag on."""

import logging
import threading
import time

from difra.gui.qt_compat import QObject, Qt, pyqtSignal
from difra.gui.qt_compat import (
    QButtonGroup,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
)

logger = logging.getLogger(__name__)

TITLE = "Select ROI"
ACQUIRE_S = 1.0


class _Stopped(Exception):
    pass


class _GuiInvoker(QObject):
    call = pyqtSignal(object)

    def __init__(self):
        super().__init__()
        self.call.connect(self._run)

    def _run(self, job):
        job()


class StepWindow(QDialog):
    """Stays open for the whole run: current step, a log, and Stop."""

    def __init__(self, owner, title):
        super().__init__(owner)
        self._owner = owner
        self.stopped = False
        self._allow_close = False
        self._last = ""
        self.setWindowTitle(title)
        self.setWindowFlags(self.windowFlags() | Qt.Tool)
        self.setModal(False)
        self.resize(460, 320)
        layout = QVBoxLayout(self)
        self.phase = QLabel("Starting…")
        self.phase.setStyleSheet("font-weight: bold; font-size: 14px;")
        self.phase.setWordWrap(True)
        layout.addWidget(self.phase)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        layout.addWidget(self.log, 1)
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.clicked.connect(self.request_stop)
        layout.addWidget(self.stop_btn)

    def set_text(self, text):
        text = str(text).strip()
        if not text or self.stopped:
            return
        self.phase.setText(text)
        if text != self._last:
            self.log.appendPlainText(text)
            self._last = text

    def request_stop(self):
        if self.stopped:
            return
        self.stopped = True
        self._owner._distance_move_stop = True
        panel = getattr(self._owner, "transmission_map_window", None)
        if panel is not None:
            panel._abort = True
        self.phase.setText("Stopping…")
        self.log.appendPlainText("Stopping…")
        self.stop_btn.setEnabled(False)

    def finish(self):
        self._allow_close = True
        self.close()

    def closeEvent(self, event):
        if not self._allow_close:
            self.request_stop()
        event.accept()


def ask_distance(owner):
    """2 cm or 17 cm. None if cancelled."""
    from difra.gui.main_window_ext.technical.distance_settings import nearest_distance

    dialog = QDialog(owner)
    dialog.setWindowTitle(TITLE)
    layout = QVBoxLayout(dialog)
    layout.addWidget(QLabel("Which distance is this ROI for?"))
    group = QButtonGroup(dialog)
    radios = {}
    current = nearest_distance(getattr(owner, "working_distance_cm", None))
    for cm in (2.0, 17.0):
        radio = QRadioButton("%g cm" % cm, dialog)
        group.addButton(radio)
        layout.addWidget(radio)
        radios[cm] = radio
    radios[current if current in radios else 2.0].setChecked(True)
    buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    if dialog.exec_() != QDialog.Accepted:
        return None
    return 17.0 if radios[17.0].isChecked() else 2.0


class SelectRoi:
    def __init__(self, owner):
        self.owner = owner
        self._invoker = _GuiInvoker()
        self.thread = None
        self.cm = 2.0
        self.progress = None

    def gui(self, fn):
        if threading.current_thread() is threading.main_thread():
            return fn()
        box = {}
        done = threading.Event()

        def job():
            try:
                box["value"] = fn()
            except BaseException as exc:
                box["error"] = exc
            finally:
                done.set()

        self._invoker.call.emit(job)
        done.wait()
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def confirm(self, text):
        answer = self.gui(
            lambda: QMessageBox.question(
                self.owner,
                TITLE,
                text,
                QMessageBox.Ok | QMessageBox.Cancel,
                QMessageBox.Ok,
            )
        )
        if answer != QMessageBox.Ok:
            raise _Stopped()

    def status(self, text):
        panel = getattr(self.owner, "transmission_map_window", None)
        if panel is not None:
            panel._set_status(text)
        win = self.progress
        if win is not None:
            self.gui(lambda: win.set_text(text))

    def stopped(self):
        win = self.progress
        return bool(win is not None and win.stopped)

    def check_stop(self):
        if self.stopped():
            raise _Stopped()

    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def start(self):
        if self.running():
            QMessageBox.information(self.owner, TITLE, "Select ROI is already running.")
            return
        panel = getattr(self.owner, "transmission_map_window", None)
        view = getattr(self.owner, "detector_view", None)
        if panel is None or view is None or not hasattr(view, "start_roi_select"):
            QMessageBox.warning(self.owner, TITLE, "The detector view is not available.")
            return
        if panel._busy or panel._rotation_running() or getattr(panel, "_scan_disk_running", False):
            QMessageBox.warning(
                self.owner,
                TITLE,
                "Wait for the current map, Find sides, rotation or Scan Disk to finish.",
            )
            return
        if not getattr(self.owner, "hardware_initialized", False):
            QMessageBox.warning(self.owner, TITLE, "Initialize hardware first.")
            return
        cm = ask_distance(self.owner)
        if cm is None:
            return
        self.cm = cm
        self.thread = threading.Thread(target=self._run, name="select-roi", daemon=True)
        self.thread.start()

    def _open_progress(self):
        def open_it():
            win = StepWindow(self.owner, TITLE)
            win.show()
            win.raise_()
            win.activateWindow()
            return win

        self.progress = self.gui(open_it)

    def _close_progress(self):
        win = self.progress
        self.progress = None
        if win is not None:
            self.gui(win.finish)

    def _run(self):
        panel = self.owner.transmission_map_window
        self.gui(lambda: setattr(panel, "_busy", True))
        panel._abort = False
        self.owner._distance_move_stop = False
        try:
            self._open_progress()
            self._steps(panel)
        except _Stopped:
            panel._set_status("Select ROI stopped")
        except RuntimeError as exc:
            if str(exc).strip().lower() == "stopped":
                panel._set_status("Select ROI stopped")
            else:
                logger.warning("Select ROI failed", exc_info=True)
                message = str(exc)
                self.gui(lambda: QMessageBox.warning(self.owner, TITLE, message))
                panel._set_status("Select ROI failed: %s" % message)
        except Exception as exc:
            logger.warning("Select ROI failed", exc_info=True)
            message = str(exc)
            self.gui(lambda: QMessageBox.warning(self.owner, TITLE, message))
            panel._set_status("Select ROI failed: %s" % message)
        finally:
            self._close_progress()
            self.gui(lambda: setattr(panel, "_busy", False))

    def _steps(self, panel):
        cm = float(self.cm)
        setter = getattr(self.owner, "set_working_distance", None)
        if not callable(setter):
            raise RuntimeError("The %g cm button is not available in this window." % cm)
        original = panel._set_status

        def wrapped(text):
            original(text)
            win = self.progress
            if win is not None:
                self.gui(lambda: win.set_text(text))

        panel._set_status = wrapped
        try:
            self.status("Moving to %g cm" % cm)
            self.gui(lambda: setter(cm))
            self.check_stop()
            wait_for_distance_move(self.owner, stop=self.stopped)
            self.check_stop()
            self.status("%g cm move finished" % cm)
            self._beamstop_in(panel)
            self.check_stop()
            self.status("Opening shutter")
            self._open_shutter()
            self.check_stop()
            self._acquire_and_select(panel, cm)
        finally:
            panel._set_status = original

    def _open_shutter(self):
        """Open the X-ray shutter if it is closed. Ask only when the controller is not connected."""

        def open_it():
            btn = getattr(self.owner, "shutter_btn", None)
            ctrl = getattr(self.owner, "isg250", None)
            if btn is not None and btn.isChecked():
                return "open"
            if ctrl is None or not getattr(ctrl, "connected", False):
                return "manual"
            ctrl.set_shutter(True)
            if btn is not None:
                btn.blockSignals(True)
                btn.setChecked(True)
                btn.blockSignals(False)
            refresh = getattr(self.owner, "_refresh_shutter_button_style", None)
            if callable(refresh):
                refresh()
            return "opened"

        state = self.gui(open_it)
        if state == "manual":
            self.confirm(
                "Open the X-ray shutter if it is not already open.\n\n"
                "Press OK once the shutter is open."
            )
        elif state == "opened":
            self.status("Shutter open")
        else:
            self.status("Shutter already open")

    def _beamstop_in(self, panel):
        from difra.gui.main_window_ext.technical.map_stage import BEAMSTOP_IN_DEG, BEAMSTOP_SETTLE_S, beamstop_move

        view = self.owner.detector_view

        def read_angle():
            try:
                return int(view.beamstop_angle.value())
            except Exception:
                return int(BEAMSTOP_IN_DEG)

        angle = self.gui(read_angle)
        self.status("Beamstop in (%d°)" % angle)
        moved = beamstop_move(angle, settle_s=0)
        end = time.time() + float(BEAMSTOP_SETTLE_S)
        while time.time() < end:
            self.check_stop()
            time.sleep(0.1)

        def show():
            view._beamstop_in_angle = int(moved)
            view._set_beamstop_checked(True)
            view.beamstop_label.setText("IN %d°" % int(moved))

        self.gui(show)
        self.status("Beamstop in (%d°)" % int(moved))

    def _acquire_and_select(self, panel, cm):
        from difra.gui.main_window_ext.technical.map_stage import (
            _combine_chips,
            _frame_split,
            grab_chips,
        )

        frames, frame_s = _frame_split(self.owner, ACQUIRE_S)
        total_s = frames * frame_s
        view = self.owner.detector_view
        show_detector = getattr(self.owner, "show_left_detector", None)

        def prepare():
            if callable(show_detector):
                show_detector()
            view.set_live(False)
            view._acquiring = True

        self.status("Acquiring %.0f s" % total_s)
        self.gui(prepare)

        def on_progress(done, total, per, remaining):
            self.status("Acquiring  %.0f s left" % max(float(remaining), 0.0))

        try:
            primary, secondary = grab_chips(
                self.owner, frame_s, frames, on_progress=on_progress, stop=self.stopped
            )
        finally:
            view._acquiring = False
        self.check_stop()
        combined = _combine_chips(primary, secondary)

        def show():
            if callable(show_detector):
                show_detector()
            view.set_live(False)
            view.show_frame(combined, "%g cm  %.0f s" % (cm, total_s), exposure=total_s)
            view.start_roi_select()
            view.note.setText(
                "Drag a square for the %g cm ROI. It is saved for that distance when you release." % cm
            )

        self.gui(show)
        self.status("Drag the %g cm ROI" % cm)


def wait_for_distance_move(owner, timeout_s=180.0, stop=None):
    """Block until the He-tube move started by the 2 cm / 17 cm button has finished.

    Marlin answers G1 as soon as the move is queued. The move thread now waits for
    M400, so this returns only when the stage has stopped. stop() aborts it.
    """
    deadline = time.time() + float(timeout_s)
    while True:
        if callable(stop) and stop():
            owner._distance_move_stop = True
        pending = bool(getattr(owner, "_he_tube_distance_pending", False))
        thread = getattr(owner, "_he_tube_distance_thread", None)
        alive = thread is not None and thread.is_alive()
        if not pending and not alive:
            break
        if time.time() > deadline:
            raise RuntimeError("The distance move did not finish.")
        if thread is not None:
            thread.join(0.2)
        else:
            time.sleep(0.05)
    err = getattr(owner, "_he_tube_distance_error", None)
    if err is not None:
        if str(err).strip().lower() == "stopped":
            raise _Stopped()
        raise RuntimeError("He tube move failed: %s" % err)
    note = getattr(owner, "_he_tube_distance_note", None)
    thread = getattr(owner, "_he_tube_distance_thread", None)
    if note and thread is None:
        raise RuntimeError(note)


def start_select_roi(owner):
    tool = getattr(owner, "_select_roi", None)
    if tool is None:
        tool = SelectRoi(owner)
        owner._select_roi = tool
    tool.start()
