"""Settings action: 17 cm, AgBh at the detector, 30 s frames, ring-gap fit.

Each step waits for OK. A status window stays open, with Stop, for the whole run.
The fitted gap is written to detector_gap_px only after the result dialog is accepted.
"""

import json
import logging
import threading
from pathlib import Path

from difra.gui.qt_compat import QObject, Qt, pyqtSignal
from difra.gui.qt_compat import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QVBoxLayout,
)

logger = logging.getLogger(__name__)

ACQUIRE_S = 30.0
AGBH_INDEX = 2  # disk position A
TITLE = "Find gap and roundness"


class _Stopped(Exception):
    """The user pressed Cancel or Stop."""


class _GuiInvoker(QObject):
    """Runs callables on the GUI thread."""

    call = pyqtSignal(object)

    def __init__(self):
        super().__init__()
        self.call.connect(self._run)

    def _run(self, job):
        job()


class GapRoundness:
    def __init__(self, owner):
        self.owner = owner
        self._invoker = _GuiInvoker()
        self.thread = None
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
        self.check_stop()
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
            QMessageBox.information(self.owner, TITLE, "Find gap and roundness is already running.")
            return
        panel = getattr(self.owner, "transmission_map_window", None)
        if panel is None or not hasattr(panel, "_rotation_home_worker"):
            QMessageBox.warning(self.owner, TITLE, "The detector and rotation controls are not available.")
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
        self.thread = threading.Thread(target=self._run, name="gap-roundness", daemon=True)
        self.thread.start()

    def _open_progress(self):
        from difra.gui.main_window_ext.technical.select_roi import StepWindow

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
            panel._set_status("Find gap and roundness stopped")
        except RuntimeError as exc:
            if str(exc).strip().lower() == "stopped":
                panel._set_status("Find gap and roundness stopped")
            else:
                logger.warning("Find gap and roundness failed", exc_info=True)
                message = str(exc)
                self.gui(lambda: QMessageBox.warning(self.owner, TITLE, message))
                panel._set_status("Find gap and roundness failed: %s" % message)
        except Exception as exc:
            logger.warning("Find gap and roundness failed", exc_info=True)
            message = str(exc)
            self.gui(lambda: QMessageBox.warning(self.owner, TITLE, message))
            panel._set_status("Find gap and roundness failed: %s" % message)
        finally:
            self._close_progress()
            self.gui(lambda: setattr(panel, "_busy", False))

    def _steps(self, panel):
        original = panel._set_status

        def wrapped(text):
            original(text)
            win = self.progress
            if win is not None:
                self.gui(lambda: win.set_text(text))

        panel._set_status = wrapped
        try:
            self._go_to_17cm()
            self._home_and_agbh(panel)
            self.status("Opening shutter")
            self.confirm(
                "Open the X-ray shutter if it is not already open.\n\n"
                "Press OK once the shutter is open."
            )
            primary, secondary, total_s = self._acquire(panel)
            self._fit_and_save(panel, primary, secondary, total_s)
        finally:
            panel._set_status = original

    def _go_to_17cm(self):
        from difra.gui.main_window_ext.technical.distance_settings import nearest_distance
        from difra.gui.main_window_ext.technical.select_roi import wait_for_distance_move

        current = nearest_distance(getattr(self.owner, "working_distance_cm", None))
        if abs(current - 17.0) < 0.01:
            self.status("Already at 17 cm")
            self.confirm("Working distance is already 17 cm.\n\nPress OK to continue.")
            return
        self.status("Moving to 17 cm")
        self.confirm(
            "Switch to 17 cm, the same as pressing the 17 cm button.\n\n"
            "Press OK to switch. The next step waits until that move has finished."
        )
        setter = getattr(self.owner, "set_working_distance", None)
        if not callable(setter):
            raise RuntimeError("The 17 cm button is not available in this window.")
        self.gui(lambda: setter(17.0))
        self.status("Moving to 17 cm")
        wait_for_distance_move(self.owner, stop=self.stopped)
        self.check_stop()
        self.status("17 cm move finished")

    def _home_and_agbh(self, panel):
        self.status("Homing")
        self.confirm(
            "Find rotation home, then turn AgBh (A) to the detector.\n\n"
            "Press OK to start. This uses the camera and can take a few minutes."
        )
        show_camera = getattr(self.owner, "show_left_camera", None)
        if callable(show_camera):
            self.gui(show_camera)
        self.status("Homing")
        if not panel._rotation_home_worker(ask_photos=False):
            self.check_stop()
            raise RuntimeError("Rotation home did not finish. Check the status line, then try again.")
        self.check_stop()
        self.status("Turning AgBh (A) to the detector")
        panel._turn_to_detector(AGBH_INDEX)
        self.check_stop()
        self.status("AgBh (A) is at the detector")

    def _acquire(self, panel):
        from difra.gui.main_window_ext.technical.map_stage import (
            _combine_chips,
            _frame_split,
            grab_chips,
        )

        frames, frame_s = _frame_split(self.owner, ACQUIRE_S)
        total_s = frames * frame_s
        self.status("Acquiring %.0f s" % total_s)
        self.confirm(
            "Acquire PRIMARY and SECONDARY for 30 seconds (%d × %.3g s, summed).\n\n"
            "Press OK to acquire." % (frames, frame_s)
        )
        view = getattr(self.owner, "detector_view", None)
        show_detector = getattr(self.owner, "show_left_detector", None)

        def prepare():
            if callable(show_detector):
                show_detector()
            if view is not None:
                view.set_live(False)
                view._acquiring = True

        self.gui(prepare)
        self.status("Acquiring %.0f s" % total_s)

        def on_progress(done, total, per, remaining):
            self.status("Acquiring  %.0f s left" % max(float(remaining), 0.0))

        try:
            primary, secondary = grab_chips(
                self.owner,
                frame_s,
                frames,
                on_progress=on_progress,
                stop=self.stopped,
            )
        finally:
            if view is not None:
                view._acquiring = False
        self.check_stop()
        if view is not None:
            combined = _combine_chips(primary, secondary)
            self.gui(lambda: view.show_frame(combined, "gap check %.0f s" % total_s, exposure=total_s))
        self.status("Acquired %.0f s" % total_s)
        return primary, secondary, total_s

    def _fit_and_save(self, panel, primary, secondary, total_s):
        from difra.gui.main_window_ext.technical.bad_pixel_mask import (
            combine_gap_px,
            set_combine_gap,
        )
        from difra.gui.main_window_ext.technical.ring_gap_fit import run_fit

        config = getattr(self.owner, "config", None)
        if isinstance(config, dict):
            set_combine_gap(config)
        start_gap = int(combine_gap_px())
        self.status("Fitting rings")
        self.confirm(
            "Fit the rings and check how round they are.\n"
            "The starting gap is the setup value, %d px.\n\n"
            "Press OK to run the fit." % start_gap
        )
        self.status("Fitting rings (start gap %d px)" % start_gap)
        result = run_fit([primary, secondary], start_gap, name="AgBh 17 cm, %.0f s" % total_s)
        self.check_stop()
        new_gap = int(round(float(result.gap)))
        self._close_progress()
        accepted = self.gui(lambda: show_fit_result(self.owner, result, start_gap, new_gap))
        if not accepted:
            panel._set_status("Find gap: fit finished, setup gap left at %d px" % start_gap)
            raise _Stopped()
        paths = save_detector_gap(self.owner, new_gap)
        where = "\n".join(str(path) for path in paths) if paths else "the loaded setup (no setup file was written)"
        panel._set_status("Find gap: detector_gap_px is now %d (was %d)" % (new_gap, start_gap))
        self.gui(
            lambda: QMessageBox.information(
                self.owner,
                TITLE,
                "detector_gap_px is now %d (was %d).\n\nSaved in:\n%s" % (new_gap, start_gap, where),
            )
        )
        view = getattr(self.owner, "detector_view", None)
        if view is not None and getattr(view, "_last_raw", None) is not None:
            from difra.gui.main_window_ext.technical.map_stage import _combine_chips

            combined = _combine_chips(primary, secondary)
            self.gui(lambda: view.show_frame(combined, "gap %d px" % new_gap, exposure=total_s))


