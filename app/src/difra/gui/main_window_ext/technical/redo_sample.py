"""Redo one sample of a scanned disk, without touching what is already saved.

Click the sample on the main disk (its saved map shows), then Redo sample:
1. Keep the map shown, or map again (Find sides + map, as Scan Disk does).
2. Pick the points: Find Scan Points, Points… settings, or Edit points by hand.
3. Measure: BG at the map's I0 cell, a new session container, the points, archived.
4. Only when that has finished, the disk index makes the new session the sample's scan
   and lists the old one in its history as "bad scan". No session container is changed
   or deleted; a redo that fails or is cancelled leaves the old scan as it was.
"""

import logging
import threading
from pathlib import Path

import numpy as np

from difra.gui.qt_compat import Qt
from difra.gui.qt_compat import QDialog, QHBoxLayout, QLabel, QMessageBox, QPushButton, QVBoxLayout
from difra.gui.main_window_ext.technical import disk_index

logger = logging.getLogger(__name__)


class RedoReviewDialog(QDialog):
    """Non-modal: pick the points on the main map, then Measure (or Cancel)."""

    def __init__(self, redo, label, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Redo %s" % label)
        self.setWindowFlags(self.windowFlags() | Qt.Tool)
        self.setModal(False)
        panel = redo.panel
        layout = QVBoxLayout(self)
        text = QLabel(
            "Pick the points for %s on the main map:\n"
            "  • Find Scan Points: the automatic pick (Points… changes targets, tolerance, margin)\n"
            "  • Edit points: tick it, then click a cell to add a point, or a point to remove it\n\n"
            "Measure: BG at the map's I0 cell, a new session, then the points.\n"
            "The current scan is kept and marked 'bad scan' only when the redo has finished." % label
        )
        text.setWordWrap(True)
        layout.addWidget(text)
        self.count = QLabel("")
        self.count.setStyleSheet("font-weight: bold;")
        layout.addWidget(self.count)
        tools = QHBoxLayout()
        find = QPushButton("Find Scan Points")
        find.clicked.connect(lambda: (panel.find_scan_points(), self.refresh()))
        settings = QPushButton("Points…")
        settings.clicked.connect(panel.edit_point_protocol)
        tools.addWidget(find)
        tools.addWidget(settings)
        tools.addStretch(1)
        layout.addLayout(tools)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.measure_btn = QPushButton("Measure")
        self.measure_btn.setDefault(True)
        self.measure_btn.clicked.connect(redo.measure)
        cancel = QPushButton("Cancel redo")
        cancel.clicked.connect(redo.cancel)
        buttons.addWidget(self.measure_btn)
        buttons.addWidget(cancel)
        layout.addLayout(buttons)
        self._panel = panel
        self._timer_id = self.startTimer(500)
        self.refresh()

    def timerEvent(self, _event):
        self.refresh()

    def refresh(self):
        points = self._panel.scan_points
        self.count.setText(
            "%d point(s): %s" % (len(points), ", ".join("%.1f %%" % p["t"] for p in points if p.get("t") is not None))
            if points else "No points yet"
        )
        self.measure_btn.setEnabled(bool(points))

    def closeEvent(self, event):
        self.killTimer(self._timer_id)
        super().closeEvent(event)


class RedoSample:
    def __init__(self, panel):
        self.panel = panel
        self.owner = panel.owner
        self.scan = None
        self.target = None
        self.review = None
        self.thread = None
        self._reviewing = False

    def active(self):
        return self._reviewing or (self.thread is not None and self.thread.is_alive())

    # ---- start (GUI thread) ------------------------------------------------------------

    def start(self):
        panel = self.panel
        if self.active():
            if self.review is not None:
                self.review.show()
                self.review.raise_()
            return
        target = panel.redo_target
        if not target:
            QMessageBox.information(
                panel, "Redo sample",
                "Click a measured sample on the disk first (after a Scan Disk, or with "
                "'Investigate in main GUI' in the Disk Viewer). Its saved map shows, then Redo sample.",
            )
            return
        problem = self._check_ready(target)
        if problem:
            QMessageBox.warning(panel, "Redo sample", problem)
            return
        label = target["label"]
        box = QMessageBox(panel)
        box.setWindowTitle("Redo %s" % label)
        box.setText(
            "Redo %s.\n\nThe current scan is kept and marked 'bad scan' once the redo has finished; "
            "nothing is overwritten." % label
        )
        keep = box.addButton("Keep the map shown", QMessageBox.AcceptRole)
        remap = box.addButton("New map (Find sides + map)", QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Cancel)
        box.exec_()
        clicked = box.clickedButton()
        if clicked not in (keep, remap):
            return
        if not self._prepare_scan(target):
            return
        self.target = target
        # From here, Scan Disk's progress for this sample is held back from the disk index.
        self.scan._redo = {"n": int(target["n"]), "record": {}}
        self.scan.dialog.say("Redo %s (%s)" % (label, "new map" if clicked is remap else "map kept"), phase=True)
        if clicked is keep:
            panel.map_label = "%s (redo)" % label
            if not panel.scan_points:
                panel.find_scan_points()
            panel.redraw()
            self._show_review()
        else:
            self._run(self._remap_worker)

    def _check_ready(self, target):
        panel = self.panel
        owner = self.owner
        if panel._busy or panel._rotation_running() or panel._scan_disk_running:
            return "Wait for the current map, Find sides, rotation or Scan Disk to finish."
        if panel.rotation_deg is None:
            return "The rotation is not homed: press Home first."
        manager = getattr(owner, "session_manager", None)
        if manager is not None and manager.is_session_active():
            return "A session container is open. Close it first; the redo makes its own session."
        index = disk_index.load_index(target["index_file"]) or {}
        wanted = Path(str(index.get("technical_container") or "")).name
        active = Path(str(getattr(owner, "_active_technical_container_path", "") or "")).name
        if wanted and active != wanted:
            return (
                "The disk's technical container is not the active one.\n\n"
                "Disk: %s\nActive: %s\n\nLoad the disk's technical container first, so the redo uses "
                "the same Background and PONI." % (wanted, active or "none")
            )
        return None

    def _prepare_scan(self, target):
        """The Scan Disk machinery, pointed at this disk and this one sample."""
        from difra.gui.main_window_ext.technical.scan_disk import ScanDisk, ScanDiskDialog

        panel = self.panel
        scan = panel._scan_disk
        if scan is None:
            scan = panel._scan_disk = ScanDisk(self.owner, panel)
        if scan.running():
            QMessageBox.warning(panel, "Redo sample", "Scan Disk is running.")
            return False
        if not scan._clear_leftover_sessions():
            return False
        index = disk_index.load_index(target["index_file"])
        if index is None:
            QMessageBox.warning(panel, "Redo sample", "Could not read the disk index.")
            return False
        n = int(target["n"])
        scan.disk_index_file = target["index_file"]
        scan.disk_index = index
        scan.technical_i0 = dict(index.get("technical_i0") or {})
        panel.technical_i0 = dict(scan.technical_i0)
        scan.disk_id = index.get("disk_id")
        scan.samples = [n]
        scan.status = {n: "redo"}
        scan.sample_names = {n: target["label"]}
        scan.abort = False
        scan._current_sample = n
        scan._session_path = None
        params = index.get("session_params")
        if not params:
            params = scan._ask_session_params()  # disks scanned before the settings were kept
            if params is None:
                return False
        scan.session_params = dict(params)
        set_distance = getattr(self.owner, "set_working_distance", None)
        if callable(set_distance) and params.get("distance_cm") is not None:
            set_distance(params.get("distance_cm"))
        try:
            scan._check_reused_container()
        except Exception as exc:
            QMessageBox.warning(panel, "Redo sample", str(exc))
            return False
        self._ensure_photo(target)
        if scan.dialog is None:
            scan.dialog = ScanDiskDialog(scan.stop, panel)
        scan.dialog.setWindowTitle("Redo %s" % target["label"])
        scan.dialog.log.clear()
        scan.dialog.stop_btn.setEnabled(True)
        scan.dialog.phase.setStyleSheet("font-weight: bold; font-size: 14px;")
        scan.dialog.samples.setText("")
        scan.dialog.show()
        self.scan = scan
        return True

    def _ensure_photo(self, target):
        """The new session gets the sample photo: from this run's camera images, else the old session."""
        panel = self.panel
        position = int(target["position"])
        if 0 <= position < len(panel.sample_images) and panel.sample_images[position] is not None:
            return
        try:
            import h5py

            with h5py.File(str(target["session"]), "r") as handle:
                data = handle.get("entry/images/img_001/data")
                if data is None:
                    return
                rgb = np.asarray(data[()], dtype=np.uint8)
            if 0 <= position < len(panel.sample_images) and rgb.ndim == 3:
                panel.sample_images[position] = np.ascontiguousarray(rgb[..., 2::-1])  # camera frames are BGR
        except Exception:
            logger.warning("Could not read the photo from %s", target["session"], exc_info=True)

    # ---- the steps ---------------------------------------------------------------------

    def _run(self, work):
        panel = self.panel
        panel._scan_disk_running = True
        panel._sides_sink = self.scan._sides_event
        self.owner._scan_disk_unattended = True
        self.thread = threading.Thread(target=work, name="redo-sample", daemon=True)
        self.thread.start()

    def _release(self):
        """Any thread: hardware flags back to idle."""
        panel = self.panel
        try:
            panel._park_beamstop()
        except Exception:
            logger.warning("Beamstop park after the redo failed", exc_info=True)
        panel._scan_disk_running = False
        self.owner._scan_disk_unattended = False
        self.scan.post(lambda: setattr(panel, "_sides_sink", None))

    def _remap_worker(self):
        scan = self.scan
        target = self.target
        n = int(target["n"])
        try:
            scan._map_sample(n, target["label"], int(target["position"]))
            scan.gui(self.panel.find_scan_points)
        except Exception as exc:
            logger.warning("Redo %s: map failed", target["label"], exc_info=True)
            self._release()
            text = "Redo %s: map failed (%s). The current scan is unchanged." % (target["label"], exc)
            scan.post(lambda: scan.dialog.finish(text, False))
            scan.post(self._forget)
            return
        self._release()
        scan.say("%s: map done; pick the points, then Measure" % target["label"], phase=True)
        scan.post(self._after_remap)

    def _after_remap(self):
        self.panel.map_label = "%s (redo)" % self.target["label"]
        self.panel.redraw()
        self._show_review()

    def _show_review(self):
        self._reviewing = True
        if self.review is not None:
            self.review.close()
        self.review = RedoReviewDialog(self, self.target["label"], self.panel)
        self.review.show()
        self.review.raise_()

    def cancel(self):
        """GUI thread: drop the redo; the current scan stays as it is."""
        label = self.target["label"] if self.target else ""
        if self.review is not None:
            self.review.close()
            self.review = None
        self._reviewing = False
        if self.scan is not None and self.scan.dialog is not None:
            self.scan.dialog.finish("Redo %s cancelled: the current scan is unchanged" % label, False)
        self._forget()

    def _forget(self):
        self._reviewing = False
        if self.scan is not None:
            self.scan._redo = None
        self.target = None

    def measure(self):
        """GUI thread: Measure pressed in the review dialog."""
        panel = self.panel
        points = [dict(p) for p in panel.scan_points]
        if not points:
            QMessageBox.information(panel, "Redo sample", "No points: Find Scan Points or Edit points first.")
            return
        if panel._busy or panel._rotation_running():
            QMessageBox.warning(panel, "Redo sample", "Wait for the map, Find sides or rotation to finish.")
            return
        label = self.target["label"]
        reply = QMessageBox.question(
            panel,
            "Redo %s" % label,
            "Measure %d point(s) for %s?\n\nWhen it has finished, this becomes %s's scan and the "
            "current one is kept, marked 'bad scan'." % (len(points), label, label),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if reply != QMessageBox.Yes:
            return
        panel.edit_points.setChecked(False)
        if self.review is not None:
            self.review.close()
            self.review = None
        self._reviewing = False
        self.scan.abort = False
        self.scan.dialog.stop_btn.setEnabled(True)
        self.scan._redo = {"n": int(self.target["n"]), "record": {}}
        self._run(lambda: self._measure_worker(points))

    def _note_failed_attempt(self, why):
        """A redo session that did not finish is listed in the sample's history (never current)."""
        record = (self.scan._redo or {}).get("record") or {}
        if not record.get("session_file"):
            return
        try:
            disk_index.add_history(self.target["index_file"], int(self.target["n"]), {
                "session_file": record.get("session_file"),
                "path": record.get("path"),
                "status": "bad scan",
                "was": "redo %s" % why,
            })
        except Exception:
            logger.warning("Could not note the failed redo in the disk index", exc_info=True)

    def _measure_worker(self, points):
        from difra.gui.main_window_ext.technical.scan_disk import ScanDiskStopped

        scan = self.scan
        target = self.target
        n = int(target["n"])
        label = target["label"]
        ok = False
        try:
            scan.say("%s: to the detector" % label, phase=True)
            self.panel._park_beamstop()
            self.panel._turn_to_detector(int(target["position"]))
            scan._measure_sample(n, label, int(target["position"]), points=points)
            fields = dict(scan._redo["record"])
            fields.pop("status", None)
            scan.disk_index = disk_index.replace_with_redo(target["index_file"], n, fields)
            ok = True
            summary = "Redo %s done: new scan %s; the old one is kept as 'bad scan'" % (
                label, fields.get("session_file", "")
            )
        except ScanDiskStopped:
            scan._archive_open_session()
            self._note_failed_attempt("stopped")
            summary = "Redo %s stopped: the current scan is unchanged" % label
        except Exception as exc:
            logger.error("Redo %s failed", label, exc_info=True)
            scan._archive_open_session()
            self._note_failed_attempt("failed: %s" % exc)
            summary = "Redo %s failed (%s): the current scan is unchanged" % (label, exc)
        finally:
            scan._redo = None
            self._release()
        self.panel._set_status(summary)
        scan.post(lambda: scan.dialog.finish(summary, ok))
        if ok:
            scan.post(lambda: scan._show_live(n))
        scan.post(self._forget)
