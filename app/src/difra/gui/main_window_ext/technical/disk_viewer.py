"""Disk Viewer: a separate, read-only window for a saved disk.

Click a sample on the disk to see its transmission map and photo; click one of
the measured points on the map (or its button) to see that point's combined
detector frame and I(q). Background / Empty / AgBh (on the disk) and Dark (a
button) show the technical frames. Only "Investigate in main GUI" moves hardware
(the rotation, via the main panel).
"""

import logging
import re
from pathlib import Path

import h5py
import numpy as np
from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg
from matplotlib.figure import Figure

from difra.gui.qt_compat import Qt, QImage, QPixmap, QSize
from difra.gui.qt_compat import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QFileDialog,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)
from difra.gui.main_window_ext.technical.disk_index import (
    distance_slice,
    distances_in_index,
    find_session,
    list_disks,
    load_index,
)
from difra.gui.main_window_ext.technical.gap_fill import default_settings
from difra.gui.main_window_ext.technical.sample_disk import (
    EMPTY_INDEX,
    SAMPLE_COUNT,
    SampleDiskWidget,
    sample_name,
)

logger = logging.getLogger(__name__)

DISK_OFFSET = 1  # sample n sits at disk position n + 1
TECHNICAL_AT_POSITION = {0: "BACKGROUND", 1: "AGBH"}


def _parse_float(text):
    """A typed number, or None for blank / not a number (auto)."""
    try:
        return float(str(text).strip())
    except (TypeError, ValueError):
        return None


TECHNICAL_TITLES = {"DARK": "Dark", "BACKGROUND": "Background", "EMPTY": "Empty", "AGBH": "AgBh"}

# Left column (disk + info + photo). Centre/right canvases expand but must not
# resize the whole window when Dark / BG / Empty / AgBh / sample content changes.
_LEFT_PANEL_W = 340
_MAP_CANVAS_MIN = (480, 480)
_FRAME_CANVAS_MIN = (520, 560)
_POINT_BAR_H = 36


class _StableCanvas(FigureCanvasQTAgg):
    """Fill the panel; ignore matplotlib dpi sizeHint so the window stays put."""

    def __init__(self, figure, min_size):
        super().__init__(figure)
        self._min = QSize(int(min_size[0]), int(min_size[1]))
        self.setMinimumSize(self._min)
        policy = QSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        policy.setHorizontalStretch(1)
        policy.setVerticalStretch(1)
        self.setSizePolicy(policy)

    def sizeHint(self):
        if self.width() > 1 and self.height() > 1:
            return QSize(self.width(), self.height())
        return self._min

    def minimumSizeHint(self):
        return self._min


def _open_h5(path):
    """Read a container without the Windows file lock.

    A normal HDF5 read locks the file. Scan Disk then cannot open it and stops
    with Win32 error 33. The viewer only reads, so it does not take that lock.
    """
    return h5py.File(str(path), "r", locking=False)


def _text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if isinstance(value, np.ndarray) and value.dtype.kind in "SO" and value.size == 1:
        return _text(value.reshape(-1)[0])
    return str(value)


class GapFillSettingsDialog(QDialog):
    """Angle / ring / strip controls for Disk Viewer gap fill (same as the standalone tool)."""

    def __init__(self, parent, settings, score_inputs_fn):
        super().__init__(parent)
        self.setWindowTitle("Gap fill settings")
        self._settings = settings
        self._score_inputs_fn = score_inputs_fn
        form = QFormLayout()
        self.angle = QDoubleSpinBox()
        self.angle.setRange(0.0, 179.9)
        self.angle.setDecimals(1)
        self.angle.setSingleStep(1.0)
        self.angle.setValue(float(settings.get("angle", 90.0)))
        form.addRow("Angle (deg)", self.angle)
        self.outer = QDoubleSpinBox()
        self.outer.setRange(1.0, 500.0)
        self.outer.setDecimals(1)
        self.outer.setValue(float(settings.get("outer", 100.0)))
        form.addRow("Outer r (px)", self.outer)
        self.inner = QDoubleSpinBox()
        self.inner.setRange(0.0, 500.0)
        self.inner.setDecimals(1)
        self.inner.setValue(float(settings.get("inner", 30.0)))
        form.addRow("Ignore r (px)", self.inner)
        self.widen = QCheckBox("Widen strip")
        self.widen.setChecked(bool(settings.get("widen", True)))
        form.addRow(self.widen)
        self.pad = QSpinBox()
        self.pad.setRange(0, 50)
        self.pad.setValue(int(settings.get("pad", 5)))
        form.addRow("± pad (px)", self.pad)
        root = QVBoxLayout(self)
        root.addLayout(form)
        jump = QPushButton("Jump to best angle")
        jump.setToolTip("Score the current sample point's masked frame (ring only); write the best angle.")
        jump.clicked.connect(self._jump_best)
        root.addWidget(jump)
        buttons = QDialogButtonBox(QDialogButtonBox.Apply | QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Apply).clicked.connect(self._apply)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _read_into(self, target):
        target["angle"] = float(self.angle.value())
        target["outer"] = float(self.outer.value())
        target["inner"] = float(self.inner.value())
        target["widen"] = bool(self.widen.isChecked())
        target["pad"] = int(self.pad.value())

    def _apply(self):
        self._read_into(self._settings)
        parent = self.parent()
        if parent is not None and hasattr(parent, "_redraw_current"):
            parent._redraw_current()

    def _jump_best(self):
        from difra.gui.main_window_ext.technical.gap_fill import find_best_angle

        inputs = self._score_inputs_fn() if callable(self._score_inputs_fn) else None
        if inputs is None:
            QMessageBox.information(self, "Gap fill", "Open a sample point first.")
            return
        masked, cx, cy = inputs
        angle, score = find_best_angle(
            masked, cx, cy, float(self.outer.value()), float(self.inner.value())
        )
        if angle is None:
            QMessageBox.warning(self, "Gap fill", "Could not score a best angle on this frame.")
            return
        self.angle.setValue(float(angle))
        self._apply()
        if score is not None:
            self.setWindowTitle("Gap fill settings  (best %d°, score %.4g)" % (int(angle), score))