def show_fit_result(owner, result, start_gap, new_gap):
    """Plot plus the roundness table. OK saves the integer gap."""
    from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg

    from difra.gui.main_window_ext.technical.ring_gap_fit import make_figure

    dialog = QDialog(owner)
    dialog.setWindowTitle(TITLE)
    dialog.resize(980, 820)
    layout = QVBoxLayout(dialog)
    headline = QLabel(
        "Fitted gap = %.2f ± %.2f px.\n"
        "Press OK to save detector_gap_px as %d (it is %d now). Cancel leaves the setup unchanged."
        % (result.gap, result.err[2], new_gap, int(start_gap))
    )
    headline.setWordWrap(True)
    layout.addWidget(headline)
    text = QPlainTextEdit()
    text.setReadOnly(True)
    text.setPlainText(result.report)
    text.setMaximumHeight(180)
    layout.addWidget(text)
    canvas = FigureCanvasQTAgg(make_figure(result))
    layout.addWidget(canvas, 1)
    buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    row = QHBoxLayout()
    row.addStretch(1)
    row.addWidget(buttons)
    layout.addLayout(row)
    dialog.setWindowModality(Qt.ApplicationModal)
    return dialog.exec_() == QDialog.Accepted


def _write_gap_file(path, gap_px):
    """Set detector_gap_px in one setup JSON. Returns the path when it was written."""
    path = Path(path)
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return None
    data["detector_gap_px"] = int(gap_px)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=4) + "\n", encoding="utf-8")
    tmp.replace(path)
    logger.info("detector_gap_px set to %d in %s", gap_px, path)
    return path


