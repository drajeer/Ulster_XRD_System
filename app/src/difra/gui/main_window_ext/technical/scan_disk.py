"""Scan Disk: technical measurements from the sample disk, then map and measure each sample.

1. Check X-ray at Max (50 kV / 1000 uA); Power up if not. New technical container.
2. Close shutter → DARK. Open shutter for the rest of the run.
3. Home the rotation; camera images of Background, Empty, AgBh and the chosen samples.
4. Background at the detector: Find sides gives the default centre; BACKGROUND.
5. Empty -> EMPTY, using the Background centre. AgBh: Find sides again for its own centre, then AGBH, auto PONI, operator accepts it, container locked.
6. Each sample (Sample1, Sample2, ...): Find sides, map, Find Scan Points, a session
   container, then the point measurements; the session is archived. When that sample
   is finished (2 cm, 17 cm, or both), the stage returns to its centre before the
   disk turns to the next sample. With Both distances: DARK once at 2 cm and copied
   into the 17 cm container; finish all other technical at 2 cm (BG/Empty/AgBh/PONI/lock),
   then the same at 17 cm. Then per sample: Find sides + map once at 2 cm, measure
   those points at 2 cm, then the same points at 17 cm (that map copied into the 17 cm
   session), then back to centre. A sample that fails is skipped. A beamstop that is
   still not confirmed after 3 minutes fails that sample and the scan continues with
   the next one.
7. Optional Repeat (off by default): after the last sample, start again from the first
   until Stop. Prior passes stay in the disk index history like a Redo.

The beamstop is only in while mapping (the check frames from 1 s and resends every
15 s); it is out for everything else.
"""

import logging
import re
import shutil
import threading
import time
from pathlib import Path

from PyQt5.QtWidgets import QPlainTextEdit

from difra.gui.qt_compat import Qt, QObject, pyqtSignal
from difra.gui.qt_compat import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)
from difra.gui.main_window_ext.technical import disk_index
from difra.gui.main_window_ext.technical.distance_settings import map_exposure_s
from difra.gui.main_window_ext.technical.map_stage import BeamstopNotConfirmed, move_xy
from difra.gui.main_window_ext.technical.sample_disk import empty_angle_deg, sample_name

logger = logging.getLogger(__name__)

SAMPLE_FIRST = 1
SAMPLE_LAST = 26
DISK_OFFSET = 1  # sample n is at place n + 1 (0 Background, 1 AgBh)
TECHNICAL_PHOTO_POSITIONS = {0: "BACKGROUND", 1: "AGBH"}
TECHNICAL_TITLES = {"BACKGROUND": "Background", "EMPTY": "Empty", "AGBH": "AgBh"}
DEFAULT_POINT_SECONDS = 60.0
DISTANCE_CHOICES_CM = (2.0, 17.0)
POINT_STALL_EXTRA_S = 180.0  # a point with no progress for exposure + this fails the sample


def sample_id(n):
    return "Sample_%d" % int(n)


class ScanDiskStopped(Exception):
    pass


class PointsNotMeasured(Exception):
    """Points were found but not measured and stored: the run stops here."""