class DiskViewerWindow(QWidget):
    def __init__(self, owner, parent=None):
        super().__init__(parent, Qt.Window)
        self.owner = owner
        self.setWindowTitle("Data Viewer")
        self.resize(1400, 820)
        self.index = None
        self.index_file = None
        self.sample = None          # sample number shown
        self.session_path = None
        self.points = []            # [(pt_id, x, y, T)]
        self.view_corrected = False
        self.map_kind = "trans"
        self.lower_kind = "iq"      # lower plot: "iq" or "cake"
        self.view_distance_cm = None  # active slice when disk has 2 and 17
        self.gap_fill = default_settings()
        self._mirror_overlay = None  # (cx, cy, angle_deg) dashed line on the frame
        self._build()

    # ---- layout -----------------------------------------------------------------

    def _build(self):
        root = QVBoxLayout(self)
        top = QHBoxLayout()
        self.open_disk_btn = QPushButton("Open disk…")
        self.open_disk_btn.clicked.connect(self.choose_disk)
        top.addWidget(self.open_disk_btn)
        self.distance_row = QHBoxLayout()
        self.distance_row.setContentsMargins(0, 0, 0, 0)
        self.distance_label = QLabel("Distance")
        self.distance_row.addWidget(self.distance_label)
        self.distance_group = QButtonGroup(self)
        self.distance_buttons = {}
        for cm in (2.0, 17.0):
            button = QPushButton("%g cm" % cm)
            button.setCheckable(True)
            button.setToolTip("Show sessions and maps measured at %g cm" % cm)
            button.clicked.connect(lambda _c=False, d=cm: self._set_view_distance(d))
            self.distance_group.addButton(button)
            self.distance_buttons[cm] = button
            self.distance_row.addWidget(button)
        top.addLayout(self.distance_row)
        self._set_distance_toggle_visible(False)
        self.title = QLabel("No disk loaded")
        self.title.setStyleSheet("font-weight: bold; font-size: 14px;")
        top.addWidget(self.title, 1)
        self.investigate_btn = QPushButton("Investigate in main GUI")
        self.investigate_btn.setToolTip(
            "Turn this sample to the detector and show its saved map in the main window. Click map cells "
            "there to move, or map part of it again. Nothing new is saved. The disk must still be loaded."
        )
        self.investigate_btn.clicked.connect(self.investigate_in_main)
        top.addWidget(self.investigate_btn)
        self.scan_pick = QComboBox()
        self.scan_pick.setToolTip("This sample's scans: the current one, and earlier ones marked 'bad scan' by a redo")
        self.scan_pick.setFixedWidth(220)
        self.scan_pick.addItem("—")
        self.scan_pick.setEnabled(False)
        self.scan_pick.activated.connect(self._on_scan_pick)
        top.addWidget(self.scan_pick)
        top.addWidget(QLabel("Map"))
        self.map_group = QButtonGroup(self)
        for text, kind, tip in (
            ("T %", "trans", "Transmission vs this sample's I0 (centre of the brightest 3x3)"),
            ("ROI", "roi", "ROI counts per map cell"),
        ):
            button = QPushButton(text)
            button.setToolTip(tip)
            button.setCheckable(True)
            button.setChecked(kind == "trans")
            button.clicked.connect(lambda _c=False, k=kind: self._set_map_kind(k))
            self.map_group.addButton(button)
            top.addWidget(button)
        top.addSpacing(12)
        top.addWidget(QLabel("Frame"))
        self.frame_group = QButtonGroup(self)
        for text, corrected in (("Raw", False), ("BG-corrected", True)):
            button = QPushButton(text)
            button.setCheckable(True)
            button.setChecked(not corrected)
            button.clicked.connect(lambda _c=False, v=corrected: self._set_corrected(v))
            self.frame_group.addButton(button)
            top.addWidget(button)
        self.agbh_t_label = QLabel("AgBh T %")
        top.addWidget(self.agbh_t_label)
        self.agbh_t = QLineEdit()
        self.agbh_t.setPlaceholderText("auto")
        self.agbh_t.setFixedWidth(48)
        self.agbh_t.setToolTip(
            "Transmission used for the BG-corrected AgBh. Blank = AgBh I0 ÷ Empty I0, "
            "both beamstop in at the centre. Type a percent to override."
        )
        self.agbh_t.editingFinished.connect(self._redraw_current)
        top.addWidget(self.agbh_t)
        top.addSpacing(12)
        top.addWidget(QLabel("Plot"))
        self.lower_group = QButtonGroup(self)
        for text, kind in (("I(q)", "iq"), ("Cake", "cake")):
            button = QPushButton(text)
            button.setCheckable(True)
            button.setChecked(kind == "iq")
            button.setToolTip("Lower plot: 1D I(q), or the cake (intensity against q and azimuth chi, per detector)")
            button.clicked.connect(lambda _c=False, k=kind: self._set_lower_kind(k))
            self.lower_group.addButton(button)
            top.addWidget(button)
        top.addSpacing(12)
        self.combine_iq = QCheckBox("Combine I(q)")
        self.combine_iq.setChecked(True)
        self.combine_iq.setToolTip(
            "One I(q): mean of PRIMARY and SECONDARY where both cover q, each on its own elsewhere "
            "(2 cm: no SECONDARY below 5 and no PRIMARY above 20 nm^-1; 17 cm: all; setup iq_combine). Untick to see the two detectors separately."
        )
        self.combine_iq.toggled.connect(self._on_combine_toggled)
        top.addWidget(self.combine_iq)
        self.smooth_combine = QCheckBox("Smooth combine")
        self.smooth_combine.setChecked(True)
        self.smooth_combine.setToolTip(
            "After Combine I(q), remove the step at each cut. At 2 cm that is 5 then 20 nm^-1: "
            "the jump into the next bin is taken off every point after the cut. "
            "At 17 cm there is no cut, so the curve is unchanged."
        )
        self.smooth_combine.toggled.connect(lambda _on: self._redraw_current())
        top.addWidget(self.smooth_combine)
        self.saxs_waxs = QPushButton("Combine SAXS/WAXS")
        self.saxs_waxs.setCheckable(True)
        self.saxs_waxs.setEnabled(False)
        self.saxs_waxs.setToolTip(
            "One I(q): combined SAXS (17 cm, both detectors) from 0 to 3 nm^-1, "
            "then combined WAXS (2 cm, both detectors). "
            "SAXS is averaged onto the WAXS bin width, then WAXS is scaled so both "
            "curves have the same value at 3 nm^-1."
        )
        self.saxs_waxs.clicked.connect(lambda _c=False: self._redraw_current())
        top.addWidget(self.saxs_waxs)
        self.export_plots_btn = QPushButton("Export data…")
        self.export_plots_btn.setToolTip(
            "Save one file for the sample that is open. Each point has its I(q) or image array "
            "and its metadata (X, Y, transmission, raw or BG-corrected)."
        )
        self.export_plots_btn.clicked.connect(self._export_plots)
        top.addWidget(self.export_plots_btn)
        self.fill_gap = QCheckBox("Fill gap (1 det)")
        self.fill_gap.setChecked(False)
        self.fill_gap.setToolTip(
            "Fill the PRIMARY|gap|SECONDARY strip by mirror fill (best angle found automatically), "
            "then compute I(q) and cake treating the wide frame as one detector "
            "(primary PONI, wide max_shape). Sample points only."
        )
        self.fill_gap.toggled.connect(self._on_fill_gap_toggled)
        top.addWidget(self.fill_gap)
        self.gap_fill_btn = QPushButton("Gap fill settings…")
        self.gap_fill_btn.setToolTip("Angle, ring radii for best-angle scoring, and strip widen/pad.")
        self.gap_fill_btn.clicked.connect(self._open_gap_fill_settings)
        top.addWidget(self.gap_fill_btn)
        self.bright_mirror = QCheckBox("Bright mirror line")
        self.bright_mirror.setChecked(False)
        self.bright_mirror.setToolTip(
            "Dashed line through the beam centre: the brighter of the fill angle and angle+90° "
            "(higher mean pixel value along the line between Ignore r and Outer r)."
        )
        self.bright_mirror.toggled.connect(lambda _on: self._redraw_current())
        top.addWidget(self.bright_mirror)
        self.iq_log = QCheckBox("Log y")
        self.iq_log.setChecked(True)
        self.iq_log.setToolTip("I(q) y axis: log (ticked) or linear.")
        self.iq_log.toggled.connect(lambda _on: self._redraw_current())
        top.addWidget(self.iq_log)
        top.addWidget(QLabel("q"))
        self.iq_qmin = QLineEdit("0.25")
        self.iq_qmin.setPlaceholderText("min")
        self.iq_qmin.setFixedWidth(46)
        self.iq_qmin.setToolTip("I(q) q range start (nm^-1). Blank = the data's smallest q.")
        top.addWidget(self.iq_qmin)
        top.addWidget(QLabel("–"))
        self.iq_qmax = QLineEdit("")
        self.iq_qmax.setPlaceholderText("max")
        self.iq_qmax.setFixedWidth(46)
        self.iq_qmax.setToolTip("I(q) q range end (nm^-1). Blank = the largest q.")
        top.addWidget(self.iq_qmax)
        self.iq_qmin.editingFinished.connect(self._redraw_current)
        self.iq_qmax.editingFinished.connect(self._redraw_current)
        root.addLayout(top)

        body = QHBoxLayout()
        left_panel = QWidget()
        left_panel.setFixedWidth(_LEFT_PANEL_W)
        self.left_panel = left_panel
        left = QVBoxLayout(left_panel)
        self.left_layout = left
        left.setContentsMargins(0, 0, 0, 0)
        self.disk = SampleDiskWidget(self._on_disk_pick)
        self.disk.center_label = "saved disk"
        left.addWidget(self.disk, 0, Qt.AlignHCenter)
        tech = QHBoxLayout()
        tech.addWidget(QLabel("Technical:"))
        for kind in ("DARK", "BACKGROUND", "EMPTY", "AGBH"):
            button = QPushButton(TECHNICAL_TITLES[kind])
            button.clicked.connect(lambda _c=False, k=kind: self.show_technical(k))
            tech.addWidget(button)
        i0_button = QPushButton("I0")
        i0_button.setToolTip("The I0 frame (Background position, beamstop in) used for T %, with its details.")
        i0_button.clicked.connect(self.show_i0)
        tech.addWidget(i0_button)
        left.addLayout(tech)
        self.info = QLabel("")
        self.info.setWordWrap(True)
        self.info.setFixedWidth(_LEFT_PANEL_W - 8)
        self.info.setAlignment(Qt.AlignTop)
        left.addWidget(self.info, 1)
        self.photo = QLabel("")
        self.photo.setAlignment(Qt.AlignCenter)
        self.photo.setStyleSheet("background: #111; color: #ddd;")
        self.photo.setFixedSize(300, 170)
        left.addWidget(self.photo)
        body.addWidget(left_panel, 0)

        centre_panel = QWidget()
        centre = QVBoxLayout(centre_panel)
        centre.setContentsMargins(0, 0, 0, 0)
        # Map display controls, as on the main map: Min / Max (map units, blank = auto) and colormap.
        from difra.gui.main_window_ext.technical.transmission_map_window import MapRange, available_map_cmaps

        map_controls = QHBoxLayout()
        self.map_range = MapRange(map_controls, self._redraw_map, self.map_kind)
        self.map_cmap = QComboBox()
        self.map_cmap.addItems(available_map_cmaps())
        self.map_cmap.setToolTip("Map colormap")
        map_controls.addWidget(self.map_cmap)
        map_controls.addStretch(1)
        self.map_cmap.currentTextChanged.connect(lambda _name: self._redraw_map())
        centre.addLayout(map_controls)
        self.map_fig = Figure(figsize=(5.2, 5.0), dpi=100)
        self.map_canvas = _StableCanvas(self.map_fig, _MAP_CANVAS_MIN)
        self.map_ax = self.map_fig.add_subplot(111)
        self.map_canvas.mpl_connect("button_press_event", self._on_map_click)
        centre.addWidget(self.map_canvas, 1)
        self.point_bar = QWidget()
        self.point_bar.setFixedHeight(_POINT_BAR_H)
        self.point_row = QHBoxLayout(self.point_bar)
        self.point_row.setContentsMargins(0, 0, 0, 0)
        centre.addWidget(self.point_bar)
        body.addWidget(centre_panel, 4)

        right_panel = QWidget()
        right = QVBoxLayout(right_panel)
        right.setContentsMargins(0, 0, 0, 0)
        # Detector image contrast, as in the main Detector pane: blank = auto.
        frame_controls = QHBoxLayout()
        frame_controls.addWidget(QLabel("Image min"))
        self.frame_vmin = QLineEdit()
        self.frame_vmin.setPlaceholderText("auto")
        self.frame_vmin.setFixedWidth(60)
        frame_controls.addWidget(self.frame_vmin)
        frame_controls.addWidget(QLabel("max"))
        self.frame_vmax = QLineEdit()
        self.frame_vmax.setPlaceholderText("auto")
        self.frame_vmax.setFixedWidth(60)
        frame_controls.addWidget(self.frame_vmax)
        frame_controls.addStretch(1)
        self.frame_vmin.editingFinished.connect(self._redraw_current)
        self.frame_vmax.editingFinished.connect(self._redraw_current)
        right.addLayout(frame_controls)
        self.frame_fig = Figure(figsize=(6.0, 6.0), dpi=100)
        self.frame_canvas = _StableCanvas(self.frame_fig, _FRAME_CANVAS_MIN)
        self.frame_ax = self.frame_fig.add_subplot(211)
        self.iq_ax = self.frame_fig.add_subplot(212)
        self.frame_fig.subplots_adjust(left=0.1, right=0.97, top=0.94, bottom=0.08, hspace=0.35)
        right.addWidget(self.frame_canvas, 1)
        body.addWidget(right_panel, 5)
        root.addLayout(body, 1)
        self.setMinimumSize(1400, 820)
        self._clear_points_bar()
        self._clear_map("Open a disk, then click a sample")
        self._clear_frame("")

    # ---- loading -----------------------------------------------------------------

    def choose_disk(self):
        files = list_disks(getattr(self.owner, "config", None))
        if not files:
            QMessageBox.information(self, "Data Viewer", "No saved disks yet. Scan Disk saves one per run.")
            return
        labels = []
        shown = []
        for path in files:
            index = load_index(path) or {}
            done = sum(
                1
                for s in (index.get("samples") or {}).values()
                if s.get("status") == "done" or s.get("session_file") or s.get("path")
            )
            if done == 0:
                continue
            shown.append(path)
            labels.append("%s   (%s, %d sample(s) measured)" % (path.stem, index.get("created", "?"), done))
        if not labels:
            QMessageBox.information(self, "Data Viewer", "No saved disks with a measured sample.")
            return
        choice, ok = QInputDialog.getItem(self, "Data Viewer", "Saved disk:", labels, 0, False)
        if ok and choice:
            self.load_disk(shown[labels.index(choice)])

    def load_disk(self, path):
        index = load_index(path)
        if index is None:
            QMessageBox.warning(self, "Data Viewer", "Could not read %s" % path)
            return
        self.index = index
        self.index_file = Path(path)
        distances = distances_in_index(index)
        dual = len(distances) > 1
        self._set_distance_toggle_visible(dual)
        if dual:
            self.view_distance_cm = float(distances[0])
            for cm, button in self.distance_buttons.items():
                button.setChecked(abs(float(cm) - float(self.view_distance_cm)) < 0.5)
                button.setVisible(any(abs(float(cm) - float(d)) < 0.5 for d in distances))
        else:
            self.view_distance_cm = float(distances[0]) if distances else None
        self._refresh_disk_view()
        self._sync_saxs_waxs()

    def _set_distance_toggle_visible(self, visible):
        self.distance_label.setVisible(bool(visible))
        for button in self.distance_buttons.values():
            button.setVisible(bool(visible))

    def _set_view_distance(self, distance_cm):
        if self.index is None:
            return
        cm = float(distance_cm)
        if self.view_distance_cm is not None and abs(float(self.view_distance_cm) - cm) < 0.5:
            return
        self.view_distance_cm = cm
        for value, button in self.distance_buttons.items():
            button.setChecked(abs(float(value) - cm) < 0.5)
        keep = self.sample
        self._refresh_disk_view(prefer_sample=keep)

    def _view_distance(self):
        if self.view_distance_cm is not None:
            return float(self.view_distance_cm)
        distances = distances_in_index(self.index or {})
        if distances:
            return float(distances[0])
        try:
            return float((self.index or {}).get("distance_cm", 2.0))
        except (TypeError, ValueError):
            return 2.0

    def _active_samples(self):
        """Sample records for the distance currently shown."""
        index = self.index or {}
        distances = distances_in_index(index)
        if len(distances) > 1:
            return distance_slice(index, self._view_distance()).get("samples") or {}
        return index.get("samples") or {}

    def _active_technical_path(self):
        index = self.index or {}
        distances = distances_in_index(index)
        if len(distances) > 1:
            return distance_slice(index, self._view_distance()).get("technical_container")
        return index.get("technical_container")

    def _refresh_disk_view(self, prefer_sample=None):
        index = self.index or {}
        samples = self._active_samples()
        available = [False] * SAMPLE_COUNT
        for position in TECHNICAL_AT_POSITION:
            available[position] = self._technical_source() is not None
        for key, record in samples.items():
            position = int(record.get("position", int(key) + DISK_OFFSET))
            if 0 <= position < SAMPLE_COUNT and find_session(self._config(), record) is not None:
                available[position] = True
        self.disk.selected = None
        self.disk.set_available(available)
        i0 = index.get("i0_background") or {}
        slice_i0 = None
        if len(distances_in_index(index)) > 1:
            slice_i0 = distance_slice(index, self._view_distance()).get("technical_i0") or {}
            if isinstance(slice_i0, dict) and slice_i0.get("rate") is not None:
                i0 = slice_i0
        i0_text = (
            "   I0 %.4g ROI/s (%g s, beamstop in)" % (float(i0["rate"]), float(i0.get("seconds", 0)))
            if i0.get("rate") is not None else "   I0: none stored"
        )
        cm = self._view_distance()
        self.title.setText(
            "%s   created %s   %g cm   %d sample(s)%s"
            % (index.get("disk_id"), index.get("created", "?"), cm, len(samples), i0_text)
        )
        self.setWindowTitle("Data Viewer — %s (%g cm)" % (index.get("disk_id"), cm))
        lines = []
        for key in sorted(samples, key=lambda k: int(k)):
            record = samples[key]
            lines.append("%s: %s" % (record.get("sample", "Sample_%s" % key), record.get("status", "?")))
        self.info.setText("\n".join(lines) if lines else "No samples at %g cm" % cm)
        first = None
        if prefer_sample is not None and str(prefer_sample) in samples:
            if find_session(self._config(), samples[str(prefer_sample)]) is not None:
                first = str(prefer_sample)
        if first is None:
            first = next(
                (k for k in sorted(samples, key=lambda k: int(k)) if samples[k].get("status") == "done"),
                None,
            )
        if first is None:
            first = next(
                (
                    k
                    for k in sorted(samples, key=lambda k: int(k))
                    if find_session(self._config(), samples[k]) is not None
                ),
                None,
            )
        if first is not None:
            self.show_sample(int(first))
        else:
            self.sample = None
            self.session_path = None
            self._clear_map("Click a sample")
            self._clear_frame("")

    def _config(self):
        return getattr(self.owner, "config", None)

    def _any_session(self):
        for record in self._active_samples().values():
            path = find_session(self._config(), record)
            if path is not None:
                return path
        return None

    def _technical_source(self):
        """A session's technical snapshot, or the run's technical container itself."""
        path = self._any_session()
        if path is not None:
            return path
        tech = self._active_technical_path()
        if tech and Path(tech).is_file():
            return Path(tech)
        if tech:
            from difra.gui.main_window_ext.technical.disk_index import data_root

            for hit in (data_root(self._config()) / "archive" / "technical").rglob(Path(tech).name):
                return hit
        return None

    # ---- disk clicks ---------------------------------------------------------------

    def _on_disk_pick(self, position):
        if position == EMPTY_INDEX:
            self.show_technical("EMPTY")
            return
        if position in TECHNICAL_AT_POSITION:
            self.show_technical(TECHNICAL_AT_POSITION[position])
        else:
            self.show_sample(position - DISK_OFFSET)

    def _on_scan_pick(self, row):
        if self.sample is not None:
            self.show_sample(self.sample, version=int(row))

    def _fill_scan_pick(self, record, version):
        """0 = the current scan; k = history entry k-1 (newest first). Always keeps toolbar width."""
        history = list(reversed(record.get("history") or [])) if record else []
        self.scan_pick.blockSignals(True)
        self.scan_pick.clear()
        self.scan_pick.addItem("Current scan%s" % ("  (redone %s)" % record["redone"] if record.get("redone") else ""))
        for entry in history:
            self.scan_pick.addItem("BAD SCAN  %s" % (entry.get("marked_bad") or entry.get("session_file") or "?"))
        self.scan_pick.setCurrentIndex(version)
        self.scan_pick.setEnabled(True)
        self.scan_pick.blockSignals(False)
        return history

    def _reset_scan_pick(self):
        """Placeholder so Dark / BG / … do not hide the combo and nudge the toolbar."""
        self.scan_pick.blockSignals(True)
        self.scan_pick.clear()
        self.scan_pick.addItem("—")
        self.scan_pick.setEnabled(False)
        self.scan_pick.blockSignals(False)

    def _clear_points_bar(self):
        while self.point_row.count():
            item = self.point_row.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self.point_row.addWidget(QLabel("Points:"))
        self.point_row.addStretch(1)

    def show_sample(self, n, version=0):
        record = self._active_samples().get(str(n))
        history = self._fill_scan_pick(record or {}, 0)
        version = int(version or 0)
        if version > len(history):
            version = 0
        shown = history[version - 1] if version else record
        self.scan_pick.setCurrentIndex(version)
        path = find_session(self._config(), shown) if shown else None
        if path is None:
            self._clear_map("Sample_%d: no data at %g cm" % (n, self._view_distance()))
            self._clear_frame("")
            return
        self.sample = n
        self.sample_label = (record.get("sample") or "Sample_%d" % n) + ("  [BAD SCAN]" if version else "")
        self._current = ("sample", n)
        self.session_path = path
        self.disk.selected = n + DISK_OFFSET
        self.disk.update()
        try:
            with _open_h5(path) as handle:
                self._load_photo(handle)
                self._load_points(handle)
                self._draw_map(handle)
        except Exception as exc:
            logger.warning("Disk Viewer could not read %s", path, exc_info=True)
            self._clear_map("Could not read %s: %s" % (Path(path).name, exc))
            return
        if version:
            status = "BAD SCAN, marked %s%s" % (
                shown.get("marked_bad", "?"), "; %s" % shown["was"] if shown.get("was") else "")
        else:
            status = record.get("status", "?")
            if history:
                status += "; redone, %d earlier scan(s) marked bad" % len(history)
        try:
            with _open_h5(path) as handle:
                details = self._i0_bg_lines(self._map_group(handle))
        except Exception:
            details = []
        self.info.setText(
            "%s   (%s)   %g cm\n%s\n%d point(s)%s\n%s"
            % (record.get("sample"), status, self._view_distance(), Path(path).name, len(self.points),
               ("\n" + "\n".join(details)) if details else "", self._technical_t_text())
        )
        if self.points:
            self.show_point(0)
        else:
            self._clear_frame("No measured points in this session")

    def investigate_in_main(self):
        """This sample at the detector, its saved map in the main panel (the only hardware this window moves)."""
        panel = getattr(self.owner, "transmission_map_window", None)
        current = getattr(self, "_current", None)
        if panel is None or self.index_file is None or current is None or current[0] != "sample":
            QMessageBox.information(self, "Data Viewer", "Click a measured sample first.")
            return
        position = int(
            (self._active_samples().get(str(self.sample)) or {}).get(
                "position", self.sample + DISK_OFFSET
            )
        )
        panel.disk_index_file = self.index_file
        panel._show_sample_image(position)
        window = self.owner.window() if hasattr(self.owner, "window") else self.owner
        window.raise_()
        window.activateWindow()

    def _load_technical_photo(self, kind):
        """Camera image of Background / Empty / AgBh saved by Scan Disk beside the index."""
        path = ((self.index or {}).get("technical_images") or {}).get(kind)
        if not path or not Path(path).is_file():
            self.photo.clear()
            self.photo.setText("No photo of %s\n(saved from the next Scan Disk on)" % TECHNICAL_TITLES[kind])
            return
        import cv2

        image = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if image is None:
            self.photo.clear()
            self.photo.setText("No photo")
            return
        self._show_rgb(image[..., ::-1])

    def _load_photo(self, handle):
        data = handle.get("entry/images/img_001/data")
        if data is None:
            self.photo.clear()
            self.photo.setText("No photo")
            return
        self._show_rgb(np.asarray(data[()], dtype=np.uint8))

    def _show_rgb(self, image):
        image = np.ascontiguousarray(np.asarray(image, dtype=np.uint8))
        if image.ndim != 3 or image.shape[2] < 3:
            self.photo.clear()
            self.photo.setText("No photo")
            return
        image = np.ascontiguousarray(image[..., :3])
        height, width = image.shape[:2]
        qimage = QImage(image.data, width, height, 3 * width, QImage.Format_RGB888).copy()
        self.photo.setPixmap(
            QPixmap.fromImage(qimage).scaled(self.photo.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
        )

    @staticmethod
    def _read_points(handle):
        """[(measurement id, x mm, y mm, transmission % or None)] in measurement order."""
        points = []
        group = handle.get("entry/measurements")
        if group is None:
            return points
        for pt_id in sorted(group.keys()):
            point = group[pt_id]
            meas_ids = sorted(point.keys())
            if not meas_ids:
                continue
            meas = point[meas_ids[-1]]
            x = meas.attrs.get("stage_x_mm")
            y = meas.attrs.get("stage_y_mm")
            if x is None or y is None:
                coords = handle.get("entry/points/%s" % pt_id)
                xy = coords.attrs.get("physical_coordinates_mm") if coords is not None else None
                if xy is None:
                    continue
                x, y = float(xy[0]), float(xy[1])
            # Transmission vs this sample's I0. Older points only have transmission_used.
            t = meas.attrs.get("transmission_point", meas.attrs.get("transmission_t2", meas.attrs.get("transmission_used")))
            points.append((pt_id, float(x), float(y), None if t is None else 100.0 * float(t)))
        return points

    def _load_points(self, handle):
        self.points = self._read_points(handle)
        self._clear_points_bar()
        # Drop the trailing stretch, insert buttons, stretch again.
        stretch = self.point_row.takeAt(self.point_row.count() - 1)
        del stretch
        for i, (_pt, _x, _y, t) in enumerate(self.points):
            text = "%d" % (i + 1)
            if t is not None:
                text += "  (T %.1f%%)" % t
            button = QPushButton(text)
            button.clicked.connect(lambda _c=False, k=i: self.show_point(k))
            self.point_row.addWidget(button)
        self.point_row.addStretch(1)

    # ---- map ------------------------------------------------------------------------

    def _set_map_kind(self, kind):
        self.map_kind = kind
        self.map_range.switch(kind)
        self._redraw_map()

    def _redraw_map(self):
        current = getattr(self, "_current", None)
        if current is not None and current[0] == "technical":
            self.show_technical(current[1])  # the centre panel holds the technical image
            return
        if current is not None and current[0] == "i0":
            self.show_i0()
            return
        if self.session_path is not None:
            with _open_h5(self.session_path) as handle:
                self._draw_map(handle)

    def _clear_map(self, text):
        self.map_ax.clear()
        self.map_ax.set_axis_off()
        self.map_ax.text(0.5, 0.5, text, ha="center", va="center", transform=self.map_ax.transAxes)
        self.map_canvas.draw_idle()

    @staticmethod
    def _i0_bg_lines(group):
        """Text lines describing the I0 and background stored with a sample's map."""
        if group is None:
            return []
        attrs = group.attrs
        lines = []
        mode = _text(attrs.get("i0_mode", ""))
        if "background" in mode:
            lines.append(
                "I0: Background, %.4g ROI/s (%g s, beamstop in, %s)"
                % (float(attrs.get("i0_rate_counts_per_s", np.nan)), float(attrs.get("i0_measure_s", np.nan)),
                   _text(attrs.get("i0_measured_at", ""))[11:16])
            )
        elif mode:
            lines.append("I0: %s, cell X %.2f Y %.2f (ROI %.4g per %g s)" % (
                mode, float(attrs.get("i0_x_mm", np.nan)), float(attrs.get("i0_y_mm", np.nan)),
                float(attrs.get("i0_roi_sum", np.nan)), float(attrs.get("exposure_s", np.nan))))
        if "i0_background" in group and "background" not in mode:
            lines.append("(a Background I0 was also measured, not used for T)")
        if "map_background" in group:
            bg = group["map_background"].attrs
            lines.append(
                "BG: map I0 cell X %.2f Y %.2f, %g s, beamstop out (T there %s)"
                % (float(bg.get("x_mm", np.nan)), float(bg.get("y_mm", np.nan)), float(bg.get("seconds", np.nan)),
                   "%.1f %%" % (100 * float(bg["t_fraction_at_spot"]))
                   if np.isfinite(float(bg.get("t_fraction_at_spot", np.nan))) else "taken as 100 %")
            )
        else:
            lines.append("BG: technical BACKGROUND")
        return lines

    def _i0_source(self):
        """A session holding the I0 frame: the shown sample's, else any sample's on this disk."""
        candidates = []
        if self.session_path is not None:
            candidates.append(self.session_path)
        for record in self._active_samples().values():
            path = find_session(self._config(), record)
            if path is not None and path not in candidates:
                candidates.append(path)
        for path in candidates:
            try:
                with _open_h5(path) as handle:
                    group = self._map_group(handle)
                    if group is not None and "i0_background" in group:
                        return path
            except Exception:
                continue
        return None

    def show_i0(self):
        """The I0 frame (counts/s, Background position, beamstop in) large, with its details."""
        self._mirror_overlay = None
        self._reset_scan_pick()
        self._clear_points_bar()
        self.points = []
        path = self._i0_source()
        self._current = ("i0", None)
        if path is None:
            i0 = (self.index or {}).get("i0_background") or {}
            text = ("No I0 frame stored for this disk (measured before I0 frames were saved)."
                    if not i0 else "I0 %.4g ROI/s (%g s) is in the index, but no session holds its frame."
                    % (float(i0.get("rate", np.nan)), float(i0.get("seconds", np.nan))))
            self._clear_map(text)
            self._clear_frame(text)
            return
        with _open_h5(path) as handle:
            group = self._map_group(handle)["i0_background"]
            image = np.asarray(group["rate_image"][()], dtype=float) if "rate_image" in group else None
            attrs = {k: group.attrs[k] for k in group.attrs}
        rate = float(attrs.get("roi_rate_counts_per_s", np.nan))
        title = "I0  %s position, beamstop in, %g s  (ROI %.4g counts/s)" % (
            _text(attrs.get("position", "Background")), float(attrs.get("seconds", np.nan)), rate)
        self.disk.selected = 0
        self.disk.update()
        self.info.setText(
            "I0 (for T %%)\n%.5g ROI counts/s\n%g s in %d frames, beamstop in\nat X %.2f Y %.2f, %s\n%s\nfrom %s"
            % (rate, float(attrs.get("seconds", np.nan)), int(attrs.get("frames", 0) or 0),
               float(attrs.get("x_mm", np.nan)), float(attrs.get("y_mm", np.nan)), _text(attrs.get("time", "")),
               "used for T %" if bool(attrs.get("used_for_t", True)) else "stored, not used for T %",
               Path(path).name)
        )
        if image is None:
            self._clear_map("The I0 frame itself is not stored; details only")
            self._clear_frame("")
            return
        self._draw_technical_large(image, title)
        self._draw_frame(image, title, [])

    def _map_group(self, handle):
        ana = handle.get("entry/analytical_measurements")
        if ana is None:
            return None
        for key in sorted(ana.keys()):
            group = ana[key]
            if _text(group.attrs.get("analysis_type", "")) == "transmission_map" and "transmission_map" in group:
                return group["transmission_map"]
        return None

    def _technical_t_text(self):
        """The technical I0 rates (beamstop in) stored in the disk index."""
        index = self.index or {}
        i0 = index.get("technical_i0") or {}
        if not i0:
            return "Technical I0s: not measured for this disk"
        rates = ", ".join(
            "%s %.4g" % (TECHNICAL_TITLES.get(kind, kind), float((i0.get(kind) or {}).get("rate", np.nan)))
            for kind in ("BACKGROUND", "EMPTY", "AGBH") if kind in i0
        )
        line = "Technical I0 (ROI/s, beamstop in): %s" % rates
        agbh_t = self._agbh_i0_transmission()
        if agbh_t is not None:
            line += "\nAgBh transmission %.1f %% (AgBh I0 ÷ Empty I0)" % (100.0 * agbh_t)
        return line

    def _agbh_i0_transmission(self):
        """AgBh transmission: beamstop-in I0 at the AgBh centre ÷ beamstop-in I0 at the Empty centre."""
        index = self.index or {}
        stored = index.get("agbh_transmission")
        try:
            stored = float(stored)
        except (TypeError, ValueError):
            stored = None
        if stored is not None and stored > 0:
            return stored
        i0 = index.get("technical_i0") or {}
        agbh = (i0.get("AGBH") or {}).get("rate")
        empty = (i0.get("EMPTY") or {}).get("rate")
        try:
            agbh, empty = float(agbh), float(empty)
        except (TypeError, ValueError):
            return None
        if agbh <= 0 or empty <= 0:
            return None
        return agbh / empty

    @staticmethod
    def _plot_circle(ax, cx, cy, radius, color="lime", lw=1.6, ls="-"):
        """Circle outline via line plot (avoids matplotlib patch/Bezier native crashes)."""
        if radius <= 0:
            return
        t = np.linspace(0.0, 2.0 * np.pi, 129)
        ax.plot(cx + radius * np.cos(t), cy + radius * np.sin(t), color=color, lw=lw, ls=ls)

    def _draw_map(self, handle):
        group = self._map_group(handle)
        if group is None:
            self._clear_map("No transmission map stored for this sample")
            return
        xs = np.asarray(group["x_mm"][()], dtype=float)
        ys = np.asarray(group["y_mm"][()], dtype=float)
        key = "transmission_percent" if self.map_kind == "trans" else "roi_sum"
        data = np.asarray(group[key][()], dtype=float)
        self.map_fig.clear()
        self.map_ax = self.map_fig.add_subplot(111)
        dx = abs(xs[1] - xs[0]) if xs.size > 1 else 0.1
        dy = abs(ys[1] - ys[0]) if ys.size > 1 else dx
        extent = [xs[0] - dx / 2, xs[-1] + dx / 2, ys[0] - dy / 2, ys[-1] + dy / 2]
        from difra.gui.main_window_ext.technical.transmission_map_window import map_cmap

        vmin, vmax = self.map_range.limits(data)
        cmap = map_cmap(self.map_cmap.currentText())
        cmap.set_bad("black")
        self.map_ax.set_facecolor("black")
        image = self.map_ax.imshow(
            data, origin="lower", extent=extent, cmap=cmap, vmin=vmin, vmax=max(vmax, vmin + 1e-9),
            interpolation="nearest", aspect="equal",
        )
        labels = {"trans": ("T %", "T %  (vs this sample's I0)"), "roi": ("ROI sum", "ROI sum")}
        bar_label, map_title = labels.get(self.map_kind, labels["roi"])
        self.map_fig.colorbar(image, ax=self.map_ax, fraction=0.046, pad=0.04).set_label(bar_label)
        attrs = {k: group.attrs[k] for k in group.attrs}
        # Draw overlays with plot() lines, not Circle/Rectangle patches: patch extrema
        # can native-crash (0xc06d007f) when MKL/BLAS DLLs are missing (portable exe).
        if all("sides_%s" % k in attrs for k in ("left", "right", "bottom", "top", "cx", "cy")):
            cx, cy = float(attrs["sides_cx"]), float(attrs["sides_cy"])
            radius = 0.25 * (
                abs(float(attrs["sides_right"]) - float(attrs["sides_left"]))
                + abs(float(attrs["sides_top"]) - float(attrs["sides_bottom"]))
            )
            self._plot_circle(self.map_ax, cx, cy, radius, color="lime", lw=1.6)
            from difra.gui.main_window_ext.technical.distance_settings import map_inner_pixels

            inner = radius - map_inner_pixels(self._config()) * dx
            if inner > 0:
                self._plot_circle(self.map_ax, cx, cy, inner, color="lime", lw=1.6, ls="--")
        if "i0_x_mm" in attrs and "i0_y_mm" in attrs:
            x0 = float(attrs["i0_x_mm"]) - dx / 2
            y0 = float(attrs["i0_y_mm"]) - dy / 2
            self.map_ax.plot(
                [x0, x0 + dx, x0 + dx, x0, x0],
                [y0, y0, y0 + dy, y0 + dy, y0],
                color="lime", lw=1.6, ls="--",
            )
        for i, (_pt, x, y, _t) in enumerate(self.points):
            self.map_ax.plot(x, y, "o", color="cyan", markersize=7, markeredgecolor="black")
            self.map_ax.annotate(str(i + 1), (x, y), color="cyan", fontsize=9, xytext=(5, 5), textcoords="offset points")
        sample = getattr(self, "sample_label", "") if self.sample is not None else ""
        self.map_ax.set_title("%s  %s" % (sample, map_title))
        self.map_ax.set_xlabel("X (mm)")
        self.map_ax.set_ylabel("Y (mm)")
        self.map_canvas.draw_idle()

    def _on_map_click(self, event):
        if event.inaxes is not self.map_ax or event.xdata is None or not self.points:
            return
        distances = [np.hypot(x - event.xdata, y - event.ydata) for _p, x, y, _t in self.points]
        best = int(np.argmin(distances))
        if distances[best] < 0.6:
            self.show_point(best)

    # ---- frames and I(q) -------------------------------------------------------------

    def _set_corrected(self, corrected):
        # Raw counts and BG-corrected counts/s need different limits: each view keeps its own.
        limits = self.__dict__.setdefault("_frame_limits_by_view", {})
        limits[self.view_corrected] = (self.frame_vmin.text(), self.frame_vmax.text())
        self.view_corrected = bool(corrected)
        low, high = limits.get(self.view_corrected, ("", ""))
        self.frame_vmin.setText(low)
        self.frame_vmax.setText(high)
        self._redraw_current()

    def _set_lower_kind(self, kind):
        self.lower_kind = kind
        self._redraw_current()

    def _on_combine_toggled(self, on):
        self._sync_smooth_combine()
        self._redraw_current()

    def _sync_smooth_combine(self):
        """Smooth combine only applies while Combine I(q) is on and Fill gap is off."""
        allowed = self.combine_iq.isChecked() and not self._fill_gap_on()
        self.smooth_combine.setEnabled(allowed)

    def _sync_saxs_waxs(self):
        """SAXS/WAXS needs both distances, and it is not the filled single-detector view."""
        distances = distances_in_index(self.index or {})
        self.saxs_waxs.setEnabled(len(distances) > 1 and not self._fill_gap_on())

    def _saxs_waxs_on(self):
        return bool(getattr(self, "saxs_waxs", None) and self.saxs_waxs.isEnabled() and self.saxs_waxs.isChecked())

    def _on_fill_gap_toggled(self, on):
        self.combine_iq.setEnabled(not bool(on))
        self._sync_smooth_combine()
        self._sync_saxs_waxs()
        self._redraw_current()

    def _open_gap_fill_settings(self):
        dialog = GapFillSettingsDialog(self, self.gap_fill, self._gap_fill_score_inputs)
        dialog.exec_()

    def _fill_gap_on(self):
        return bool(getattr(self, "fill_gap", None) and self.fill_gap.isChecked())

    def _gap_fill_score_inputs(self):
        """(masked_frame, cx, cy) for the current sample point, or None."""
        current = getattr(self, "_current", None)
        if current is None or current[0] != "point" or self.session_path is None:
            return None
        k = current[1]
        if not (0 <= k < len(self.points)):
            return None
        pt_id = self.points[k][0]
        with _open_h5(self.session_path) as handle:
            point = handle["entry/measurements/%s" % pt_id]
            meas = point[sorted(point.keys())[-1]]
            frame = self._point_frame(meas)
            if frame is None:
                return None
            return self._gap_fill_masked(handle, frame)

    def _gap_fill_masked(self, handle, frame):
        """Mask the gap (+ pad) and return (masked, cx, cy) from the primary PONI."""
        from difra.gui.main_window_ext.technical.bad_pixel_mask import combine_gap_px, set_combine_gap
        from difra.gui.main_window_ext.technical.gap_fill import beam_centre_px, mask_gap

        set_combine_gap(self._config())
        pad = int(self.gap_fill["pad"]) if self.gap_fill.get("widen") else 0
        masked = mask_gap(frame, combine_gap_px(), pad_px=pad)
        poni = self._poni(handle, "PRIMARY")
        if not poni:
            return None
        cx, cy = beam_centre_px(poni)
        return masked, cx, cy

    def _auto_best_gap_angle(self, handle, frame):
        """Set gap_fill angle from ring scoring on this point's masked frame. Returns angle or None."""
        from difra.gui.main_window_ext.technical.gap_fill import find_best_angle

        inputs = self._gap_fill_masked(handle, frame)
        if inputs is None:
            return None
        masked, cx, cy = inputs
        angle, _score = find_best_angle(
            masked, cx, cy, float(self.gap_fill["outer"]), float(self.gap_fill["inner"])
        )
        if angle is None:
            return None
        self.gap_fill["angle"] = float(angle)
        return float(angle)

    def _gap_fill_frame(self, handle, frame):
        """Mirror-fill the masked gap strip; None if PONI / frame missing."""
        from difra.gui.main_window_ext.technical.gap_fill import fill_dark_by_mirrors

        inputs = self._gap_fill_masked(handle, frame)
        if inputs is None:
            return None
        masked, cx, cy = inputs
        filled, _used = fill_dark_by_mirrors(masked, cx, cy, self.gap_fill["angle"])
        return filled

    def _filled_wide_iq(self, handle, filled):
        from difra.gui.main_window_ext.technical.agbh_20mm_poni import _ai_from_poni, _integrate_iq
        from difra.gui.main_window_ext.technical.bad_pixel_mask import combined_bad_mask
        from difra.gui.main_window_ext.technical.gap_fill import wide_poni_text

        poni = self._poni(handle, "PRIMARY")
        if not poni:
            return []
        height, width = np.asarray(filled).shape[:2]
        try:
            self._apply_disk_iq_bin_width()
            q, intensity, _note = _integrate_iq(
                _ai_from_poni(wide_poni_text(poni, height, width)),
                np.asarray(filled, dtype=float),
                mask=combined_bad_mask(self._config()),
            )
        except Exception:
            logger.debug("Disk Viewer filled-wide I(q) failed", exc_info=True)
            return []
        return [("FILLED WIDE", q, intensity)]

    def _filled_wide_cake(self, handle, filled):
        from difra.gui.main_window_ext.technical.agbh_20mm_poni import _ai_from_poni
        from difra.gui.main_window_ext.technical.bad_pixel_mask import combined_bad_mask
        from difra.gui.main_window_ext.technical.cake import integrate_cake
        from difra.gui.main_window_ext.technical.gap_fill import wide_poni_text

        poni = self._poni(handle, "PRIMARY")
        if not poni:
            return []
        height, width = np.asarray(filled).shape[:2]
        try:
            self._apply_disk_iq_bin_width()
            cake = integrate_cake(
                _ai_from_poni(wide_poni_text(poni, height, width)),
                np.asarray(filled, dtype=float),
                mask=combined_bad_mask(self._config()),
            )
        except Exception:
            logger.debug("Disk Viewer filled-wide cake failed", exc_info=True)
            return []
        if cake is None:
            return []
        return [("FILLED WIDE",) + tuple(cake)]

    def _redraw_current(self):
        current = getattr(self, "_current", None)
        if current is None:
            return
        if current[0] == "point":
            self.show_point(current[1])
        elif current[0] == "technical":
            self.show_technical(current[1])
        elif current[0] == "i0":
            self.show_i0()

    def _clear_frame(self, text):
        self._mirror_overlay = None
        self.frame_ax.clear()
        self.iq_ax.clear()
        self.frame_ax.set_axis_off()
        self.frame_ax.text(0.5, 0.5, text, ha="center", va="center", transform=self.frame_ax.transAxes)
        self.frame_canvas.draw_idle()

    def _update_bright_mirror_overlay(self, handle, frame):
        """Set _mirror_overlay to the brighter of angle / angle+90°, or clear it."""
        self._mirror_overlay = None
        if not (getattr(self, "bright_mirror", None) and self.bright_mirror.isChecked()):
            return
        if frame is None:
            return
        from difra.gui.main_window_ext.technical.gap_fill import brighter_mirror_angle, find_best_angle

        inputs = self._gap_fill_masked(handle, frame)
        if inputs is None:
            return
        masked, cx, cy = inputs
        if not self._fill_gap_on():
            best, _score = find_best_angle(
                masked, cx, cy, float(self.gap_fill["outer"]), float(self.gap_fill["inner"])
            )
            if best is not None:
                self.gap_fill["angle"] = float(best)
        chosen, _m0, _m1 = brighter_mirror_angle(
            masked,
            cx,
            cy,
            self.gap_fill["angle"],
            outer_r=float(self.gap_fill["outer"]),
            inner_r=float(self.gap_fill["inner"]),
        )
        self._mirror_overlay = (cx, cy, float(chosen))

    def show_point(self, k):
        if not (0 <= k < len(self.points)) or self.session_path is None:
            return
        self._current = ("point", k)
        pt_id, x, y, t = self.points[k]
        self._mirror_overlay = None
        with _open_h5(self.session_path) as handle:
            point = handle["entry/measurements/%s" % pt_id]
            meas = point[sorted(point.keys())[-1]]
            frame, curves, cakes, fill_on, fill_angle = self._load_point_display(handle, meas)
        self._draw_frame(frame, self._point_caption(k, x, y, t, fill_on, fill_angle), curves, cakes)

    def _load_point_display(self, handle, meas):
        """Frame, I(q), cakes for the toggles on screen. Also sets the bright-mirror overlay."""
        fill_on = self._fill_gap_on()
        fill_angle = None
        frame = self._point_frame(meas)
        raw_for_line = frame
        if fill_on and frame is not None:
            best = self._auto_best_gap_angle(handle, frame)
            filled = self._gap_fill_frame(handle, frame)
            if filled is not None:
                frame = filled
                curves = self._filled_wide_iq(handle, frame)
                cakes = self._filled_wide_cake(handle, frame) if self.lower_kind == "cake" else None
                if best is not None:
                    fill_angle = best
            else:
                curves = self._point_iq(handle, meas)
                cakes = self._point_cakes(handle, meas) if self.lower_kind == "cake" else None
                fill_on = False
        else:
            curves = self._point_iq(handle, meas)
            cakes = self._point_cakes(handle, meas) if self.lower_kind == "cake" else None
        self._update_bright_mirror_overlay(handle, raw_for_line)
        return frame, curves, cakes, fill_on, fill_angle

    def _point_caption(self, k, x, y, t, fill_on, fill_angle, extra="", mention_line=True):
        mode = "BG-corrected" if self.view_corrected else "raw"
        if fill_on:
            mode = "%s, gap filled @ %.0f°" % (mode, float(fill_angle if fill_angle is not None else self.gap_fill["angle"]))
        if mention_line and self._mirror_overlay is not None:
            mode = "%s, bright line %.0f°" % (mode, self._mirror_overlay[2])
        if extra:
            mode = "%s, %s" % (mode, extra)
        return "%s  point %d  (X %.2f, Y %.2f)%s  %s" % (
            getattr(self, "sample_label", "Sample_%s" % self.sample), k + 1, x, y,
            "" if t is None else "  T %.1f%%" % t,
            mode,
        )

    def _point_cakes(self, handle, meas):
        """[(alias, q, chi, intensity[chi, q])]: stored cakes, else worked out from the stored frames."""
        cakes = []
        key = "cake_bg_corrected" if self.view_corrected else "cake_raw"
        for alias, role in (("PRIMARY", "det_primary"), ("SECONDARY", "det_secondary")):
            group = meas.get("%s/%s" % (role, key))
            if group is not None and all(name in group for name in ("q", "chi", "intensity")):
                cakes.append((alias, np.asarray(group["q"][()]), np.asarray(group["chi"][()]),
                              np.asarray(group["intensity"][()], dtype=float)))
                continue
            image = None
            if self.view_corrected:
                if role in meas and "bg_corrected_signal" in meas[role]:
                    image = meas[role]["bg_corrected_signal"][()]
            elif role in meas and "processed_signal" in meas[role]:
                image = meas[role]["processed_signal"][()]
            if image is not None:
                computed = self._cake(handle, alias, image)
                if computed is not None:
                    cakes.append((alias + " (computed)",) + tuple(computed))
        return cakes

    def _cake(self, handle, alias, image):
        from difra.gui.main_window_ext.technical.agbh_20mm_poni import _ai_from_poni
        from difra.gui.main_window_ext.technical.bad_pixel_mask import chip_bad_mask
        from difra.gui.main_window_ext.technical.cake import integrate_cake

        poni = self._poni(handle, alias)
        if not poni:
            return None
        try:
            self._apply_disk_iq_bin_width()
            return integrate_cake(_ai_from_poni(poni), image, mask=chip_bad_mask(alias, self._config()))
        except Exception:
            logger.debug("Disk Viewer cake failed for %s", alias, exc_info=True)
            return None

    def _point_frame(self, meas):
        view = meas.get("combined_view")
        key = "bg_corrected" if self.view_corrected else "raw"
        if view is not None and key in view:
            return np.asarray(view[key][()], dtype=float)
        if self.view_corrected:
            return None
        return self._combine(meas)

    def _combine(self, group):
        from difra.gui.main_window_ext.technical.map_stage import _combine_chips

        try:
            primary = np.asarray(group["det_primary/processed_signal"][()], dtype=float)
            secondary = np.asarray(group["det_secondary/processed_signal"][()], dtype=float)
        except KeyError:
            return None
        return _combine_chips(primary, secondary)

    def _point_iq(self, handle, meas):
        curves = []
        key = "iq_bg_corrected" if self.view_corrected else "iq_raw"
        for alias, role in (("PRIMARY", "det_primary"), ("SECONDARY", "det_secondary")):
            group = meas.get("%s/%s" % (role, key))
            if group is not None and "q" in group and group["q"].shape[0] > 1:
                curves.append((alias, np.asarray(group["q"][()]), np.asarray(group["intensity"][()])))
                continue
            # Not stored (older sessions): work it out from the stored frame.
            image = None
            if self.view_corrected:
                if role in meas and "bg_corrected_signal" in meas[role]:
                    image = meas[role]["bg_corrected_signal"][()]
            elif role in meas and "processed_signal" in meas[role]:
                image = meas[role]["processed_signal"][()]
            if image is not None:
                computed = self._integrate(handle, alias, image)
                if computed is not None:
                    curves.append((alias + " (computed)", computed[0], computed[1]))
        return curves

    def _poni(self, handle, alias):
        group = handle.get("entry/technical/poni")
        if group is None:
            return None
        for key in group.keys():
            if alias.lower() in key.lower():
                item = group[key]
                value = item[()] if isinstance(item, h5py.Dataset) else None
                if value is not None:
                    return _text(value)
        return None

    def _apply_disk_iq_bin_width(self):
        """Use this disk's (or toggle) distance for I(q) bin width (setup iq_bin_width_by_distance_cm)."""
        from difra.gui.main_window_ext.technical.agbh_20mm_poni import set_iq_bin_width

        override = getattr(self, "_iq_distance_override", None)
        if override is not None:
            distance = override
        else:
            distance = self._view_distance() if self.index is not None else (self.index or {}).get("distance_cm")
        set_iq_bin_width(self._config(), distance)

    def _integrate(self, handle, alias, image):
        from difra.gui.main_window_ext.technical.agbh_20mm_poni import _ai_from_poni, _integrate_iq
        from difra.gui.main_window_ext.technical.bad_pixel_mask import chip_bad_mask

        poni = self._poni(handle, alias)
        if not poni:
            return None
        try:
            self._apply_disk_iq_bin_width()
            q, intensity, _note = _integrate_iq(
                _ai_from_poni(poni), np.asarray(image, dtype=float), mask=chip_bad_mask(alias, self._config())
            )
        except Exception:
            logger.debug("Disk Viewer I(q) failed for %s", alias, exc_info=True)
            return None
        return q, intensity

    def show_technical(self, kind):
        self._mirror_overlay = None
        self._reset_scan_pick()
        self._clear_points_bar()
        self.points = []
        path = self._technical_source()
        if path is None:
            self._clear_frame("No technical data found for this disk")
            return
        self._current = ("technical", kind)
        note = ""
        with _open_h5(path) as handle:
            event = self._technical_event(handle, kind)
            if event is None:
                self._clear_frame("No %s in this disk's technical data" % TECHNICAL_TITLES[kind])
                self._clear_map("No %s in this disk's technical data" % TECHNICAL_TITLES[kind])
                return
            chips = self._event_chips(event)
            when = _text(event.attrs.get("timestamp", ""))
            mode = "raw"
            if self.view_corrected and kind == "AGBH":
                corrected, note = self._agbh_bg_corrected(handle, event, chips)
                if corrected is not None:
                    chips = corrected
                    mode = "BG-corrected"
            elif self.view_corrected:
                note = "BG correction is for AgBh; showing raw"
            curves = []
            cakes = [] if self.lower_kind == "cake" else None
            for alias in ("PRIMARY", "SECONDARY"):
                if alias in chips:
                    computed = self._integrate(handle, alias, chips[alias])
                    if computed is not None:
                        curves.append((alias, computed[0], computed[1]))
                    if cakes is not None:
                        cake = self._cake(handle, alias, chips[alias])
                        if cake is not None:
                            cakes.append((alias,) + tuple(cake))
        frame = None
        if "PRIMARY" in chips and "SECONDARY" in chips:
            from difra.gui.main_window_ext.technical.map_stage import _combine_chips

            frame = _combine_chips(chips["PRIMARY"], chips["SECONDARY"])
        self.disk.selected = {"BACKGROUND": 0, "EMPTY": 1, "AGBH": 2}.get(kind)
        self.disk.update()
        self._load_technical_photo(kind)
        self.info.setText(
            "%s (technical, %s)\n%s%s\n%s" % (TECHNICAL_TITLES[kind], mode, Path(path).name,
                                              "\n" + note if note else "", self._technical_t_text())
        )
        title = "%s (technical, %s)  %s" % (TECHNICAL_TITLES[kind], mode, when)
        self._draw_technical_large(frame, title)
        self._draw_frame(frame, title, curves, cakes)

    @staticmethod
    def _technical_event(handle, kind):
        technical = handle.get("entry/technical")
        event = None
        for key in sorted((technical or {}).keys()):
            if key.startswith("tech_evt") and _text(technical[key].attrs.get("type", "")).upper() == kind:
                event = technical[key]
        return event

    @staticmethod
    def _event_chips(event):
        chips = {}
        for alias, role in (("PRIMARY", "det_primary"), ("SECONDARY", "det_secondary")):
            if role in event and "processed_signal" in event[role]:
                chips[alias] = np.asarray(event[role]["processed_signal"][()], dtype=float)
        return chips

    @staticmethod
    def _event_seconds(event):
        """Total exposure of a technical frame: integration time × frames."""
        for role in ("det_primary", "det_secondary"):
            if role in event:
                try:
                    ms = float(event[role].attrs.get("integration_time_ms", 0.0))
                    frames = max(int(event[role].attrs.get("n_frames", 1) or 1), 1)
                except (TypeError, ValueError):
                    continue
                if ms > 0:
                    return ms / 1000.0 * frames
        return None

    @staticmethod
    def _roi_saturated(image, roi):
        """True when the direct beam fills the ROI at the counter limit (no usable ratio)."""
        r0, r1, c0, c1 = roi
        region = np.asarray(image, dtype=float)[r0:r1, c0:c1]
        finite = region[np.isfinite(region)]
        if finite.size == 0:
            return True
        top = float(np.nanmax(image))
        return top > 0 and float(np.mean(finite >= 0.99 * top)) > 0.2

    def _ratio_floor_t(self, agbh_image, bg_image, block=8, percentile=5.0):
        """T from the frames themselves: AgBh = T × Background + scattering (≥ 0), so the
        lowest AgBh ÷ Background ratios approach T. Counts are summed in block×block
        squares first (less noise); saturated, empty and bad pixels are left out."""
        from difra.gui.main_window_ext.technical.bad_pixel_mask import combined_bad_mask

        a = np.asarray(agbh_image, dtype=float)
        b = np.asarray(bg_image, dtype=float)
        cap = float(np.nanmax([np.nanmax(a), np.nanmax(b)]))
        ok = np.isfinite(a) & np.isfinite(b) & (b > 0) & (a < 0.99 * cap) & (b < 0.99 * cap)
        bad = combined_bad_mask(self._config())
        if bad is not None and bad.shape == ok.shape:
            ok &= ~bad
        height, width = (a.shape[0] // block) * block, (a.shape[1] // block) * block

        def _sum(x):
            return x[:height, :width].reshape(height // block, block, width // block, block).sum(axis=(1, 3))

        sums_a = _sum(np.where(ok, a, 0.0))
        sums_b = _sum(np.where(ok, b, 0.0))
        filled = _sum(ok.astype(float)) >= 0.9 * block * block
        if np.count_nonzero(filled) < 20:
            return None
        return max(float(np.percentile(sums_a[filled] / sums_b[filled], percentile)), 0.0)

    def _agbh_bg_corrected(self, handle, agbh_event, agbh_chips):
        """AgBh/t − BG/t × T. T is typed, else AgBh I0 ÷ Empty I0 (beamstop in at the centre)."""
        from difra.gui.main_window_ext.technical.distance_settings import roi_for_distance
        from difra.gui.main_window_ext.technical.map_stage import _combine_chips

        bg_event = self._technical_event(handle, "BACKGROUND")
        if bg_event is None:
            return None, "No Background in this disk's technical data: showing raw"
        bg_chips = self._event_chips(bg_event)
        t_agbh = self._event_seconds(agbh_event)
        t_bg = self._event_seconds(bg_event)
        if not t_agbh or not t_bg or any(a not in bg_chips or a not in agbh_chips for a in ("PRIMARY", "SECONDARY")):
            return None, "AgBh or Background exposure/frames missing: showing raw"
        rate = {a: agbh_chips[a] / t_agbh for a in ("PRIMARY", "SECONDARY")}
        bg_rate = {a: bg_chips[a] / t_bg for a in ("PRIMARY", "SECONDARY")}
        typed = _parse_float(self.agbh_t.text())
        if typed is not None:
            transmission = max(typed / 100.0, 0.0)
            how = "typed"
        else:
            i0_t = self._agbh_i0_transmission()
            if i0_t is not None:
                transmission = i0_t
                how = "AgBh I0 ÷ Empty I0, beamstop in at the centre"
                corrected = {a: rate[a] - bg_rate[a] * transmission for a in ("PRIMARY", "SECONDARY")}
                return corrected, "AgBh/t − BG/t × T,  T = %.1f %% (%s)" % (100.0 * transmission, how)
            distance = agbh_event.attrs.get(
                "distance_cm",
                self._view_distance() if self.index is not None else (self.index or {}).get("distance_cm", 2.0),
            )
            roi = roi_for_distance(self._config(), distance)
            r0, r1, c0, c1 = roi
            agbh_image = _combine_chips(agbh_chips["PRIMARY"], agbh_chips["SECONDARY"])
            bg_image = _combine_chips(bg_chips["PRIMARY"], bg_chips["SECONDARY"])
            roi_agbh = float(np.nansum(_combine_chips(rate["PRIMARY"], rate["SECONDARY"])[r0:r1, c0:c1]))
            roi_bg = float(np.nansum(_combine_chips(bg_rate["PRIMARY"], bg_rate["SECONDARY"])[r0:r1, c0:c1]))
            if self._roi_saturated(agbh_image, roi) or self._roi_saturated(bg_image, roi) or roi_bg <= 0:
                # Equal exposures cancel; scale for different ones.
                estimate = self._ratio_floor_t(agbh_image / t_agbh, bg_image / t_bg)
                if estimate is None:
                    transmission = 1.0
                    how = "direct beam saturated and no estimate possible, so 100 %; type AgBh T % to set it"
                else:
                    transmission = estimate
                    how = "direct beam saturated: estimated from the lowest AgBh ÷ Background ratios"
            else:
                transmission = max(roi_agbh / roi_bg, 0.0)
                how = "ROI sum AgBh ÷ Background"
        corrected = {a: rate[a] - bg_rate[a] * transmission for a in ("PRIMARY", "SECONDARY")}
        return corrected, "AgBh/t − BG/t × T,  T = %.1f %% (%s)" % (100.0 * transmission, how)

    def _draw_technical_large(self, frame, title):
        """Technical 2D image in the big centre panel (no map for Background, Empty, AgBh)."""
        from difra.gui.main_window_ext.technical.bad_pixel_mask import apply_display_nans, combined_bad_mask

        self.map_fig.clear()
        self.map_ax = self.map_fig.add_subplot(111)
        if frame is None:
            self._clear_map("No 2D image stored")
            return
        shown = apply_display_nans(frame, combined_bad_mask(self._config()))
        vmin, vmax = self._frame_limits(shown)
        import matplotlib

        cmap = matplotlib.colormaps["hot"].copy()
        cmap.set_bad("black")
        image = self.map_ax.imshow(shown, origin="upper", cmap=cmap, vmin=vmin, vmax=vmax)
        self.map_ax.set_xticks([])
        self.map_ax.set_yticks([])
        self.map_ax.set_title(title, fontsize=10)
        self.map_fig.colorbar(image, ax=self.map_ax, fraction=0.025, pad=0.02)
        self.map_canvas.draw_idle()

    def _frame_limits(self, shown):
        """Colour limits: 5–99.5 percentile, or the typed Image min / max."""
        finite = shown[np.isfinite(shown)]
        vmin = float(np.percentile(finite, 5)) if finite.size else 0.0
        vmax = float(np.percentile(finite, 99.5)) if finite.size else 1.0
        typed_min = _parse_float(self.frame_vmin.text())
        typed_max = _parse_float(self.frame_vmax.text())
        if typed_min is not None:
            vmin = typed_min
        if typed_max is not None:
            vmax = typed_max
        return vmin, max(vmax, vmin + 1e-9)

    def _combined_curves(self, curves, distance_cm=None):
        """PRIMARY + SECONDARY as one curve (combine_iq); unchanged if either is missing."""
        from difra.gui.main_window_ext.technical.agbh_20mm_poni import (
            COMBINED_LABEL,
            combine_iq,
            combine_settings,
        )

        primary = next((c for c in curves if c[0].startswith("PRIMARY")), None)
        secondary = next((c for c in curves if c[0].startswith("SECONDARY")), None)
        if primary is None or secondary is None:
            return curves
        if distance_cm is None:
            distance_cm = self._view_distance() if self.index else None
        min_s, max_p = combine_settings(self._config(), distance_cm)
        q, intensity = combine_iq(
            primary[1], primary[2], secondary[1], secondary[2], min_s, max_p,
            positive_only=self.iq_log.isChecked(),
        )
        label = COMBINED_LABEL
        if self.smooth_combine.isChecked():
            from difra.gui.main_window_ext.technical.agbh_20mm_poni import smooth_combine_iq

            q, intensity = smooth_combine_iq(q, intensity, (min_s, max_p))
            label += ", smoothed"
        computed = "(computed)" in primary[0] or "(computed)" in secondary[0]
        return [(label + (" (computed)" if computed else ""), q, intensity)]

    def _saxs_waxs_distances(self):
        """(SAXS cm, WAXS cm): the longer camera is SAXS, the shorter is WAXS."""
        distances = sorted(float(d) for d in distances_in_index(self.index or {}))
        if len(distances) < 2:
            return None, None
        return distances[-1], distances[0]

    def _session_at_distance(self, distance_cm):
        if self.sample is None or not self.index:
            return None
        record = (distance_slice(self.index, distance_cm).get("samples") or {}).get(str(self.sample))
        if not record:
            return None
        return find_session(self._config(), record)

    def _combined_at_distance(self, distance_cm, point_index):
        """(q, intensity) for this sample point at one distance, both detectors combined."""
        path = self._session_at_distance(distance_cm)
        if path is None:
            return None
        current = self.points[point_index] if 0 <= point_index < len(self.points) else None
        with _open_h5(path) as handle:
            points = self._read_points(handle)
            if not points:
                return None
            chosen = None
            if point_index < len(points):
                candidate = points[point_index]
                if current is None or (candidate[1] - current[1]) ** 2 + (candidate[2] - current[2]) ** 2 < 0.6 ** 2:
                    chosen = candidate
            if chosen is None and current is not None:
                _pt, x, y, _t = current
                nearest = min(points, key=lambda item: (item[1] - x) ** 2 + (item[2] - y) ** 2)
                if (nearest[1] - x) ** 2 + (nearest[2] - y) ** 2 < 0.6 ** 2:
                    chosen = nearest
            if chosen is None:
                return None
            point = handle["entry/measurements/%s" % chosen[0]]
            meas = point[sorted(point.keys())[-1]]
            self._iq_distance_override = distance_cm
            try:
                curves = self._combined_curves(self._point_iq(handle, meas), distance_cm=distance_cm)
            finally:
                self._iq_distance_override = None
        if len(curves) != 1:
            return None
        return np.asarray(curves[0][1], dtype=float), np.asarray(curves[0][2], dtype=float)

    def _saxs_waxs_curves(self, point_index=None):
        """[(label, q, intensity)] for the merged curve, or (None, reason)."""
        from difra.gui.main_window_ext.technical.agbh_20mm_poni import SAXS_WAXS_JOIN_Q_NM, merge_saxs_waxs_iq

        self._saxs_waxs_scale = None
        if point_index is None:
            current = getattr(self, "_current", None)
            point_index = current[1] if current and current[0] == "point" else None
        if point_index is None or self.sample is None:
            return None, "Open a measured point to combine SAXS and WAXS"
        saxs_cm, waxs_cm = self._saxs_waxs_distances()
        if saxs_cm is None:
            return None, "This disk does not have both a SAXS and a WAXS distance"
        saxs = self._combined_at_distance(saxs_cm, point_index)
        waxs = self._combined_at_distance(waxs_cm, point_index)
        if saxs is None or waxs is None:
            return None, "This point needs a combined I(q) at both %g cm (SAXS) and %g cm (WAXS)" % (saxs_cm, waxs_cm)
        q, intensity, scale = merge_saxs_waxs_iq(saxs[0], saxs[1], waxs[0], waxs[1], SAXS_WAXS_JOIN_Q_NM)
        self._saxs_waxs_scale = scale
        if abs(scale - 1.0) < 1e-12 and (saxs[0].size == 0 or waxs[0].size == 0):
            label = "SAXS + WAXS"
        else:
            label = "SAXS + WAXS (WAXS x %.4g at %.4g nm^-1)" % (scale, SAXS_WAXS_JOIN_Q_NM)
        return [(label, q, intensity)], None

    @staticmethod
    def _unwrap_chi(shown, chi):
        """Display only: roll the chi rows so the detector's coverage is one block (the largest
        empty stretch goes to the edges); chi past 180 is shown as 180..540."""
        has = np.isfinite(shown).any(axis=1)
        n = has.size
        if n < 2 or has.all() or not has.any():
            return shown, chi
        best_len = best_start = run = start = 0
        for i in range(2 * n):
            if not has[i % n]:
                if run == 0:
                    start = i
                run += 1
                if best_len < run <= n:
                    best_len, best_start = run, start
            else:
                run = 0
        shift = (best_start + best_len) % n
        if shift == 0:
            return shown, chi
        return np.roll(shown, -shift, axis=0), np.concatenate([chi[shift:], chi[:shift] + 360.0])

    def _draw_cakes(self, axes, cakes):
        """One cake per detector: intensity against q (x) and chi (y). Log y ticked = log colours."""
        import matplotlib
        from matplotlib.colors import LogNorm, Normalize

        from difra.gui.main_window_ext.technical.agbh_20mm_poni import iq_q_limits

        cakes = list(cakes or [])
        all_q = np.concatenate([np.asarray(c[1], dtype=float) for c in cakes]) if cakes else np.array([])
        lo, hi = iq_q_limits(all_q, _parse_float(self.iq_qmin.text()), _parse_float(self.iq_qmax.text()))
        log = self.iq_log.isChecked()
        cmap = matplotlib.colormaps["hot"].copy()
        cmap.set_bad("black")
        for i, ax in enumerate(axes):
            if i >= len(cakes):
                ax.set_axis_off()
                ax.text(0.5, 0.5, "No cake (no PONI or no frame)" if not cakes else "", ha="center", va="center",
                        transform=ax.transAxes, fontsize=8)
                continue
            name, q, chi, intensity = cakes[i]
            q = np.asarray(q, dtype=float)
            chi = np.asarray(chi, dtype=float)
            intensity = np.asarray(intensity, dtype=float)
            shown = np.where(intensity > 0, intensity, np.nan) if log else intensity
            shown, chi = self._unwrap_chi(shown, chi)
            finite = shown[np.isfinite(shown)]
            if finite.size:
                vmin = float(np.percentile(finite, 5 if log else 1))
                vmax = float(np.percentile(finite, 99.5))
            else:
                vmin, vmax = (1.0, 10.0) if log else (0.0, 1.0)
            vmax = max(vmax, vmin * 1.01 if log else vmin + 1e-9)
            norm = LogNorm(vmin=vmin, vmax=vmax) if log else Normalize(vmin=vmin, vmax=vmax)
            dq = float(q[1] - q[0]) if q.size > 1 else 0.05
            dchi = float(chi[1] - chi[0]) if chi.size > 1 else 1.0
            extent = [q[0] - dq / 2, q[-1] + dq / 2, chi[0] - dchi / 2, chi[-1] + dchi / 2]
            image = ax.imshow(shown, origin="lower", aspect="auto", extent=extent, cmap=cmap, norm=norm,
                              interpolation="nearest")
            # x: the typed q range, within this detector's own q; y: only the chi it covers.
            x_lo, x_hi = max(lo, extent[0]), min(hi, extent[1])
            ax.set_xlim(*((x_lo, x_hi) if x_hi > x_lo else (extent[0], extent[1])))
            rows = np.where(np.isfinite(shown).any(axis=1))[0]
            if rows.size:
                ax.set_ylim(chi[rows[0]] - dchi, chi[rows[-1]] + dchi)
            ax.set_title(name, fontsize=8)
            ax.set_xlabel("q (nm$^{-1}$)", fontsize=8)
            if i == 0:
                ax.set_ylabel("χ (deg)", fontsize=8)
            ax.tick_params(labelsize=7)
            self.frame_fig.colorbar(image, ax=ax, fraction=0.05, pad=0.02).ax.tick_params(labelsize=6)

    def _paint_image(self, ax, frame, title, mask, overlay):
        """Hot-scale image with the viewer's colour limits and, when set, the bright-mirror line."""
        from difra.gui.main_window_ext.technical.bad_pixel_mask import apply_display_nans

        if frame is None:
            ax.set_axis_off()
            ax.text(0.5, 0.5, "Not stored for this point", ha="center", va="center", transform=ax.transAxes)
            ax.set_title(title, fontsize=9)
            return
        shown = apply_display_nans(frame, mask)
        vmin, vmax = self._frame_limits(shown)
        import matplotlib

        cmap = matplotlib.colormaps["hot"].copy()
        cmap.set_bad("black")
        ax.imshow(shown, origin="upper", cmap=cmap, vmin=vmin, vmax=vmax)
        if overlay is not None:
            cx, cy, angle = overlay
            rows, cols = shown.shape[:2]
            rad = np.deg2rad(float(angle))
            dx, dy = np.cos(rad), np.sin(rad)
            span = float(max(rows, cols))
            ax.plot(
                [cx - span * dx, cx + span * dx],
                [cy - span * dy, cy + span * dy],
                color="lime", ls="--", lw=1.4,
            )
            ax.plot(cx, cy, marker="+", color="lime", markersize=12, markeredgewidth=1.6)
            label_x = min(cols - 8.0, max(8.0, cx + 28.0 * np.cos(rad + 0.5 * np.pi)))
            label_y = min(rows - 8.0, max(8.0, cy + 28.0 * np.sin(rad + 0.5 * np.pi)))
            ax.text(
                label_x, label_y, "%.0f°" % float(angle),
                color="lime", fontsize=11, fontweight="bold",
                ha="center", va="center",
                bbox=dict(boxstyle="round,pad=0.25", facecolor="black", edgecolor="lime", alpha=0.75),
            )
            ax.set_xlim(-0.5, cols - 0.5)
            ax.set_ylim(rows - 0.5, -0.5)
        ax.set_axis_off()
        ax.set_title(title, fontsize=9)

    def _paint_iq(self, ax, curves, fill_on):
        """I(q) with the viewer's log y, q range, and combine / smooth toggles."""
        if self._saxs_waxs_on() and not fill_on:
            curves, err = self._saxs_waxs_curves()
            if err or not curves:
                ax.set_axis_off()
                ax.text(0.5, 0.5, err or "No SAXS/WAXS I(q)", ha="center", va="center", transform=ax.transAxes)
                return
        elif curves and self.combine_iq.isChecked() and not fill_on:
            curves = self._combined_curves(curves)
        if not curves:
            ax.set_axis_off()
            ax.text(0.5, 0.5, "No I(q) stored (and no PONI to compute it)", ha="center", va="center",
                    transform=ax.transAxes)
            return
        from difra.gui.main_window_ext.technical.agbh_20mm_poni import iq_q_limits

        log_y = self.iq_log.isChecked()
        shown_q, shown_i = [], []
        for name, q, intensity in curves:
            q = np.asarray(q, dtype=float)
            intensity = np.asarray(intensity, dtype=float)
            good = np.isfinite(q) & np.isfinite(intensity)
            if log_y:
                good &= intensity > 0  # a linear axis also shows zero / negative (BG-corrected) bins
            ax.plot(q[good], intensity[good], lw=1.4, label=name)
            shown_q.append(q[good])
            shown_i.append(intensity[good])
        ax.set_yscale("log" if log_y else "linear")
        all_q = np.concatenate(shown_q) if shown_q else np.array([])
        all_i = np.concatenate(shown_i) if shown_i else np.array([])
        lo, hi = iq_q_limits(all_q, _parse_float(self.iq_qmin.text()), _parse_float(self.iq_qmax.text()))
        ax.set_xlim(lo, hi)
        visible = all_i[(all_q >= lo) & (all_q <= hi)] if all_q.size else all_i
        if visible.size:
            y_lo, y_hi = float(visible.min()), float(visible.max())
            if log_y:
                ax.set_ylim(y_lo / 1.5, max(y_hi, y_lo * 10.0) * 1.5)
            else:
                span = (y_hi - y_lo) or abs(y_hi) or 1.0
                ax.set_ylim(min(y_lo, 0.0) - 0.03 * span, y_hi + 0.05 * span)
        ax.set_xlabel("q (nm$^{-1}$)")
        ax.set_ylabel("I(q)")
        ax.legend(fontsize=8)
        ax.grid(True, alpha=0.3)

    def _draw_frame(self, frame, title, curves, cakes=None):
        from difra.gui.main_window_ext.technical.bad_pixel_mask import combined_bad_mask

        self.frame_fig.clear()
        cake_axes = None
        fill_on = self._fill_gap_on()
        single_cake = fill_on and self.lower_kind == "cake" and cakes is not None and len(cakes) <= 1
        if self.lower_kind == "cake":
            if single_cake:
                grid = self.frame_fig.add_gridspec(2, 1)
                self.frame_ax = self.frame_fig.add_subplot(grid[0, 0])
                cake_axes = [self.frame_fig.add_subplot(grid[1, 0])]
                self.iq_ax = cake_axes[0]
                self.frame_fig.subplots_adjust(left=0.08, right=0.97, top=0.94, bottom=0.08, hspace=0.35)
            else:
                grid = self.frame_fig.add_gridspec(2, 2)
                self.frame_ax = self.frame_fig.add_subplot(grid[0, :])
                cake_axes = [self.frame_fig.add_subplot(grid[1, 0]), self.frame_fig.add_subplot(grid[1, 1])]
                self.iq_ax = cake_axes[0]
                self.frame_fig.subplots_adjust(left=0.08, right=0.97, top=0.94, bottom=0.08, hspace=0.35, wspace=0.35)
        else:
            self.frame_ax = self.frame_fig.add_subplot(211)
            self.iq_ax = self.frame_fig.add_subplot(212)
            self.frame_fig.subplots_adjust(left=0.1, right=0.97, top=0.94, bottom=0.08, hspace=0.35)
        self._paint_image(
            self.frame_ax, frame, title, combined_bad_mask(self._config()), getattr(self, "_mirror_overlay", None),
        )
        if cake_axes is not None:
            self._draw_cakes(cake_axes, cakes)
            self.frame_canvas.draw_idle()
            return
        self._paint_iq(self.iq_ax, curves, fill_on)
        self.frame_canvas.draw_idle()

    def _export_plots(self):
        """One HDF5 file: each point's array and its metadata, using the toggles on screen."""
        if not self.points or self.session_path is None or self.sample is None:
            QMessageBox.information(self, "Export data", "Open a sample that has measured points first.")
            return
        ask_detector = (not self._fill_gap_on()) and (not self.combine_iq.isChecked())
        dialog = _ExportPlotsDialog(self, ask_detector)
        if dialog.exec_() != QDialog.Accepted:
            return
        default = str(Path(self.session_path).with_name(self._export_sample_name() + ".h5"))
        path, _chosen = QFileDialog.getSaveFileName(self, "Save sample data", default, "HDF5 (*.h5)")
        if not path:
            return
        path = Path(path)
        if path.suffix.lower() != ".h5":
            path = path.with_suffix(".h5")
        from difra.gui.qt_compat import QApplication

        saved_angle = self.gap_fill.get("angle")
        saved_overlay = getattr(self, "_mirror_overlay", None)
        written = 0
        failed = []
        self.export_plots_btn.setEnabled(False)
        try:
            with h5py.File(str(path), "w") as out, _open_h5(self.session_path) as handle:
                self._write_export_header(out)
                for k, (pt_id, x, y, t) in enumerate(self.points):
                    try:
                        point = handle["entry/measurements/%s" % pt_id]
                        meas = point[sorted(point.keys())[-1]]
                        self._export_one_point(
                            out, handle, meas, k, pt_id, x, y, t,
                            dialog.wants_iq(), dialog.wants_image(), dialog.detector_choice(),
                        )
                        written += 1
                    except Exception:
                        logger.exception("Disk Viewer export failed for point %s", k + 1)
                        failed.append(k + 1)
                    QApplication.processEvents()
        finally:
            if saved_angle is not None:
                self.gap_fill["angle"] = saved_angle
            self._mirror_overlay = saved_overlay
            self.export_plots_btn.setEnabled(True)
        note = (
            "Each point group has its metadata (X, Y, transmission, raw or BG-corrected). "
            "I(q) is the datasets q and intensity. An image is the dataset image."
        )
        if failed:
            QMessageBox.warning(
                self, "Export data",
                "Wrote %d point(s) to\n%s\n\n%s\n\nCould not export point(s): %s." % (
                    written, path, note, ", ".join(str(n) for n in failed),
                ),
            )
        else:
            QMessageBox.information(self, "Export data", "Wrote %d point(s) to\n%s\n\n%s" % (written, path, note))

    def _write_export_header(self, out):
        label = getattr(self, "sample_label", None) or ("Sample_%s" % self.sample)
        self._h5_attrs(out, {
            "sample": label.replace("  [BAD SCAN]", "").strip(),
            "bad_scan": "BAD SCAN" in label,
            "distance_cm": float(self._view_distance()) if self.index else None,
            "signal": "BG-corrected" if self.view_corrected else "raw",
            "combine_iq": bool(self.combine_iq.isChecked()),
            "smooth_combine": bool(self.smooth_combine.isChecked()),
            "fill_gap": bool(self._fill_gap_on()),
            "saxs_waxs": bool(self._saxs_waxs_on()),
            "saxs_waxs_join_q_nm": 3.0,
            "log_y": bool(self.iq_log.isChecked()),
            "q_min_nm": _parse_float(self.iq_qmin.text()),
            "q_max_nm": _parse_float(self.iq_qmax.text()),
            "source_file": str(self.session_path),
            "q_unit": "nm^-1",
        })

    def _export_one_point(self, out, handle, meas, k, pt_id, x, y, t, want_iq, want_image, detector):
        frame, curves, _cakes, fill_on, fill_angle = self._load_point_display(handle, meas)
        group = out.create_group("point_%d" % (k + 1))
        meta = {
            "point": k + 1,
            "measurement": str(pt_id),
            "x_mm": float(x),
            "y_mm": float(y),
            "transmission_percent": None if t is None else float(t),
            "signal": "BG-corrected" if self.view_corrected else "raw",
            "distance_cm": float(self._view_distance()) if self.index else None,
            "caption": self._point_caption(k, x, y, t, fill_on, fill_angle),
        }
        if fill_on:
            meta["gap_fill_angle_deg"] = float(fill_angle if fill_angle is not None else self.gap_fill["angle"])
        self._h5_attrs(group, meta)
        split = (not fill_on) and (not self.combine_iq.isChecked())
        one = {"primary": ("PRIMARY",), "secondary": ("SECONDARY",)}.get(detector if split else "")
        if want_iq:
            if self._saxs_waxs_on():
                tables = self._iq_columns(curves, False, point_index=k)
                parents = [(group, item) for item in tables]
            else:
                tables = self._iq_columns(curves, self._fill_gap_on(), point_index=k)
                if one is not None:
                    tables = [item for item in tables if str(item[0]).upper().startswith(one[0])]
                several = len(tables) > 1 or one is not None
                parents = []
                for item in tables:
                    parent = group.require_group(self._curve_key(item[0])) if several else group
                    parents.append((parent, item))
            for parent, (name, q, intensity) in parents:
                parent.create_dataset("q", data=np.asarray(q, dtype=float))
                parent.create_dataset("intensity", data=np.asarray(intensity, dtype=float))
                attrs = {"curve": str(name), "q_unit": "nm^-1"}
                if self._saxs_waxs_on():
                    attrs["waxs_scale"] = getattr(self, "_saxs_waxs_scale", None)
                    attrs["saxs_waxs_join_q_nm"] = 3.0
                self._h5_attrs(parent, attrs)
        if want_image:
            if not split:
                self._write_image_dataset(group, frame, None)
            else:
                from difra.gui.main_window_ext.technical.bad_pixel_mask import chip_bad_mask

                for alias in (one or ("PRIMARY", "SECONDARY")):
                    parent = group.require_group(alias.lower())
                    self._write_image_dataset(parent, self._chip_frame(meas, alias), chip_bad_mask(alias, self._config()))

    def _write_image_dataset(self, group, image, mask):
        from difra.gui.main_window_ext.technical.bad_pixel_mask import apply_display_nans, combined_bad_mask

        if image is None:
            self._h5_attrs(group, {"image": "not stored"})
            return
        if mask is None:
            mask = combined_bad_mask(self._config())
        shown = apply_display_nans(image, mask)
        group.create_dataset("image", data=np.asarray(shown, dtype=float))
        self._h5_attrs(group, {"image_bad_pixels": "NaN"})

    def _chip_frame(self, meas, alias):
        role = "det_primary" if alias == "PRIMARY" else "det_secondary"
        key = "bg_corrected_signal" if self.view_corrected else "processed_signal"
        group = meas.get(role)
        if group is None or key not in group:
            return None
        return np.asarray(group[key][()], dtype=float)

    @staticmethod
    def _curve_key(name):
        upper = str(name).upper()
        if upper.startswith("PRIMARY"):
            return "primary"
        if upper.startswith("SECONDARY"):
            return "secondary"
        return "iq"

    @staticmethod
    def _h5_attrs(group, values):
        for key, value in values.items():
            if value is None:
                continue
            if isinstance(value, (bool, np.bool_)):
                group.attrs[key] = bool(value)
            elif isinstance(value, (int, np.integer)) and not isinstance(value, bool):
                group.attrs[key] = int(value)
            elif isinstance(value, (float, np.floating)):
                if not np.isfinite(value):
                    continue
                group.attrs[key] = float(value)
            else:
                group.attrs[key] = str(value)

    def _iq_columns(self, curves, fill_on, point_index=None):
        """[(label, q, intensity)] for the bins drawn on the I(q) plot."""
        from difra.gui.main_window_ext.technical.agbh_20mm_poni import iq_q_limits

        self._saxs_waxs_scale = None
        if self._saxs_waxs_on() and not fill_on:
            merged, _err = self._saxs_waxs_curves(point_index)
            curves = merged or []
        elif curves and self.combine_iq.isChecked() and not fill_on:
            curves = self._combined_curves(curves)
        log_y = self.iq_log.isChecked()
        pieces = []
        all_q = []
        for name, q, intensity in curves or []:
            q = np.asarray(q, dtype=float).reshape(-1)
            intensity = np.asarray(intensity, dtype=float).reshape(-1)
            count = min(q.size, intensity.size)
            q, intensity = q[:count], intensity[:count]
            good = np.isfinite(q) & np.isfinite(intensity)
            if log_y:
                good &= intensity > 0
            q, intensity = q[good], intensity[good]
            pieces.append((name, q, intensity))
            if q.size:
                all_q.append(q)
        cat = np.concatenate(all_q) if all_q else np.array([])
        lo, hi = iq_q_limits(cat, _parse_float(self.iq_qmin.text()), _parse_float(self.iq_qmax.text()))
        out = []
        for name, q, intensity in pieces:
            if q.size:
                keep = (q >= lo) & (q <= hi)
                q, intensity = q[keep], intensity[keep]
            out.append((name, q, intensity))
        return out

    def _export_sample_name(self):
        label = getattr(self, "sample_label", None) or ("Sample_%s" % self.sample)
        label = label.replace("  [BAD SCAN]", "").strip()
        return re.sub(r"[^\w.-]+", "_", label).strip("._") or "sample"


class _ExportPlotsDialog(QDialog):
    """1D, 2D, or both; Primary / Secondary / Both only when the two detectors are shown separately."""

    def __init__(self, parent, ask_detector):
        super().__init__(parent)
        self.setWindowTitle("Export data")
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("One file for this sample. Each point keeps its array and its metadata."))
        layout.addWidget(QLabel("What to save"))
        self.kind_group = QButtonGroup(self)
        self._kind = {}
        for text, key in (("1D I(q)", "iq"), ("2D image", "image"), ("Both", "both")):
            button = QRadioButton(text)
            button.setChecked(key == "iq")
            self.kind_group.addButton(button)
            self._kind[button] = key
            layout.addWidget(button)
        self._detector = {}
        self.det_group = None
        if ask_detector:
            layout.addWidget(QLabel("Combine I(q) is off. Which detector?"))
            self.det_group = QButtonGroup(self)
            for text, key in (("Primary", "primary"), ("Secondary", "secondary"), ("Both", "both")):
                button = QRadioButton(text)
                button.setChecked(key == "both")
                self.det_group.addButton(button)
                self._detector[button] = key
                layout.addWidget(button)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def wants_iq(self):
        return self._kind.get(self.kind_group.checkedButton()) in ("iq", "both")

    def wants_image(self):
        return self._kind.get(self.kind_group.checkedButton()) in ("image", "both")

    def detector_choice(self):
        if self.det_group is None:
            return "both"
        return self._detector.get(self.det_group.checkedButton(), "both")


def open_disk_viewer(owner, index_file=None, parent=None, focus=True):
    """One Disk Viewer window per main window; optionally load a disk index.

    focus=False (live updates during Scan Disk) shows the window without taking focus once it is open.
    """
    window = getattr(owner, "_disk_viewer_window", None)
    new = window is None
    if new:
        window = DiskViewerWindow(owner, parent)
        owner._disk_viewer_window = window
    was_visible = window.isVisible()
    window.show()
    if focus or not was_visible:
        window.raise_()
    if focus:
        window.activateWindow()
    if index_file is not None:
        window.load_disk(index_file)
    return window