def _remember_gap(setup_name, gap_px):
    """The launcher snapshots this file on startup and writes it back after the reset."""
    remembered_path = Path(r"C:\Users\mraje\AppData\Local\Diffra\technical_measurement_seconds.json")
    try:
        remembered = json.loads(remembered_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        remembered = {}
    if not isinstance(remembered, dict):
        remembered = {}
    entry = remembered.get(setup_name)
    if not isinstance(entry, dict):
        entry = {}
        remembered[setup_name] = entry
    entry["detector_gap_px"] = int(gap_px)
    remembered_path.parent.mkdir(parents=True, exist_ok=True)
    remembered_path.write_text(json.dumps(remembered, indent=2) + "\n", encoding="utf-8")


def save_detector_gap(owner, gap_px):
    """Write the integer gap into every setup copy Diffra Live reloads."""
    from difra.gui.main_window_ext.technical.bad_pixel_mask import set_combine_gap

    gap_px = int(gap_px)
    if gap_px < 0 or gap_px > 1000:
        raise ValueError("Fitted gap %d px is outside 0–1000, so the setup was not changed." % gap_px)

    install = Path(r"C:\ProgramData\Diffra\Ulster_Copper_2")
    targets = []
    setup_name = None
    path = getattr(owner, "_active_config_path", None)
    if path:
        path = Path(str(path))
        setup_name = path.name
        targets.append(path)
        targets.append(install / "app" / "src" / "difra" / "resources" / "config" / "setups" / path.name)
        targets.append(install / "local_overrides" / "config" / "setups" / path.name)

    written = []
    seen = set()
    for target in targets:
        key = str(target).lower()
        if key in seen:
            continue
        seen.add(key)
        saved = _write_gap_file(target, gap_px)
        if saved is not None:
            written.append(saved)
    if setup_name:
        _remember_gap(setup_name, gap_px)

    config = getattr(owner, "config", None)
    if isinstance(config, dict):
        config["detector_gap_px"] = gap_px
        set_combine_gap(config)
    else:
        set_combine_gap({"detector_gap_px": gap_px})
    return written


def start_gap_roundness(owner):
    tool = getattr(owner, "_gap_roundness", None)
    if tool is None:
        tool = GapRoundness(owner)
        owner._gap_roundness = tool
    tool.start()