def _duration(seconds):
    seconds = int(max(seconds, 0))
    if seconds < 60:
        return "%d s" % seconds
    return "%d min %02d s" % (seconds // 60, seconds % 60)


def parse_samples(text):
    """'1-3, 7, 9-10' -> [1, 2, 3, 7, 9, 10]. Raises ValueError for anything else."""
    chosen = set()
    for part in re.split(r"[,\s]+", str(text or "").strip()):
        if not part:
            continue
        match = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if not match:
            raise ValueError("'%s' is not a sample number or range" % part)
        lo = int(match.group(1))
        hi = int(match.group(2) or lo)
        if lo > hi:
            lo, hi = hi, lo
        if lo < SAMPLE_FIRST or hi > SAMPLE_LAST:
            raise ValueError("samples are %d-%d" % (SAMPLE_FIRST, SAMPLE_LAST))
        chosen.update(range(lo, hi + 1))
    if not chosen:
        raise ValueError("no samples given")
    return sorted(chosen)


def _parse_point_targets(text):
    """'70, 70, 70' -> [70.0, 70.0, 70.0]. At least one, at most ten, each a T %."""
    parts = [part for part in re.split(r"[\s,]+", str(text or "").strip()) if part]
    if not parts:
        raise ValueError("Enter at least one point, for example 70, 70, 70.")
    if len(parts) > 10:
        raise ValueError("Enter at most 10 points.")
    targets = []
    for part in parts:
        try:
            value = float(part)
        except ValueError:
            raise ValueError("'%s' is not a number." % part)
        if value <= 0 or value > 100:
            raise ValueError("Each point is a T %% from 1 to 100 (got %s)." % part)
        targets.append(value)
    return targets


def point_seconds(config):
    """Exposure per sample point, from sample_point_seconds in the setup (default 60 s)."""
    try:
        value = float((config or {}).get("sample_point_seconds", DEFAULT_POINT_SECONDS))
    except (TypeError, ValueError):
        value = DEFAULT_POINT_SECONDS
    return value if value > 0 else DEFAULT_POINT_SECONDS


def _form_of(dialog, widget):
    from difra.gui.qt_compat import QtWidgets

    for form in dialog.findChildren(QtWidgets.QFormLayout):
        row, _role = form.getWidgetPosition(widget)
        if row >= 0:
            return form, row
    return None, -1


def _hide_form_row(dialog, edit, value):
    """Fill a field the dialog validates, and hide its row."""
    if edit is None:
        return
    edit.setText(value)
    form, _row = _form_of(dialog, edit)
    label = form.labelForField(edit) if form is not None else None
    if label is not None:
        label.hide()
    edit.hide()


def _distance_toggle(dialog, default_distance):
    """Replace the free distance box with 2 cm / 17 cm / Both (feeds distance_edit + distances_cm)."""
    from difra.gui.qt_compat import QtWidgets

    edit = getattr(dialog, "distance_edit", None)
    if edit is None:
        return
    form, row = _form_of(dialog, edit)
    if form is None:
        return
    try:
        current = float(default_distance)
    except (TypeError, ValueError):
        current = DISTANCE_CHOICES_CM[0]
    box = QtWidgets.QWidget(dialog)
    layout = QtWidgets.QHBoxLayout(box)
    layout.setContentsMargins(0, 0, 0, 0)
    group = QtWidgets.QButtonGroup(box)
    dialog._scan_disk_distances_cm = [current]

    def _pick(distances):
        dialog._scan_disk_distances_cm = list(distances)
        edit.setText("%.1f" % float(distances[0]))

    choices = (
        ("2 cm", (2.0,)),
        ("17 cm", (17.0,)),
        ("Both (2 then 17)", (2.0, 17.0)),
    )
    for label, distances in choices:
        button = QtWidgets.QRadioButton(label, box)
        button.toggled.connect(
            lambda on, dists=distances: on and _pick(dists)
        )
        group.addButton(button)
        layout.addWidget(button)
        if len(distances) == 1 and abs(distances[0] - current) < 0.01:
            button.setChecked(True)
    if group.checkedButton() is None:
        group.buttons()[0].setChecked(True)
        _pick((2.0,))
    layout.addStretch(1)
    edit.hide()
    form.insertRow(row + 1, "Working distance", box)
    dialog._scan_disk_distance_group = group


class _GuiInvoker(QObject):
    """Runs callables on the GUI thread (signals from other threads are queued)."""

    call = pyqtSignal(object)

    def __init__(self):
        super().__init__()
        self.call.connect(self._run)

    def _run(self, job):
        job()


class ScanDiskDialog(QDialog):
    def __init__(self, on_stop, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Scan Disk")
        self.setWindowFlags(self.windowFlags() | Qt.Tool)
        self.setModal(False)
        self.resize(560, 460)
        self._started = time.time()
        layout = QVBoxLayout(self)
        self.phase = QLabel("Starting…")
        self.phase.setStyleSheet("font-weight: bold; font-size: 14px;")
        self.phase.setWordWrap(True)
        layout.addWidget(self.phase)
        self.samples = QLabel("")
        self.samples.setWordWrap(True)
        layout.addWidget(self.samples)
        self.progress = QLabel("")
        self.progress.setStyleSheet("font-size: 13px; color: #1565c0;")
        layout.addWidget(self.progress)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(2000)
        layout.addWidget(self.log, 1)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.clicked.connect(lambda: (self.stop_btn.setEnabled(False), on_stop()))
        self.close_btn = QPushButton("Close")
        self.close_btn.clicked.connect(self.close)
        buttons.addWidget(self.stop_btn)
        buttons.addWidget(self.close_btn)
        layout.addLayout(buttons)

    def say(self, text, phase=False):
        stamp = time.strftime("%H:%M:%S")
        if phase:
            self.phase.setText(text)
            self.log.appendPlainText("%s  %s" % (stamp, text))
        else:
            self.log.appendPlainText("%s    %s" % (stamp, text))
        bar = self.log.verticalScrollBar()
        bar.setValue(bar.maximum())

    def finish(self, text, ok):
        self.phase.setText(text)
        self.phase.setStyleSheet(
            "font-weight: bold; font-size: 14px; color: %s;" % ("#2e7d32" if ok else "#c62828")
        )
        self.stop_btn.setEnabled(False)
        self.say(text)


class ScanDisk:
    def __init__(self, owner, panel):
        self.owner = owner
        self.panel = panel
        self._invoker = _GuiInvoker()
        self.dialog = None
        self.abort = False
        self.samples = []
        self.session_params = {}
        self.status = {}
        self.centre = None
        self.technical_i0 = {}
        self.thread = None
        self.repeat = False
        self.repeat_pass = 1

    # ---- threading helpers -------------------------------------------------

    def gui(self, fn):
        """Run fn on the GUI thread and return its result."""
        if threading.current_thread() is threading.main_thread():
            return fn()
        box = {}
        done = threading.Event()

        def job():
            try:
                box["value"] = fn()
            except BaseException as exc:  # handed back to the worker
                box["error"] = exc
            finally:
                done.set()

        self._invoker.call.emit(job)
        done.wait()
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def post(self, fn):
        self._invoker.call.emit(fn)

    def say(self, text, phase=False):
        logger.info("Scan Disk: %s", text)
        self.panel._set_status("Scan Disk: %s" % text)
        if self.dialog is not None:
            self.post(lambda: self.dialog.say(text, phase))

    def check(self):
        if self.abort:
            raise ScanDiskStopped()

    # ---- start (GUI thread) --------------------------------------------------

    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def start(self):
        owner = self.owner
        if self.running():
            self.dialog.show()
            self.dialog.raise_()
            return
        if self.panel._busy or self.panel._rotation_running():
            QMessageBox.warning(self.panel, "Scan Disk", "Wait for the current map, Find sides or rotation to finish.")
            return
        if not self._clear_leftover_sessions():
            return
        manager = getattr(owner, "session_manager", None)
        if manager is not None and manager.is_session_active():
            QMessageBox.warning(
                self.panel,
                "Scan Disk",
                "A session container is open. Close it first; Scan Disk makes one session per sample.",
            )
            return
        text, ok = QInputDialog.getText(
            self.panel,
            "Scan Disk",
            "Samples to scan (%d-%d), e.g. 1-3 or 1, 4, 7-9:" % (SAMPLE_FIRST, SAMPLE_LAST),
        )
        if not ok:
            return
        try:
            self.samples = parse_samples(text)
        except ValueError as exc:
            QMessageBox.warning(self.panel, "Scan Disk", "Samples: %s" % exc)
            return
        if not self._ask_scan_points():
            return
        params = self._ask_session_params()
        if params is None:
            return
        self.session_params = params
        distances = list(params.get("distances_cm") or [params.get("distance_cm", 2.0)])
        self._tech_paths = {}
        default_id = disk_index.default_disk_id()
        named = self._ask_disk_name(default_id)
        if named is None:
            return
        name, self.repeat = named
        self.disk_id = disk_index.disk_id_from_name(name, default_id)
        label = str(name or "").strip() or self.disk_id
        self.disk_index_file, self.disk_index = disk_index.new_index(
            getattr(owner, "config", None),
            self.disk_id,
            label,
            params.get("distance_cm"),
            distances_cm=distances,
        )
        # Kept so a later "Redo sample" makes its session with the same settings.
        self._index_set(
            session_params=disk_index.json_safe(params),
            repeat=bool(self.repeat),
        )
        # This is now the disk on the rotation (Images gallery, disk clicks after the scan).
        self.panel.disk_index_file = self.disk_index_file
        seconds = point_seconds(getattr(owner, "config", None))
        names = ", ".join(sample_id(n) for n in self.samples)
        repeat_note = (
            "\nRepeat: ON — after the last sample, start again from the first (Stop to end).\n"
            if self.repeat
            else ""
        )
        reply = QMessageBox.question(
            self.panel,
            "Scan Disk",
            "Scan %d sample(s): %s\n\n"
            "Working distance: %s\n"
            "X-ray: Power up to Max if needed; shutter closed for Dark, open otherwise.\n"
            "Technical: Dark, then Background / Empty / AgBh (+ Auto PONI).\n"
            "Each sample: Find sides, map, Find Scan Points%s, %.0f s per point.%s%s\nStart?"
            % (
                len(self.samples),
                names,
                "both 2 cm then 17 cm" if len(distances) > 1 else "%g cm" % float(distances[0]),
                (
                    " at T %% %s" % ", ".join("%g" % t for t in self.point_targets)
                    if getattr(self, "point_targets", None)
                    else ""
                ),
                seconds,
                (
                    "\nBoth: technical all at 2 cm then all at 17 cm; map once at 2 cm; "
                    "same points measured at 2 cm then 17 cm (2 cm map in both sessions)."
                    if len(distances) > 1
                    else ""
                ),
                repeat_note,
            ),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if reply != QMessageBox.Yes:
            return
        self.abort = False
        self.repeat_pass = 1
        self.status = {n: "waiting" for n in self.samples}
        self.centre = None
        self.technical_i0 = {}
        self.panel.technical_i0 = {}
        if self.dialog is None:
            self.dialog = ScanDiskDialog(self.stop, self.panel)
        self.dialog.log.clear()
        self.dialog.stop_btn.setEnabled(True)
        self.dialog.phase.setStyleSheet("font-weight: bold; font-size: 14px;")
        self._show_status()
        self.dialog.show()
        self.dialog.raise_()
        self.panel._scan_disk_running = True
        self.panel._scan_point_targets = list(self.point_targets) if getattr(self, "point_targets", None) else None
        self.panel._sides_sink = self._sides_event
        owner._scan_disk_unattended = True
        self.thread = threading.Thread(target=self._run, name="scan-disk", daemon=True)
        self.thread.start()

    def _leftover_sessions(self):
        getter = getattr(self.owner, "get_session_folder", None)
        if not callable(getter):
            return []
        try:
            return sorted(Path(str(getter())).glob("session_*.nxs.h5"))
        except Exception:
            logger.debug("Could not list session containers", exc_info=True)
            return []

    def _clear_leftover_sessions(self):
        """Unfinished session containers block new sessions: offer to archive them first."""
        leftovers = self._leftover_sessions()
        if not leftovers:
            return True
        names = "\n".join("  • %s" % path.name for path in leftovers)
        reply = QMessageBox.question(
            self.panel,
            "Scan Disk",
            "These session containers were left in the measurements folder (for example by a run "
            "that did not finish):\n\n%s\n\n"
            "Archive them now and start? Nothing is deleted: complete ones are archived as UNSENT, "
            "incomplete ones as NOT_COMPLETE." % names,
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if reply != QMessageBox.Yes:
            return False
        archive = getattr(self.owner, "_archive_sessions", None)
        if not callable(archive):
            QMessageBox.warning(self.panel, "Scan Disk", "Archiving is not available; close these sessions first.")
            return False
        archive(list(leftovers))
        remaining = self._leftover_sessions()
        if remaining:
            QMessageBox.warning(
                self.panel,
                "Scan Disk",
                "Could not archive:\n\n%s" % "\n".join("  • %s" % path.name for path in remaining),
            )
            return False
        return True

    def _offer_matador_upload(self, index_file):
        """GUI thread: ask for a Matador token and upload this disk's finished sessions."""
        try:
            from difra.gui.main_window_ext.technical.matador_disk_upload import offer_disk_upload

            operator_id = str((self.session_params or {}).get("operator_id") or "").strip()
            offer_disk_upload(
                self.panel,
                getattr(self.owner, "config", None),
                index_file,
                operator_id,
            )
        except Exception:
            logger.warning("Matador upload prompt failed", exc_info=True)

    def _open_viewer(self, index_file):
        """GUI thread: show the finished disk in the Disk Viewer."""
        try:
            from difra.gui.main_window_ext.technical.operator_mode import operator_mode

            if operator_mode():
                return
        except Exception:
            pass
        try:
            from difra.gui.main_window_ext.technical.disk_viewer import open_disk_viewer

            window = open_disk_viewer(self.owner, index_file)
            done = [n for n in self.samples if self.status.get(n) == "done"]
            if done:
                window.show_sample(done[-1])  # stay on the last sample measured
        except Exception:
            logger.warning("Could not open the Disk Viewer", exc_info=True)

    def _show_live(self, n):
        """GUI thread: open the Disk Viewer on this run's disk and show sample n (just finished)."""
        try:
            from difra.gui.main_window_ext.technical.operator_mode import operator_mode

            if operator_mode():
                return
        except Exception:
            pass
        index_file = getattr(self, "disk_index_file", None)
        if index_file is None or not Path(str(index_file)).is_file():
            return
        try:
            from difra.gui.main_window_ext.technical.disk_viewer import open_disk_viewer

            window = open_disk_viewer(self.owner, index_file, focus=False)
            window.show_sample(n)
        except Exception:
            logger.warning("Could not show %s in the Disk Viewer", self._name(n), exc_info=True)

    def _ask_session_params(self):
        from difra.gui.main_window_ext.new_session_dialog import NewSessionDialog

        owner = self.owner
        default_distance = None
        getter = getattr(owner, "_default_session_distance_cm", None)
        if callable(getter):
            default_distance = getter()
        if default_distance is None:
            default_distance = getattr(owner, "working_distance_cm", DISTANCE_CHOICES_CM[0])
        dialog = NewSessionDialog(owner.operator_manager, owner, default_distance=default_distance)
        dialog.setWindowTitle("Scan Disk: settings for every sample (named Sample_1, Sample_2, …)")
        _hide_form_row(dialog, getattr(dialog, "specimen_id_edit", None), sample_id(self.samples[0]))
        _distance_toggle(dialog, default_distance)
        if dialog.exec_() != QDialog.Accepted:
            return None
        params = dialog.get_parameters()
        distances = getattr(dialog, "_scan_disk_distances_cm", None)
        if not distances:
            try:
                distances = [float(params.get("distance_cm", DISTANCE_CHOICES_CM[0]))]
            except (TypeError, ValueError):
                distances = [2.0]
        params["distances_cm"] = [float(v) for v in distances]
        params["distance_cm"] = float(params["distances_cm"][0])
        return params

    def _ask_disk_name(self, default_id):
        """Name + optional Repeat. Returns (name, repeat) or None if cancelled."""
        dialog = QDialog(self.panel)
        dialog.setWindowTitle("Scan Disk")
        layout = QVBoxLayout(dialog)
        layout.addWidget(
            QLabel(
                "Name to add after the date and time (optional).\n"
                "Leave this blank for %s, or type a name for %s_your name:"
                % (default_id, default_id)
            )
        )
        name_edit = QLineEdit(dialog)
        name_edit.setPlaceholderText("optional name")
        layout.addWidget(name_edit)
        from difra.gui.main_window_ext.technical.operator_mode import operator_mode

        repeat_box = None
        if not operator_mode():
            repeat_box = QCheckBox(
                "Repeat: after the last sample, go back to the first and scan again",
                dialog,
            )
            repeat_box.setChecked(False)
            repeat_box.setToolTip(
                "Technical (Dark / Background / Empty / AgBh / PONI) runs once. "
                "Then the chosen samples are scanned in a loop until you press Stop."
            )
            layout.addWidget(repeat_box)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, dialog)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec_() != QDialog.Accepted:
            return None
        repeat = bool(repeat_box.isChecked()) if repeat_box is not None else False
        return name_edit.text(), repeat

    def _ask_scan_points(self):
        """Operator: which T % points this scan measures. Live keeps the saved protocol."""
        from difra.gui.main_window_ext.technical.operator_mode import operator_mode

        self.point_targets = None
        if not operator_mode():
            return True
        while True:
            text, ok = QInputDialog.getText(
                self.panel,
                "Scan Disk",
                "Points to scan, as T % (up to 10).\n"
                "70, 70, 70 measures three points at 70 %.",
                text="70, 70, 70",
            )
            if not ok:
                return False
            try:
                self.point_targets = _parse_point_targets(text)
            except ValueError as exc:
                QMessageBox.warning(self.panel, "Scan Disk", str(exc))
                continue
            return True

    def stop(self):
        self.abort = True
        self.panel._abort = True
        self.say("Stop requested", phase=True)
        try:
            from difra.gui.main_window_ext.technical.map_stage import stop_stage

            stop_stage(self.owner)
        except Exception:
            pass
        stop = getattr(self.owner, "stop_measurements", None)
        if callable(stop) and not getattr(self.owner, "stopped", True):
            stop()

    def _show_status(self):
        parts = ["%s: %s" % (self._name(n), self.status.get(n, "")) for n in self.samples]
        text = "   ".join(parts)
        if self.dialog is not None:
            self.post(lambda: self.dialog.samples.setText(text))

    def _set_sample(self, n, text, distance_cm=None):
        self.status[n] = text
        self._show_status()
        cm = distance_cm
        if cm is None:
            cm = getattr(self, "_active_scan_distance_cm", None)
        if cm is not None:
            record = disk_index.sample_record(self.disk_index, n, cm)
        else:
            record = ((getattr(self, "disk_index", None) or {}).get("samples") or {}).get(str(n)) or {}
        has_session = bool(record.get("session_file") or record.get("path") or record.get("history"))
        # Once a sample has been measured, keep status "done" in the index so Disk Viewer
        # still counts it when a later Repeat pass is mapping / skipped / stopped.
        fields = {}
        if text == "done":
            fields = {"status": "done", "attempt": ""}
        elif record.get("status") == "done" or (has_session and text != "done"):
            fields = {"attempt": text}
        else:
            fields = {"status": text}
        if cm is not None:
            fields["distance_cm"] = cm
        self._index_sample(n, **fields)

    # ---- saved disk (index file) ------------------------------------------------------

    def _index_set(self, **fields):
        if getattr(self, "disk_index_file", None) is None:
            return
        try:
            self.disk_index.update(fields)
            disk_index.save_index(self.disk_index_file, self.disk_index)
        except Exception:
            logger.warning("Disk index update failed", exc_info=True)

    def _index_sample(self, n, **fields):
        if getattr(self, "disk_index_file", None) is None:
            return
        redo = getattr(self, "_redo", None)
        if redo is not None and int(n) == redo["n"]:
            # A redo keeps the current record untouched until it has finished.
            redo["record"].update(fields)
            return
        try:
            cm = fields.pop("distance_cm", None)
            if cm is None:
                cm = getattr(self, "_active_scan_distance_cm", None)
            if cm is None:
                record = self.disk_index.setdefault("samples", {}).setdefault(
                    str(n), {"sample": self._name(n), "position": n + DISK_OFFSET}
                )
                record.update(fields)
            else:
                block = disk_index.distance_slice(self.disk_index, cm)
                record = block.setdefault("samples", {}).setdefault(
                    str(n), {"sample": self._name(n), "position": n + DISK_OFFSET}
                )
                record.update(fields)
                # Keep top-level samples mirrored for the primary (first) distance.
                primary = (self._distances() or [cm])[0]
                if abs(float(cm) - float(primary)) < 0.5:
                    top = self.disk_index.setdefault("samples", {}).setdefault(
                        str(n), {"sample": self._name(n), "position": n + DISK_OFFSET}
                    )
                    top.update(fields)
            disk_index.save_index(self.disk_index_file, self.disk_index)
        except Exception:
            logger.warning("Disk index update failed", exc_info=True)

    def _distances(self):
        params = getattr(self, "session_params", None) or {}
        raw = params.get("distances_cm")
        if isinstance(raw, (list, tuple)) and raw:
            out = []
            for item in raw:
                try:
                    out.append(float(item))
                except (TypeError, ValueError):
                    continue
            if out:
                return out
        try:
            return [float(params.get("distance_cm", 2.0))]
        except (TypeError, ValueError):
            return [2.0]

    def _is_dual(self):
        return len(self._distances()) > 1

    def _activate_distance(self, distance_cm, *, open_container=False):
        """Move He tube / WD to distance_cm and make that technical container active."""
        owner = self.owner
        cm = float(distance_cm)
        self._active_scan_distance_cm = cm
        self.session_params["distance_cm"] = cm
        self.say("Working distance → %g cm" % cm, phase=True)
        disk_deg = getattr(self.panel, "rotation_deg", None)

        def set_wd():
            setter = getattr(owner, "set_working_distance", None)
            if callable(setter):
                setter(cm)

        self.gui(set_wd)
        wait = getattr(owner, "wait_he_tube_distance_move", None)
        if callable(wait):
            # Long enough for a COM12 restart + Home both + 2 cm if the move fails.
            wait(timeout_s=900.0)
        self.check()
        if getattr(owner, "_he_tube_recovered", False):
            # COM12 was restarted during the He move: the disk may have slipped.
            owner._he_tube_recovered = False
            self.say("COM12 was restarted: homing the disk again on the red line")
            self._home_on_red_line()
            self.gui(lambda: owner.show_left_detector())
            if disk_deg is not None:
                # Back to the position that was at the detector before the move.
                self.say("Disk back to %.1f deg from home" % disk_deg)
                self.panel._turn_forward(disk_deg - self.panel.rotation_deg, 2.5)
            self.check()

        detectors = (getattr(owner, "config", None) or {}).get("detectors", [])
        try:
            active = set(str(i) for i in (owner._get_active_detector_ids() or []))
        except Exception:
            active = set()
        owner._detector_distances = {
            d["id"]: cm for d in detectors if d.get("id") and (not active or str(d["id"]) in active)
        }
        for name in ("_update_window_title_with_distances", "_update_distance_dependent_controls"):
            hook = getattr(owner, name, None)
            if callable(hook):
                try:
                    self.gui(hook)
                except Exception:
                    logger.debug("%s failed", name, exc_info=True)

        path = self._tech_path_for(cm)
        reused = False
        if path is not None:
            path = self._ensure_tech_path_readable(cm, path)

            def load():
                loader = getattr(owner, "load_technical_h5_from_path", None)
                if not callable(loader):
                    return False
                return bool(loader(str(path), show_dialogs=False))

            ok = self.gui(load)
            if not ok:
                raise RuntimeError(
                    "Could not load technical container for %g cm:\n%s" % (cm, path)
                )
            self._assert_active_tech_distance(cm)
            return path, False
        if open_container:
            path, reused = self.gui(lambda: self._open_container_at(cm))
            if path is None:
                raise RuntimeError("No technical container was created at %g cm" % cm)
            if reused and self._is_dual():
                # Both distances measure into each container; a locked one cannot take
                # them (2026-10-28: AgBh exposed for 60 s, then failed to store).
                from difra.gui.container_api import get_container_manager

                manager = get_container_manager(getattr(owner, "config", None))
                if manager.is_container_locked(Path(str(path))):
                    raise RuntimeError(
                        "The existing %g cm technical container %s is already locked, so "
                        "nothing new can be stored in it. Start Scan Disk again and choose "
                        "Create New." % (cm, Path(str(path)).name)
                    )
            self._tech_paths = getattr(self, "_tech_paths", None) or {}
            self._tech_paths[float(cm)] = Path(str(path))
            try:
                disk_index.distance_slice(self.disk_index, cm)["technical_container"] = str(path)
                if abs(cm - self._distances()[0]) < 0.5:
                    self.disk_index["technical_container"] = str(path)
                disk_index.save_index(self.disk_index_file, self.disk_index)
            except Exception:
                logger.warning("Could not store technical path for %g cm", cm, exc_info=True)
            self._assert_active_tech_distance(cm)
            return path, reused
        return None, False

    def _dual_hold_folder(self):
        """Where dual Scan Disk parks the other distance's live technical (not archived)."""
        from difra.gui.main_window_ext.technical.helpers import _get_technical_storage_folder

        storage = Path(_get_technical_storage_folder(getattr(self.owner, "config", None)))
        hold = storage.parent / "technical_dual_hold"
        hold.mkdir(parents=True, exist_ok=True)
        return hold

    def _park_sibling_technicals(self, keep_cm):
        """Move other-distance live technicals out of technical/ so create_new won't archive them.

        create_new_active_technical_container treats every live container at another
        distance as 'stale' and archives it — that mixed 2 cm data into the 17 cm
        container and made 2.03 cm PONIs fail 'nominal 17 cm' checks.
        """
        from difra.gui.main_window_ext.technical.helpers import _get_technical_storage_folder

        keep = float(keep_cm)
        storage = Path(_get_technical_storage_folder(getattr(self.owner, "config", None))).resolve()
        hold = self._dual_hold_folder()
        paths = getattr(self, "_tech_paths", None) or {}
        changed = False
        for key, raw in list(paths.items()):
            try:
                cm = float(key)
            except (TypeError, ValueError):
                continue
            if abs(cm - keep) < 0.5:
                continue
            path = Path(str(raw))
            if not path.is_file():
                continue
            try:
                parent = path.parent.resolve()
            except OSError:
                parent = path.parent
            if parent != storage:
                continue
            dest = hold / path.name
            if dest.exists():
                dest = hold / ("%s_%d%s" % (path.stem, int(time.time()), path.suffix))
            shutil.move(str(path), str(dest))
            paths[float(cm)] = dest
            changed = True
            self.say("Parked %g cm technical (keep both distances live): %s" % (cm, dest.name))
        if changed:
            self._tech_paths = paths

    def _ensure_tech_path_readable(self, distance_cm, path):
        """Return an existing path; update _tech_paths if the live file was moved to hold/archive."""
        cm = float(distance_cm)
        path = Path(str(path))
        if path.is_file():
            return path
        # Prefer dual-hold copy (same filename), then archive search by stem.
        hold_hit = self._dual_hold_folder() / path.name
        if hold_hit.is_file():
            self._tech_paths[cm] = hold_hit
            self.say("Using parked technical for %g cm: %s" % (cm, hold_hit.name))
            return hold_hit
        try:
            from difra.gui.main_window_ext.technical.helpers import _get_technical_archive_folder

            archive_root = Path(
                _get_technical_archive_folder(getattr(self.owner, "config", None))
            )
        except Exception:
            archive_root = path.parent.parent / "archive" / "technical"
        stem = path.stem
        if archive_root.is_dir():
            for hit in archive_root.rglob(path.name):
                if hit.is_file():
                    self._tech_paths[cm] = hit
                    self.say("Using archived technical for %g cm: %s" % (cm, hit))
                    return hit
            for hit in archive_root.rglob("*%s*.nxs.h5" % stem[:20]):
                if hit.is_file() and stem.split("_")[1:3] and all(
                    part in hit.name for part in stem.split("_")[1:3] if part
                ):
                    self._tech_paths[cm] = hit
                    self.say("Using archived technical for %g cm: %s" % (cm, hit))
                    return hit
        raise RuntimeError(
            "Technical container for %g cm is missing:\n%s\n"
            "(It was probably archived when the other distance was opened.)" % (cm, path)
        )

    def _assert_active_tech_distance(self, distance_cm):
        """Fail fast if the loaded technical container is not this working distance."""
        owner = self.owner
        cm = float(distance_cm)
        reader = getattr(owner, "_read_technical_container_distance_cm", None)
        getter = getattr(owner, "_active_technical_container_path_obj", None)
        path = getter() if callable(getter) else None
        if path is None:
            raw = str(getattr(owner, "_active_technical_container_path", "") or "").strip()
            path = Path(raw) if raw else None
        if path is None or not callable(reader):
            return
        try:
            got = reader(Path(path))
        except Exception:
            got = None
        if got is None:
            return
        if abs(float(got) - cm) > 0.5:
            raise RuntimeError(
                "Active technical is %g cm but Scan Disk needs %g cm (%s). "
                "Captures/PONI would be mis-labelled — stopping."
                % (float(got), cm, Path(path).name)
            )

    def _tech_path_for(self, distance_cm):
        """Technical container path for this working distance (nearest key within 0.5 cm)."""
        paths = getattr(self, "_tech_paths", None) or {}
        try:
            want = float(distance_cm)
        except (TypeError, ValueError):
            return None
        hit = paths.get(want)
        if hit is not None:
            return hit
        best = None
        best_delta = None
        for key, path in paths.items():
            try:
                delta = abs(float(key) - want)
            except (TypeError, ValueError):
                continue
            if delta < 0.5 and (best_delta is None or delta < best_delta):
                best, best_delta = path, delta
        return best

    # ---- the run (worker thread) ---------------------------------------------

    def _isg250(self):
        ctrl = getattr(self.owner, "isg250", None)
        if ctrl is not None and getattr(ctrl, "connected", False):
            return ctrl
        return None

    def _ensure_xray_max(self):
        """Worker: require Max kV/uA before Scan Disk; Power up and wait if needed."""
        ctrl = self._isg250()
        if ctrl is None:
            self._info(
                "X-ray Power up",
                "ISG250 is not connected.\n\n"
                "Power the tube to Max (50 kV / 1000 uA) in IuS_Control or reconnect "
                "Diffra's ISG250, then click OK to continue.",
            )
            self.check()
            return
        settings = ctrl.settings
        max_kv, max_ua = settings["max"]
        # Skip Power up only on live readback near Max. Remembered/setpoint Max after a
        # junk ~999 uA readback used to skip Idle and leave the tube stuck.
        kv, ua, source = ctrl.present_level(attempts=3)
        self.say(
            "X-ray check: %.1f kV / %.0f uA (%s); Max is %.0f / %.0f"
            % (kv, ua, source, max_kv, max_ua)
        )
        near_max = False
        if hasattr(ctrl, "is_near_max"):
            near_max = bool(ctrl.is_near_max(require_readback=True))
        elif source == "readback":
            near_max = abs(kv - float(max_kv)) <= 2.0 and abs(ua - float(max_ua)) <= 80.0
        if near_max and not ctrl.ramping:
            self.say("X-ray already at Max (live) — skipping Power up", phase=True)
            return
        self.say(
            "X-ray not at Max (%.1f kV / %.0f uA via %s) — Power up to %.0f / %.0f"
            % (kv, ua, source, max_kv, max_ua),
            phase=True,
        )

        def start_ramp():
            if ctrl.ramping:
                return False
            ctrl.go_max()
            disable = getattr(self.owner, "_set_isg250_controls_enabled", None)
            if callable(disable):
                disable(False)
            shutter = getattr(self.owner, "shutter_btn", None)
            if shutter is not None:
                shutter.setEnabled(True)
            return True

        self.gui(start_ramp)
        timeout_s = float(settings.get("ramp_duration_s", 120.0)) + 90.0
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            self.check()
            kv, ua = ctrl.cur
            text = "Power up: %.0f kV / %.0f uA → %.0f / %.0f" % (kv, ua, max_kv, max_ua)
            if self.dialog is not None:
                self.post(lambda t=text: self.dialog.progress.setText(t))
            if not ctrl.ramping:
                break
            time.sleep(0.5)
        if self.dialog is not None:
            self.post(lambda: self.dialog.progress.setText(""))
        if ctrl.ramping:
            raise RuntimeError("Power up did not finish within %.0f s" % timeout_s)
        final = None
        try:
            final = ctrl.read_output()
        except Exception:
            pass
        final = final if final is not None else tuple(ctrl.cur)
        if abs(float(final[0]) - float(max_kv)) > 2.5 or abs(float(final[1]) - float(max_ua)) > 80.0:
            # Trust the commanded setpoint if readback is flaky after a completed ramp.
            if abs(float(ctrl.cur[0]) - float(max_kv)) > 2.5 or abs(float(ctrl.cur[1]) - float(max_ua)) > 80.0:
                raise RuntimeError(
                    "X-ray not at Max after Power up (%.1f kV / %.0f uA; need %.0f / %.0f)"
                    % (final[0], final[1], max_kv, max_ua)
                )
        self.say("X-ray at Max %.0f kV / %.0f uA" % (max_kv, max_ua), phase=True)

    def _ensure_shutter(self, want_open):
        """Worker: close shutter for DARK, open for all other Scan Disk work."""
        want_open = bool(want_open)
        label = "OPEN" if want_open else "CLOSED"
        ctrl = self._isg250()
        if ctrl is None:
            self._info(
                "Shutter %s" % label,
                "ISG250 is not connected.\n\n"
                "Set the X-ray shutter to %s, then click OK." % label,
            )
            self.check()
            return
        status = None
        try:
            status = ctrl.poll_status()
        except Exception:
            logger.debug("ISG250 poll_status for shutter failed", exc_info=True)
        is_open = bool(status is not None and not status.get("shutter_closed", True))
        if is_open == want_open:
            return
        self.say("Shutter → %s" % label, phase=True)

        def move():
            # Close always allowed; open needs remote + HV (Power up already done).
            ctrl.set_shutter(want_open, force=not want_open)
            btn = getattr(self.owner, "shutter_btn", None)
            if btn is not None:
                btn.blockSignals(True)
                btn.setChecked(want_open)
                btn.blockSignals(False)
            refresh = getattr(self.owner, "_refresh_shutter_button_style", None)
            if callable(refresh):
                refresh()

        try:
            self.gui(move)
        except Exception as exc:
            raise RuntimeError("Could not set shutter %s: %s" % (label, exc))
        time.sleep(0.2)
        try:
            status = ctrl.poll_status()
        except Exception:
            status = None
        is_open = bool(status is not None and not status.get("shutter_closed", True))
        if is_open != want_open:
            raise RuntimeError(
                "Shutter did not go %s (readback still %s)"
                % (label, "OPEN" if is_open else "CLOSED")
            )

    def _run(self):
        ok = False
        summary = ""
        try:
            self._technical()
            self._ensure_shutter(True)
            measured = 0
            self.repeat_pass = 1
            while True:
                if self.repeat_pass > 1:
                    self.say(
                        "Repeat: pass %d — starting again from the first sample (Stop to end)"
                        % self.repeat_pass,
                        phase=True,
                    )
                    for n in self.samples:
                        self.status[n] = "waiting"
                    self._show_status()
                pass_ok = 0
                for n in self.samples:
                    self.check()
                    if self._sample(n):
                        measured += 1
                        pass_ok += 1
                if not self.repeat:
                    break
                if pass_ok == 0:
                    # Avoid spinning forever when every sample fails (e.g. Find sides).
                    raise RuntimeError(
                        "Repeat stopped: pass %d measured no samples (all skipped or failed). "
                        "Fix the cause (e.g. Find sides / stage-limit edge) and start again."
                        % self.repeat_pass
                    )
                self.check()
                self.repeat_pass += 1
            ok = True
            skipped = [n for n in self.samples if self.status.get(n) != "done"]
            if self.repeat:
                summary = (
                    "Scan Disk done: %d sample measurement(s) over %d pass(es)"
                    % (measured, self.repeat_pass)
                )
            else:
                summary = "Scan Disk done: %d of %d sample(s) measured" % (measured, len(self.samples))
            if skipped:
                summary += "; skipped %s" % ", ".join(self._name(n) for n in skipped)
        except ScanDiskStopped:
            summary = "Scan Disk stopped"
            if self.repeat and self.repeat_pass > 1:
                summary += " (after %d pass(es))" % self.repeat_pass
        except Exception as exc:
            logger.error("Scan Disk failed", exc_info=True)
            summary = "Scan Disk failed: %s" % exc
        finally:
            try:
                self.panel._park_beamstop()
            except Exception:
                logger.warning("Beamstop park after Scan Disk failed", exc_info=True)
            self.panel._scan_disk_running = False
            self.post(lambda: setattr(self.panel, "_scan_point_targets", None))
            self.post(lambda: setattr(self.panel, "_sides_sink", None))
            self.owner._scan_disk_unattended = False
            self.panel._set_status(summary)
            final = summary
            if self.dialog is not None:
                self.post(lambda: self.dialog.finish(final, ok))
            index_file = getattr(self, "disk_index_file", None)
            if index_file is not None and Path(str(index_file)).is_file():
                self.say("Saved disk: %s" % Path(str(index_file)).stem)
                # Main disk clicks now show this disk's saved maps (investigation, nothing saved).
                self.post(lambda: setattr(self.panel, "disk_index_file", index_file))
                self.post(lambda: self._open_viewer(index_file))
                self.post(lambda: self._offer_matador_upload(index_file))

    # technical part

    def _capture(self, technical_type):
        """One technical capture through the normal path (stored in the container)."""
        from difra.gui.main_window_ext.technical.technical_collection_wizard import (
            technical_measurement_seconds,
        )

        owner = self.owner
        kind = str(technical_type or "").upper()
        # DARK with shutter closed; every other technical with shutter open.
        self._ensure_shutter(want_open=(kind != "DARK"))
        seconds = technical_measurement_seconds(getattr(owner, "config", None), technical_type)
        self.panel._park_beamstop()
        self.say("%s: beamstop out, %.0f s exposure" % (technical_type, seconds), phase=True)
        done = threading.Event()
        box = {}

        def finished(success):
            box["ok"] = bool(success)
            done.set()

        def begin():
            owner._aux_start = time.time()
            owner._aux_spinner_state = 0
            timer = getattr(owner, "_aux_timer", None)
            if timer is not None:
                timer.start()
            if hasattr(owner, "_log_technical_event"):
                owner._log_technical_event("Scan Disk %s measurement (%g s)" % (technical_type, seconds))
            owner._start_capture(technical_type, integration_time_s=seconds, frames=1, on_finished=finished)

        self.gui(begin)
        self._wait_exposure(done, technical_type, seconds)
        if not box.get("ok"):
            raise RuntimeError("%s measurement did not complete" % technical_type)
        self.say("%s stored" % technical_type)

    def _wait_exposure(self, done, label, seconds):
        """Countdown while a capture longer than 10 s runs.

        Uses the measured time per frame once a long grab has timed one. Until then
        the nominal exposure is the estimate, and the line keeps moving so the wait
        is visible.
        """
        from difra.gui.main_window_ext.technical.map_stage import expected_wall_s, format_left

        if float(seconds) <= 10.0:
            done.wait()
            return
        wall, per = expected_wall_s(self.owner, seconds)
        started = time.time()
        while not done.wait(0.5):
            elapsed = time.time() - started
            # A grab that finishes while this waits may have just measured the frame time.
            wall, per = expected_wall_s(self.owner, seconds)
            left = wall - elapsed
            if per and left > 0:
                text = "%s: %s, %.3f s/frame" % (label, format_left(left), per)
            elif left > 0:
                text = "%s: %s" % (label, format_left(left))
            else:
                text = "%s: %s elapsed" % (label, _duration(elapsed))
            if self.dialog is not None:
                self.post(lambda t=text: self.dialog.progress.setText(t))
        if self.dialog is not None:
            self.post(lambda: self.dialog.progress.setText(""))

    def _info(self, title, text):
        self.gui(lambda: QMessageBox.information(self.panel, title, text))

    def _find_sides(self):
        """Find sides with its progress shown in the Scan Disk window.

        The Background search refuses a centre more than 5 mm from stage_start_mm.
        """
        panel = self.panel
        panel._abort = False
        panel._busy = True
        panel._guard_setup_centre = True
        panel._sides_fail_reason = None
        self.gui(panel.clear_points)  # the previous sample's points
        from difra.gui.main_window_ext.technical.scan_config import sides_exposure_s

        thresh = self.gui(lambda: float(panel.thresh.value()))
        self.say(
            "Find sides: edge where the ROI sum (beamstop out, %g s) drops below %.0f (the sum≥ box)"
            % (sides_exposure_s(), thresh)
        )
        try:
            sides = panel._sides_worker()
        finally:
            panel._guard_setup_centre = False
        self.check()
        return sides

    def _accept_background_centre(self, sides):
        """Keep a Background centre for this scan. Raises if Find sides failed."""
        if sides is None:
            reason = getattr(self.panel, "_sides_fail_reason", None) or "Find sides failed on the Background position"
            raise RuntimeError(reason)
        self.centre = (float(sides["cx"]), float(sides["cy"]))
        self.say("Default centre X %.2f  Y %.2f mm" % self.centre)

    def _technical_slots(self):
        """(disk index or None, measurement kind). None is Operator Empty, halfway to AgBh."""
        return ((None, "EMPTY"), (1, "AGBH"))

    def _place_technical(self, index, kind):
        """Turn this disk position to the detector. AgBh Find sides for its own centre."""
        panel = self.panel
        if index is None:
            panel._turn_to_degrees(empty_angle_deg(), "Empty")
        else:
            panel._turn_to_detector(index)
        if str(kind).upper() != "AGBH":
            move_xy(self.owner, *self.centre)
            return
        self.say("AgBh: Find sides for its centre", phase=True)
        panel._park_beamstop()
        sides = self._find_sides()
        if sides is None:
            reason = getattr(panel, "_sides_fail_reason", None) or "Find sides failed on the AgBh position"
            raise RuntimeError(reason)
        self.say("AgBh centre X %.2f  Y %.2f mm" % (float(sides["cx"]), float(sides["cy"])))

    def _return_to_centre(self, name):
        """After a sample is finished, park the stage at its aperture centre before the disk turns."""
        sides = getattr(self.panel, "sides", None) or {}
        try:
            x, y = float(sides["cx"]), float(sides["cy"])
        except (KeyError, TypeError, ValueError):
            if not self.centre:
                return
            x, y = self.centre
        self.say("%s done: stage back to centre X %.2f  Y %.2f, then the next sample" % (name, x, y), phase=True)
        move_xy(self.owner, x, y)

    def _sides_event(self, event):
        """GUI thread: one Find sides event, written into the Scan Disk log."""
        if self.dialog is None:
            return
        kind, payload = event
        if kind == "phase":
            self.dialog.say("  Find sides: %s" % payload)
        elif kind == "step":
            self.dialog.say("      %s" % payload)
        elif kind == "edge":
            self.dialog.say("  Find sides: %s edge at %.3f mm" % payload)
        elif kind == "done":
            for line in str(payload).splitlines():
                self.dialog.say("  Find sides: %s" % line)
        elif kind == "failed":
            self.dialog.say("  Find sides failed: %s" % payload)

    def _open_container_at(self, distance_cm):
        """GUI thread: technical container at distance_cm. Returns (path, reused)."""
        owner = self.owner
        distance = float(distance_cm)
        detectors = (getattr(owner, "config", None) or {}).get("detectors", [])
        try:
            active = set(str(i) for i in (owner._get_active_detector_ids() or []))
        except Exception:
            active = set()
        owner._detector_distances = {
            d["id"]: distance for d in detectors if d.get("id") and (not active or str(d["id"]) in active)
        }
        for name in ("_update_window_title_with_distances", "_update_distance_dependent_controls"):
            hook = getattr(owner, name, None)
            if callable(hook):
                try:
                    hook()
                except Exception:
                    logger.debug("%s failed", name, exc_info=True)
        # Dual Both: keep the other distance's live container out of technical/ so
        # create_new does not archive it as "stale" (that caused 2↔17 mix-ups).
        if self._is_dual():
            self._park_sibling_technicals(keep_cm=distance)
        started = time.time()
        owner._skip_distance_prompt_once = True
        try:
            path = owner._create_new_active_technical_container(clear_table=True)
        finally:
            owner._skip_distance_prompt_once = False
        if path is None:
            return None, False
        try:
            reused = Path(str(path)).stat().st_ctime < started - 1.0
        except OSError:
            reused = False
        # Record immediately so later activates resolve even if create moved something.
        self._tech_paths = getattr(self, "_tech_paths", None) or {}
        self._tech_paths[distance] = Path(str(path))
        return path, reused

    def _open_container(self):
        """GUI thread: technical container at the primary chosen distance."""
        distance = float(self.session_params.get("distance_cm", DISTANCE_CHOICES_CM[0]))
        return self._open_container_at(distance)

    def _technical(self):
        owner = self.owner
        panel = self.panel
        distances = self._distances()
        primary = distances[0]
        self._tech_paths = getattr(self, "_tech_paths", None) or {}

        self._ensure_xray_max()

        _path, reused = self._activate_distance(primary, open_container=True)
        path = self._tech_paths.get(primary)
        self.say(
            "Technical container at %g cm: %s%s"
            % (
                primary,
                Path(str(path)).name if path else "?",
                " (existing)" if reused and not self._is_dual() else "",
            ),
            phase=True,
        )

        # Dual mode always measures fresh technical at both distances (no reuse shortcut).
        if reused and not self._is_dual():
            self._check_reused_container()
            self._ensure_shutter(True)
            self._prepare_disk()
            self.say("Background to the detector, Find sides for the default centre", phase=True)
            panel._park_beamstop()
            panel._turn_to_detector(0)
            sides = self._find_sides()
            self._accept_background_centre(sides)
            self.say(
                "Existing technical container: skipping Background / Empty / AgBh I0 "
                "(already measured; sample T % uses each map's I0 cell)"
            )
            return

        from difra.gui.main_window_ext.technical.distance_settings import agbh_only

        if agbh_only(getattr(owner, "config", None)):
            self.say("AgBh_only: no Dark, Background or Empty in the technical container")
            self._ensure_shutter(True)
            self._prepare_disk()
            self._technical_agbh_only()
            return

        self._capture("DARK")  # closes shutter, then reopens after return via next ensure
        self._ensure_shutter(True)
        self._prepare_disk()
        if self._is_dual():
            self._technical_from_disk_dual()
        else:
            self._technical_from_disk()

    def _check_reused_container(self):
        """The existing container must already hold both PONI files, and the BACKGROUND unless AgBh_only."""
        from difra.gui.main_window_ext.technical.distance_settings import agbh_only

        owner = self.owner
        need_background = not agbh_only(getattr(owner, "config", None))

        def check():
            missing = []
            getter = getattr(owner, "technical_background_rate", None)
            if need_background and (not callable(getter) or getter() is None):
                missing.append("BACKGROUND")
            ponis = getattr(owner, "ponis", None) or {}
            have = {alias for alias in ("PRIMARY", "SECONDARY") if any(alias in str(k).upper() and v for k, v in ponis.items())}
            if have != {"PRIMARY", "SECONDARY"}:
                collect = getattr(owner, "_collect_container_poni_text_by_alias", None)
                raw = str(getattr(owner, "_active_technical_container_path", "") or "")
                mapping = {}
                if callable(collect) and raw:
                    try:
                        mapping = collect(Path(raw)) or {}
                    except Exception:
                        mapping = {}
                if not isinstance(getattr(owner, "ponis", None), dict):
                    owner.ponis = {}
                for key, text in mapping.items():
                    for alias in ("PRIMARY", "SECONDARY"):
                        if alias in str(key).upper() and text:
                            owner.ponis[alias] = text
                            have.add(alias)
            for alias in ("PRIMARY", "SECONDARY"):
                if alias not in have:
                    missing.append("%s PONI" % alias)
            return missing

        missing = self.gui(check)
        if missing:
            raise RuntimeError(
                "The existing technical container has no %s; choose Create New to measure them"
                % ", ".join(missing)
            )

    def _home_on_red_line(self):
        """Zero the disk on the red line once, before the photos. Later detector moves use those angles."""
        owner = self.owner
        panel = self.panel
        self.gui(lambda: owner.show_left_camera())
        self.say("Homing the rotation on the red line", phase=True)
        panel._rotation_homing = True
        if not panel._rotation_home_worker(ask_photos=False):
            self.check()
            raise RuntimeError("Rotation home failed")
        self.check()

    def _prepare_disk(self):
        """Home the rotation on the red line and photograph Background, Empty, AgBh and the chosen samples."""
        owner = self.owner
        panel = self.panel

        panel._abort = False
        self._home_on_red_line()

        positions = list(range(DISK_OFFSET + 1)) + [n + DISK_OFFSET for n in self.samples]
        names = [sample_name(i) for i in positions]
        names.insert(1, "Empty")
        self.say("Camera images of %s" % ", ".join(names), phase=True)
        panel._sample_photos_running = True
        try:
            panel._photograph_positions(positions)
            panel._photograph_empty()
        finally:
            panel._sample_photos_running = False
        self.check()
        self._save_technical_photos()
        self._read_sample_qr_codes()
        self.gui(lambda: owner.show_left_detector())

    def _name(self, n):
        """Sample name: its QR code when one was read, else Sample_N."""
        return (getattr(self, "sample_names", None) or {}).get(n) or sample_id(n)

    def _read_sample_qr_codes(self):
        """QR code on each chosen sample's photo becomes its name (Background, Empty, AgBh have none)."""
        from difra.gui.main_window_ext.technical.qr_code import name_from_qr, read_qr

        self.sample_names = {}
        used = set()
        for n in self.samples:
            index = n + DISK_OFFSET
            image = self.panel.sample_images[index] if index < len(self.panel.sample_images) else None
            text = read_qr(image)
            name = name_from_qr(text)
            if name and name in used:
                name = "%s_%s" % (name, sample_id(n))  # same code on two samples: keep them apart
            if name:
                used.add(name)
                self.sample_names[n] = name
                self.say("%s: QR code %s, used as the sample name" % (sample_id(n), text))
            else:
                self.say("%s: no QR code read, keeping %s" % (sample_id(n), sample_id(n)))
            self._index_sample(n, sample=self._name(n), qr=text or "", disk_sample=sample_id(n))
        self._show_status()

    def _save_technical_photos(self):
        """Background, Empty and AgBh camera images as PNGs beside the disk index (for the Disk Viewer)."""
        if getattr(self, "disk_index_file", None) is None:
            return
        import cv2

        folder = Path(str(self.disk_index_file)).with_name("%s_images" % Path(str(self.disk_index_file)).stem)
        saved = {}
        for position, kind in TECHNICAL_PHOTO_POSITIONS.items():
            image = self.panel.sample_images[position] if position < len(self.panel.sample_images) else None
            if image is None:
                continue
            try:
                folder.mkdir(parents=True, exist_ok=True)
                path = folder / ("%s.png" % kind)
                if cv2.imwrite(str(path), image):  # camera frames are BGR, as cv2 writes them
                    saved[kind] = str(path)
            except Exception:
                logger.warning("Could not save the %s camera image", kind, exc_info=True)
        image = getattr(self.panel, "empty_image", None)
        if image is not None:
            try:
                folder.mkdir(parents=True, exist_ok=True)
                path = folder / "EMPTY.png"
                if cv2.imwrite(str(path), image):
                    saved["EMPTY"] = str(path)
            except Exception:
                logger.warning("Could not save the EMPTY camera image", exc_info=True)
        if saved:
            self._index_set(technical_images=saved)
            self.say("Camera images of %s saved for the Data Viewer" % ", ".join(sorted(saved)))

    def _collect_map_background(self, n, name):
        """Setup background_source 'map' (default): this sample's background at its map I0 cell."""
        from difra.gui.main_window_ext.technical.map_background import background_source, map_background_seconds
        from difra.gui.main_window_ext.technical.transmission_map_window import short_message

        config = getattr(self.owner, "config", None)
        if background_source(config) != "map":
            return
        seconds = map_background_seconds(config)
        self._set_sample(n, "background")
        self.say("%s: background at the map's I0 cell (beamstop out, %g s)" % (name, seconds), phase=True)
        try:
            bg = self.panel.collect_map_background(seconds)
        except Exception as exc:
            self.check()
            self.say("%s: map background failed (%s): using the technical BACKGROUND" % (name, short_message(exc)))
            return
        self.say(
            "%s: background stored from X %.2f Y %.2f%s"
            % (name, bg["x_mm"], bg["y_mm"],
               "" if not bg.get("t_fraction") else " (T there %.1f %%)" % (100 * bg["t_fraction"]))
        )
        self.check()

    def _technical_i0(self, kind):
        """I0 with the beamstop in (i0_seconds, ROI counts/s) at this technical position.

        Kept in the disk index and with every sample's map. A measurement failure,
        including a beamstop that is still not confirmed after 3 minutes, is
        reported and the scan goes on without it. Sample transmission uses each
        sample's own map I0.
        """
        from difra.gui.main_window_ext.technical.transmission_map_window import short_message

        title = TECHNICAL_TITLES.get(kind, kind)
        self.say("%s: I0 (beamstop in)" % title, phase=True)
        try:
            result = self.panel.measure_i0_rate(title)
        except BeamstopNotConfirmed as exc:
            self.say("%s I0 failed (%s); continuing" % (title, exc), phase=True)
            return None
        except Exception as exc:
            self.check()
            self.say("%s I0 failed (%s)" % (title, short_message(exc)))
            return None
        numbers = {k: v for k, v in result.items() if k != "rate_image"}
        self.technical_i0[kind] = numbers
        self.panel.technical_i0 = dict(self.technical_i0)
        self._index_set(technical_i0=self.technical_i0)
        self.say("%s I0 = %.5g ROI counts/s (%g s, beamstop in)" % (title, numbers["rate"], numbers["seconds"]))
        self.say("Beamstop out")
        self.check()
        return numbers

    def _store_agbh_transmission(self):
        """AgBh transmission = AgBh I0 / Empty I0, both beamstop in at the centre."""
        rates = {k: (v or {}).get("rate") for k, v in self.technical_i0.items()}
        agbh, empty = rates.get("AGBH"), rates.get("EMPTY")
        try:
            agbh, empty = float(agbh), float(empty)
        except (TypeError, ValueError):
            agbh = empty = 0.0
        if agbh <= 0 or empty <= 0:
            self.say("AgBh transmission not calculated: need the Empty and AgBh I0s (beamstop in)")
            return None
        value = agbh / empty
        self._index_set(agbh_transmission=value)
        self.say(
            "AgBh transmission = %.1f %% (AgBh I0 %.5g / Empty I0 %.5g, beamstop in at the centre)"
            % (100.0 * value, agbh, empty)
        )
        return value

    def _measure_background_i0(self):
        """I0 for T %: beamstop in, i0_seconds at the Background centre, ROI counts per second."""
        from difra.gui.main_window_ext.technical.transmission_map_window import short_message

        self.say("I0 at the Background position (beamstop in)", phase=True)
        try:
            rate = self.panel.measure_bg_i0("Background")
        except Exception as exc:
            self.say("I0 measurement failed (%s): T %% uses the map's brightest 3x3 instead" % short_message(exc))
            return
        bg = self.panel.i0_bg or {}
        self.say("I0 = %.5g ROI counts/s (%g s, %d frames)" % (rate, bg.get("seconds", 0), bg.get("frames", 0)))
        # The index is JSON: the numbers only (the I0 image goes into each sample's session).
        self._index_set(i0_background={k: v for k, v in bg.items() if k != "rate_image"})
        self.check()

    def _technical_from_disk(self):
        panel = self.panel
        self.say("Background to the detector, Find sides for the default centre", phase=True)
        panel._park_beamstop()
        panel._turn_to_detector(0)
        sides = self._find_sides()
        self._accept_background_centre(sides)
        self._capture("BACKGROUND")
        self._technical_i0("BACKGROUND")

        for index, kind in self._technical_slots():
            self.check()
            self.say("%s to the detector" % TECHNICAL_TITLES.get(kind, kind), phase=True)
            self._place_technical(index, kind)
            self._capture(kind)
            self._technical_i0(kind)
        self._store_agbh_transmission()
        self._auto_poni_and_lock()

    def _table_dark_aliases(self, owner):
        """Detector aliases that already have a DARK row in the technical table."""
        found = set()
        table = getattr(owner, "auxTable", None)
        if table is None:
            return found
        type_col = getattr(owner, "AUX_COL_TYPE", 2)
        alias_col = getattr(owner, "AUX_COL_ALIAS", 3)
        for row in range(table.rowCount()):
            type_cb = table.cellWidget(row, type_col)
            alias_cb = table.cellWidget(row, alias_col)
            if type_cb is None or not hasattr(type_cb, "currentText"):
                continue
            if str(type_cb.currentText() or "").strip().upper() != "DARK":
                continue
            alias = ""
            if alias_cb is not None and hasattr(alias_cb, "currentText"):
                alias = str(alias_cb.currentText() or "").strip()
            if alias:
                found.add(alias.upper())
        return found

    def _copy_shared_dark(self, source_cm):
        """Copy the DARK measured at source_cm into the technical container that is open now."""
        owner = self.owner
        source = self._tech_path_for(source_cm)
        if source is None:
            raise RuntimeError("No %g cm technical container to copy DARK from" % float(source_cm))
        source = self._ensure_tech_path_readable(source_cm, source)

        def copy():
            collect = getattr(owner, "_collect_runtime_rows_from_container", None)
            add = getattr(owner, "_add_aux_item_to_list", None)
            parse = getattr(owner, "_parse_h5ref", None)
            sync = getattr(owner, "_sync_active_technical_container_from_table", None)
            active_getter = getattr(owner, "_active_technical_container_path_obj", None)
            if not callable(collect) or not callable(add) or not callable(parse):
                raise RuntimeError("Cannot copy DARK: technical table helpers are missing")
            rows = collect(source) or []
            by_alias = {}
            for row in rows:
                if str(row.get("technical_type") or "").strip().upper() != "DARK":
                    continue
                alias = str(row.get("alias") or "").strip()
                if not alias:
                    continue
                key = alias.upper()
                if key not in by_alias or row.get("is_primary"):
                    by_alias[key] = row
            if not by_alias:
                raise RuntimeError(
                    "No DARK measurement in %g cm technical (%s)"
                    % (float(source_cm), Path(source).name)
                )
            already = self._table_dark_aliases(owner)
            pending = [key for key in by_alias if key not in already]
            if not pending:
                return 0
            # Skip the per-row sync and the filename warning; write once at the end.
            owner._restoring_aux_table = True
            try:
                for key in pending:
                    row = by_alias[key]
                    source_ref = str(row.get("source_ref") or "")
                    container_path, dataset_path = parse(source_ref)
                    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else None
                    if container_path and dataset_path:
                        add(
                            row.get("alias"),
                            str(row.get("source_path") or source_ref),
                            source_kind="container",
                            source_container=str(container_path),
                            source_dataset=str(dataset_path),
                            technical_type="DARK",
                            is_primary=True,
                            source_row_id=str(row.get("row_id") or ""),
                            explicit_metadata=metadata,
                        )
                    else:
                        npy = str(row.get("source_path") or "").strip()
                        if not npy:
                            raise RuntimeError("DARK row for %s has no data to copy" % row.get("alias"))
                        add(
                            row.get("alias"),
                            npy,
                            source_kind="file",
                            technical_type="DARK",
                            is_primary=True,
                            source_row_id=str(row.get("row_id") or ""),
                            explicit_metadata=metadata,
                        )
            finally:
                owner._restoring_aux_table = False
            if callable(sync) and not sync(show_errors=True):
                raise RuntimeError("Could not write the copied DARK into the technical container")
            active = active_getter() if callable(active_getter) else None
            if active is not None:
                stored = {
                    str(row.get("alias") or "").strip().upper()
                    for row in (collect(active) or [])
                    if str(row.get("technical_type") or "").strip().upper() == "DARK"
                }
                missing = [key for key in pending if key not in stored]
                if missing:
                    raise RuntimeError(
                        "DARK was not stored for %s" % ", ".join(missing)
                    )
            return len(pending)

        added = self.gui(copy)
        if added:
            self.say(
                "Copied DARK from %g cm into this technical container (%d detector(s))"
                % (float(source_cm), added)
            )
        else:
            self.say("DARK from %g cm is already in this technical container" % float(source_cm))

    def _technical_from_disk_dual(self):
        """Both: DARK once at 2 cm, copied to 17 cm; then BG/Empty/AgBh/PONI/lock at each."""
        owner = self.owner
        panel = self.panel
        distances = self._distances()  # [2, 17]
        primary = distances[0]

        # Already at primary after DARK + photos. Find sides on Background once;
        # AgBh Find sides again at each distance. Empty reuses the Background centre.
        self.say("Background to the detector, Find sides for the default centre (once)", phase=True)
        panel._park_beamstop()
        panel._turn_to_detector(0)
        sides = self._find_sides()
        self._accept_background_centre(sides)

        for cm in distances:
            self.check()
            # First distance is already active after DARK. Later ones open a new
            # technical and receive a copy of that DARK (shutter closed; same frame).
            self._activate_distance(cm, open_container=(cm != primary))
            if abs(float(cm) - float(primary)) >= 0.5:
                self._copy_shared_dark(primary)
            panel._park_beamstop()
            self.say("Technical at %g cm: Background, Empty, AgBh, Auto PONI" % cm, phase=True)

            self.say("Background @ %g cm" % cm)
            panel._turn_to_detector(0)
            move_xy(owner, *self.centre)
            self._capture("BACKGROUND")
            self._technical_i0("BACKGROUND")

            for index, kind in self._technical_slots():
                self.check()
                self.say("%s to the detector @ %g cm" % (TECHNICAL_TITLES.get(kind, kind), cm), phase=True)
                self._place_technical(index, kind)
                self._capture(kind)
                self._technical_i0(kind)

            self._store_agbh_transmission()
            self._auto_poni_and_lock(distance_cm=cm)

    def _technical_agbh_only(self):
        """AgBh_only: AgBh, its PONI and the lock at each distance; no Dark, Background or Empty.

        Find sides on AgBh at the first distance only. Later distances move the He tube
        and measure AgBh again at that same centre.
        """
        owner = self.owner
        panel = self.panel
        distances = self._distances()
        primary = distances[0]
        for cm in distances:
            self.check()
            if abs(float(cm) - float(primary)) >= 0.5:
                self._activate_distance(cm, open_container=True)
            panel._park_beamstop()
            agbh = 1
            self.say("%s to the detector @ %g cm" % (sample_name(agbh), cm), phase=True)
            panel._turn_to_detector(agbh)
            if self.centre is None:
                self.say("AgBh: Find sides for its centre", phase=True)
                sides = self._find_sides()
                if sides is None:
                    reason = getattr(panel, "_sides_fail_reason", None) or "Find sides failed on the AgBh position"
                    raise RuntimeError(reason)
                self.centre = (float(sides["cx"]), float(sides["cy"]))
                self.say("AgBh centre X %.2f  Y %.2f mm" % self.centre)
            else:
                self.say("AgBh @ %g cm: same centre X %.2f  Y %.2f mm (no Find sides)" % ((cm,) + self.centre))
                move_xy(owner, *self.centre)
            self._capture("AGBH")
            self._technical_i0("AGBH")
            self._auto_poni_and_lock(distance_cm=cm)

    def _auto_poni_and_lock(self, distance_cm=None):
        """GUI: Auto PONI from AgBh at the active distance; lock the technical container."""
        owner = self.owner
        cm = float(distance_cm if distance_cm is not None else self._active_scan_distance_cm or self._distances()[0])
        # Reload this distance's technical and pass distance_cm so the PONI dialog
        # never guesses from a stale/sibling container.
        path = self._tech_path_for(cm)
        if path is None:
            raise RuntimeError("No technical container path stored for Auto PONI at %g cm" % cm)
        path = self._ensure_tech_path_readable(cm, path)

        def load_and_set_wd():
            loader = getattr(owner, "load_technical_h5_from_path", None)
            if not callable(loader) or not loader(str(path), show_dialogs=False):
                raise RuntimeError("Could not load technical for Auto PONI at %g cm: %s" % (cm, path))
            setter = getattr(owner, "set_working_distance", None)
            if callable(setter):
                setter(cm)
            owner.working_distance_cm = cm
            owner._detector_distances = {
                d["id"]: cm
                for d in ((getattr(owner, "config", None) or {}).get("detectors") or [])
                if d.get("id")
            }

        self.gui(load_and_set_wd)
        self._assert_active_tech_distance(cm)
        self.say("Making the PONI from AgBh at %g cm; check it and accept" % cm, phase=True)
        from difra.gui.main_window_ext.technical.agbh_20mm_poni import build_agbh_poni_after_capture

        def run_poni():
            return build_agbh_poni_after_capture(
                owner,
                notify_if_skipped=True,
                require_approval=True,
                distance_cm=cm,
                prefer_working_distance=True,
            )

        accepted = self.gui(run_poni)
        if not accepted:
            raise RuntimeError("PONI not accepted at %g cm; samples were not measured" % cm)
        from difra.gui.main_window_ext.technical.distance_settings import agbh_only

        if (
            self._is_dual()
            and abs(cm - float(self._distances()[0])) >= 0.5
            and not agbh_only(getattr(owner, "config", None))
        ):
            # Reload and the PONI save rebuild the table. Put DARK back before lock.
            self._copy_shared_dark(self._distances()[0])
        locked = False
        lock = getattr(owner, "lock_active_technical_container", None)
        if callable(lock):
            try:
                locked = bool(self.gui(lock))
            except Exception as exc:
                self.say("Technical container lock failed at %g cm: %s" % (cm, exc))
        self.say(
            "PONI accepted at %g cm; technical container %s"
            % (cm, "locked" if locked else "NOT locked")
        )
        if callable(lock) and not locked:
            raise RuntimeError(
                "Technical container was not locked at %g cm. Samples were not measured." % cm
            )

    # per sample

    def _sample(self, n):
        owner = self.owner
        panel = self.panel
        index = n + DISK_OFFSET
        name = self._name(n)
        self._session_path = None
        self._current_sample = n
        try:
            distances = self._distances()
            # Find sides + map once: at 2 cm when Both (or 2-only); at 17 only if 17-only.
            map_cm = 2.0 if any(abs(float(c) - 2.0) < 0.5 for c in distances) else float(distances[0])
            self.check()
            self._activate_distance(map_cm)
            label_map = "%s @ %g cm" % (name, map_cm) if self._is_dual() else name
            self._map_sample(n, label_map, index)
            self.gui(panel.find_scan_points)
            points = list(getattr(owner, "transmission_scan_points", None) or [])
            if not points:
                raise RuntimeError("Find Scan Points found no points")
            ok_any = False
            for cm in distances:
                self.check()
                cm = float(cm)
                if abs(cm - float(map_cm)) >= 0.5:
                    self._activate_distance(cm)
                label = "%s @ %g cm" % (name, cm) if self._is_dual() else name
                # Same Find Scan Points XY at each distance; panel map written into each session.
                self._measure_sample(n, label, index, points=points, distance_cm=cm)
                ok_any = True
            if ok_any:
                self._return_to_centre(name)
                self.post(lambda: self._show_live(n))
            return ok_any
        except BeamstopNotConfirmed as exc:
            self._set_sample(n, "FAILED (%s)" % exc)
            self.say("%s FAILED: %s — continuing with the next sample" % (name, exc), phase=True)
            self._archive_open_session()
            return False
        except PointsNotMeasured as exc:
            # The points were found: do not move on to the next sample without them.
            self._set_sample(n, "FAILED (%s)" % exc)
            self.say("%s FAILED: %s" % (name, exc), phase=True)
            self._archive_open_session()
            raise RuntimeError("%s: %s. Scan stopped so the sample is not left unmeasured." % (name, exc))
        except ScanDiskStopped:
            self._set_sample(n, "stopped")
            self._archive_open_session()
            raise
        except Exception as exc:
            logger.warning("Scan Disk %s skipped", name, exc_info=True)
            self._set_sample(n, "skipped (%s)" % exc)
            self.say("%s skipped: %s" % (name, exc))
            self._archive_open_session()
            return False

    def _map_sample(self, n, name, index):
        """Worker thread: sample n to the detector, Find sides, then a complete map."""
        owner = self.owner
        panel = self.panel
        self._set_sample(n, "find sides")
        self.say("%s: to the detector, Find sides" % name, phase=True)
        panel._park_beamstop()
        panel._turn_to_detector(index)
        sides = self._find_sides()
        if sides is None:
            raise RuntimeError("Find sides failed")

        self._set_sample(n, "mapping")
        self.say("%s: map" % name, phase=True)

        seconds = map_exposure_s(getattr(owner, "config", None))
        self.say("%s: map exposure %g s per pixel (setup map_exposure_s)" % (name, seconds))

        def prepare():
            # Each sample's I0 cell (and so its background spot) is its own brightest 3x3,
            # never a cell picked by hand on an earlier map.
            panel.auto_i0(quiet=True)
            panel.exposure.setValue(seconds)
            panel._pending_sides = None
            panel._apply_sides(sides)
            xs = panel._axis(panel.x0.value(), panel.x1.value(), panel.step.value())
            ys = panel._axis(panel.y0.value(), panel.y1.value(), panel.step.value())
            return panel._prepare_map(xs, ys)

        points, seconds = self.gui(prepare)
        panel._abort = False
        panel._busy = True
        panel._beamstop_blocked = None
        # Start map may have left a Downloads path on the panel; Scan Disk must
        # not overwrite that file. Session save happens later via write_transmission_map.
        panel.map_save_path = None
        if not panel._map_worker(points, seconds):
            self.check()
            blocked = getattr(panel, "_beamstop_blocked", None)
            if blocked is not None:
                raise blocked
            raise RuntimeError("Map did not complete")
        self.check()

    def _measure_sample(self, n, name, index, points=None, distance_cm=None):
        """Worker thread: BG at the I0 cell, session container, map stored, points measured, archived.

        points=None: the points come from Find Scan Points on the shown map (Scan Disk).
        Otherwise these points are used as they are (a redo with points picked or edited,
        or the same XY list remeasured at a second working distance).
        """
        owner = self.owner
        panel = self.panel
        cm = float(
            distance_cm
            if distance_cm is not None
            else getattr(self, "_active_scan_distance_cm", None)
            or self._distances()[0]
        )
        self._active_scan_distance_cm = cm
        self._collect_map_background(n, name)

        self._set_sample(n, "measuring", distance_cm=cm)
        self.say("%s: session container and point measurements" % name, phase=True)
        try:
            self._session_path = self.gui(lambda: self._create_session(n, index, distance_cm=cm))
            # The new session cleared the workspace points: put them back.
            if points is None:
                self.gui(panel.find_scan_points)
            else:
                self.gui(lambda: panel.set_points(points))
            chosen = list(getattr(owner, "transmission_scan_points", None) or [])
            from difra.gui.main_window_ext.technical.point_extras import write_transmission_map

            self.gui(lambda: write_transmission_map(owner, panel))
            self.say("%s: %d point(s), %.0f s each" % (name, len(chosen), point_seconds(owner.config)))
            self._measure_points(len(chosen), name)
        except (PointsNotMeasured, ScanDiskStopped):
            raise
        except Exception as exc:
            # Points were found: any failure from here on must stop the run, not skip.
            logger.error("Scan Disk %s: points not measured", name, exc_info=True)
            raise PointsNotMeasured("%s: %s" % (type(exc).__name__, exc))
        session_path = self._session_path
        self._archive(session_path)
        self._session_path = None
        self._set_sample(n, "done", distance_cm=cm)
        return session_path

    def _archive_open_session(self):
        path = getattr(self, "_session_path", None)
        if path is not None:
            self._session_path = None
            self._archive(path)

    def _create_session(self, n, index, distance_cm=None):
        """GUI thread: session container for one sample, with its disk photo."""
        from difra.gui.main_window_ext import session_flow_actions

        owner = self.owner
        name = self._name(n)
        cm = float(
            distance_cm
            if distance_cm is not None
            else getattr(self, "_active_scan_distance_cm", None)
            or self._distances()[0]
        )
        params = dict(self.session_params)
        params["sample_id"] = name
        params["specimenId"] = name
        params["distance_cm"] = cm
        tech_path = (getattr(self, "_tech_paths", None) or {}).get(cm) or getattr(
            owner, "_active_technical_container_path", None
        )
        _session_id, session_path = owner.session_manager.create_session(
            folder=owner.get_session_folder(),
            distance_cm=cm,
            technical_container_path=tech_path,
            sample_id=name,
            operator_id=params.get("operator_id"),
            **{
                k: v
                for k, v in params.items()
                if k not in ("sample_id", "operator_id", "distance_cm", "distances_cm")
            },
        )
        session_flow_actions.clear_session_workspace(owner)
        if getattr(self, "disk_id", None):
            try:
                disk_index.tag_session(session_path, self.disk_id, index, name, distance_cm=cm)
            except Exception:
                logger.warning("Could not tag %s with the disk ID", session_path, exc_info=True)
            new_fields = {
                "session_file": Path(str(session_path)).name,
                "path": str(session_path),
                "sample": name,
                "position": index,
                "distance_cm": cm,
            }
            # Later repeat passes keep the previous session in history (same as Redo).
            if getattr(self, "repeat_pass", 1) > 1 and getattr(self, "disk_index_file", None):
                try:
                    # Redo history is only tracked on the primary distance slice for now.
                    self.disk_index = disk_index.replace_with_redo(
                        self.disk_index_file, n, new_fields
                    )
                except Exception:
                    logger.warning("Could not record prior pass for %s", name, exc_info=True)
                    self._index_sample(n, **new_fields)
            else:
                self._index_sample(n, **new_fields)
        image = self.panel.sample_images[index] if index < len(self.panel.sample_images) else None
        if image is not None:
            owner.session_manager.add_sample_image(image[..., ::-1].copy(), image_index=1)
        if hasattr(owner, "_append_session_log"):
            owner._append_session_log(
                "Scan Disk: created session %s for %s at %g cm"
                % (Path(str(session_path)).name, name, cm)
            )
        if hasattr(owner, "update_session_status"):
            owner.update_session_status()
        return session_path

    def _measure_points(self, expected, name=""):
        """Measure the found points and check they are all stored in the session container."""
        owner = self.owner
        seconds = point_seconds(getattr(owner, "config", None))
        heard = []  # appended from any thread; drained into the Scan Disk window
        tapped = []

        def untap():
            # GUI thread: put the owner's own log methods back.
            for log_name in tapped:
                try:
                    delattr(owner, log_name)
                except AttributeError:
                    pass
            del tapped[:]

        def show_heard(skip_progress=True):
            while heard:
                line = heard.pop(0)
                # The countdown line already shows exposure progress.
                if skip_progress and "capture in progress" in line:
                    continue
                self.say("    measurement: %s" % line)

        def begin():
            # Copy what the capture/session code logs into the Scan Disk window, for
            # every point, and so a refusal to start is reported with its reason.
            for log_name in ("_append_capture_log", "_append_session_log"):
                original = getattr(owner, log_name, None)
                if callable(original):
                    tapped.append(log_name)

                    def tap(message, _original=original):
                        heard.append(str(message))
                        return _original(message)

                    setattr(owner, log_name, tap)
            try:
                box = owner.integrationSpinBox
                whole = int(round(seconds))  # the measurement time box takes whole seconds
                if not (box.minimum() <= whole <= box.maximum()):
                    raise PointsNotMeasured(
                        "sample_point_seconds %g is outside the measurement time range %d-%d s"
                        % (seconds, box.minimum(), box.maximum())
                    )
                box.setValue(whole)
                if int(box.value()) != whole:
                    raise PointsNotMeasured("measurement time could not be set to %d s" % whole)
                owner._measurement_run_finished = False
                owner.stopped = False
                owner.start_measurements()
                started = not owner.start_btn.isEnabled()
            except Exception:
                untap()
                raise
            if not started:
                untap()
            return started

        started = self.gui(begin)
        if not started:
            reason = next(
                (line for line in reversed(heard) if "cancel" in line.lower() or "fail" in line.lower()),
                heard[-1] if heard else "no reason was logged",
            )
            show_heard(skip_progress=False)
            raise PointsNotMeasured("point measurements did not start: %s" % reason)
        try:
            self._wait_for_points(expected, name, seconds, show_heard)
        finally:
            self.gui(untap)
            show_heard()
        stored = self.gui(self._stored_measurements)
        self.say("    %d of %d point(s) stored in the session container" % (stored, expected))
        if stored < expected:
            raise PointsNotMeasured("only %d of %d points were stored" % (stored, expected))

    def _wait_for_points(self, expected, name, seconds, show_heard):
        """Countdown in the Scan Disk window, the capture log lines, and a stall watchdog."""
        owner = self.owner
        from difra.gui.main_window_ext.technical.map_stage import expected_wall_s

        point_wall, per_frame = expected_wall_s(owner, seconds)
        stall_limit = max(float(seconds), point_wall) + POINT_STALL_EXTRA_S
        point_index = None
        point_started = time.time()
        try:
            while True:
                time.sleep(1.0)
                show_heard()
                finished, stopped, index, total = self.gui(
                    lambda: (
                        bool(getattr(owner, "_measurement_run_finished", False)),
                        bool(getattr(owner, "stopped", False)),
                        int(getattr(owner, "current_measurement_sorted_index", 0) or 0),
                        int(getattr(owner, "total_points", expected) or expected),
                    )
                )
                # All points done: the last one leaves the index at the total.
                if finished or (total > 0 and index >= total):
                    break
                if stopped:
                    self.check()
                    raise PointsNotMeasured("point measurements stopped before all points were done")
                now = time.time()
                if index != point_index:
                    point_index = index
                    point_started = now
                    point_wall, per_frame = expected_wall_s(owner, seconds)
                    stall_limit = max(float(seconds), point_wall) + POINT_STALL_EXTRA_S
                elapsed = now - point_started
                if elapsed > stall_limit:
                    raise PointsNotMeasured(
                        "point %d/%d made no progress for %.0f s" % (index + 1, total, elapsed)
                    )
                left = point_wall - elapsed
                remaining_points = max(total - index - 1, 0)
                sample_left = max(left, 0.0) + remaining_points * (point_wall + 20.0)
                if per_frame:
                    point_bit = (
                        ("%.0f s left, %.3f s/frame" % (left, per_frame)) if left > 0 else "saving…"
                    )
                else:
                    point_bit = ("%.0f s left (exposure)" % left) if left > 0 else "saving…"
                text = "%s  point %d/%d: %s   about %s for this sample" % (
                    name,
                    min(index + 1, total),
                    total,
                    point_bit,
                    _duration(sample_left),
                )
                if self.dialog is not None:
                    self.post(lambda t=text: self.dialog.progress.setText(t))
        finally:
            if self.dialog is not None:
                self.post(lambda: self.dialog.progress.setText(""))

    def _stored_measurements(self):
        """GUI thread: completed point measurements in the open session container."""
        import h5py

        manager = getattr(self.owner, "session_manager", None)
        path = getattr(manager, "session_path", None)
        if not path:
            return 0
        count = 0
        with h5py.File(str(path), "r") as handle:
            group = handle.get("entry/measurements")
            if group is None:
                return 0
            for point in group.values():
                for meas in point.values():
                    status = meas.attrs.get("measurement_status", b"")
                    status = status.decode() if isinstance(status, bytes) else str(status)
                    if any(name.startswith("det_") for name in meas.keys()) and status.lower() in ("", "completed"):
                        count += 1
                        break
        return count

    def _archive(self, session_path):
        owner = self.owner
        try:
            self.gui(lambda: owner._archive_sessions([Path(str(session_path))]))
            self.say("Session archived: %s" % Path(str(session_path)).name)
        except Exception as exc:
            self.say("Session archive failed: %s" % exc)
        n = getattr(self, "_current_sample", None)
        if n is not None and getattr(self, "disk_index_file", None) is not None:
            cm = getattr(self, "_active_scan_distance_cm", None)
            redo = getattr(self, "_redo", None)
            if redo is not None and int(n) == redo["n"]:
                record = dict(redo["record"])
            elif cm is not None:
                record = dict(
                    (disk_index.distance_slice(self.disk_index, cm).get("samples") or {}).get(str(n))
                    or {}
                )
            else:
                record = dict((self.disk_index.get("samples") or {}).get(str(n)) or {})
            record["path"] = ""
            record["session_file"] = Path(str(session_path)).name
            moved = disk_index.find_session(getattr(owner, "config", None), record)
            if moved is not None:
                self._index_sample(n, path=str(moved), distance_cm=cm)
